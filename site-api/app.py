"""API for craft.jish.site.

Public: server info, server state, host and Minecraft metrics, temperatures, and the console log.
Admin only: log in and out, start/stop/restart the backend, and send console commands.
Standard library only. Caddy reverse-proxies /api/* here; this port is not published.

Password storage: ADMIN_PASSWORD_HASH is a scrypt hash in the form
    scrypt$<n>$<r>$<p>$<salt hex>$<hash hex>
Create one with: python3 app.py hash-password
"""

import datetime
import html
import glob
import hashlib
import hmac
import json
import os
import random
import re
import secrets
import socket
import struct
import sys
import threading
import time
import shutil
import urllib.error
import urllib.request
import csv
import io
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

ADMIN_USER = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_HASH = os.environ.get("ADMIN_PASSWORD_HASH", "")
SESSION_TTL = 12 * 3600
MAX_FAILS = 5
FAIL_WINDOW = 600  # seconds

INFO = {
    "name": os.environ.get("SERVER_NAME", "PeteCraft"),
    "motd": os.environ.get("SERVER_MOTD", "6GWR S10 - PeteCraft"),
    "address": os.environ.get("SERVER_ADDRESS", "craft.jish.site"),
    "java_port": 25565,
    "bedrock_port": 19132,
    "minecraft_version": os.environ.get("MINECRAFT_VERSION", "26.4.1"),
    "loader": os.environ.get("LOADER", "Fabric 0.20.1"),
    "seed": os.environ.get("WORLD_SEED", ""),
    "countdown_target": "2027-01-02T17:00:00-05:00",
}

RCON_HOST = os.environ.get("RCON_HOST", "backend")
RCON_PORT = int(os.environ.get("RCON_PORT", "25575"))
RCON_PASSWORD = os.environ.get("RCON_PASSWORD", "")
MC_LOG = os.environ.get("MC_LOG", "/mc-data/logs/latest.log")
HWMON_GLOB = os.environ.get("HWMON_GLOB", "/host/sys/class/hwmon/hwmon*")
CTL_SOCKET = os.environ.get("CTL_SOCKET", "/run/craft-ctl/ctl.sock")
HEAP_MAX_MB = int(os.environ.get("MC_HEAP_MAX_MB", "8192"))  # must match the backend's MEMORY setting
DATA_DIR = "/mc-data"  # the minecraft_data volume, read-only
BACKUP_API = os.environ.get("BACKUP_API", "http://backup:8080")  # the backup service, internal only
BACKUP_FILES = os.environ.get("BACKUP_FILES", "/backup-files")  # the backups folder, read-only
NAME_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$")

sessions = {}  # token -> expiry (epoch seconds)
failures = {}  # client ip -> list of failure timestamps
lock = threading.Lock()
rcon_lock = threading.Lock()  # one RCON conversation at a time
IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b")


def log(msg):
    print(datetime.datetime.now().isoformat(timespec="seconds"), msg, file=sys.stdout, flush=True)


def make_hash(password):
    salt = secrets.token_bytes(16)
    n, r, p = 2**14, 8, 1
    digest = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${salt.hex()}${digest.hex()}"


def check_password(password):
    if not ADMIN_HASH:
        return False
    try:
        _, n, r, p, salt_hex, digest_hex = ADMIN_HASH.split("$")
        digest = hashlib.scrypt(
            password.encode(), salt=bytes.fromhex(salt_hex),
            n=int(n), r=int(r), p=int(p), dklen=32,
        )
    except ValueError:
        return False
    return hmac.compare_digest(digest, bytes.fromhex(digest_hex))


def is_admin(token):
    if not token:
        return False
    with lock:
        expiry = sessions.get(token)
        if expiry is None or expiry < time.time():
            sessions.pop(token, None)
            return False
        return True


def rate_limited(ip):
    now = time.time()
    with lock:
        recent = [t for t in failures.get(ip, []) if now - t < FAIL_WINDOW]
        failures[ip] = recent
        return len(recent) >= MAX_FAILS


def record_failure(ip):
    with lock:
        failures.setdefault(ip, []).append(time.time())


def new_session():
    token = secrets.token_urlsafe(32)
    with lock:
        sessions[token] = time.time() + SESSION_TTL
    return token


def end_session(token):
    with lock:
        sessions.pop(token, None)


# ---- Host helper (start, stop, restart, status, stats) ----

def ctl_call(action):
    """Ask the host helper to run one fixed action. Returns a dict with ok and output."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(200)
            s.connect(CTL_SOCKET)
            s.sendall((json.dumps({"action": action}) + "\n").encode())
            reply = b""
            while not reply.endswith(b"\n"):
                chunk = s.recv(4096)
                if not chunk:
                    break
                reply += chunk
        result = json.loads(reply.decode() or "{}")
    except (OSError, ValueError) as err:
        log(f"helper call {action} failed: {err}")
        return {"ok": False, "output": "server control helper is not reachable"}
    result.setdefault("ok", False)
    if action == "status" and result.get("ok"):
        parts = result.get("output", "").split("|")
        parts += [""] * (4 - len(parts))
        state, health, started, restarts = parts[:4]
        return {
            "ok": True,
            "state": state or "unknown",
            "health": health or "none",
            "started_at": started,
            "restarts": int(restarts) if restarts.isdigit() else 0,
        }
    return result


# ---- RCON (Source RCON protocol) ----

def _rcon_send(sock, req_id, ptype, body):
    payload = struct.pack("<ii", req_id, ptype) + body.encode() + b"\x00\x00"
    sock.sendall(struct.pack("<i", len(payload)) + payload)


def _rcon_recv(sock):
    raw = b""
    while len(raw) < 4:
        chunk = sock.recv(4 - len(raw))
        if not chunk:
            raise OSError("rcon closed")
        raw += chunk
    (length,) = struct.unpack("<i", raw)
    data = b""
    while len(data) < length:
        chunk = sock.recv(length - len(data))
        if not chunk:
            raise OSError("rcon closed")
        data += chunk
    req_id, ptype = struct.unpack("<ii", data[:8])
    return req_id, ptype, data[8:-2].decode("utf-8", "replace")


def rcon_command(command):
    """Run one console command on the server. Returns the server's reply text."""
    if not RCON_PASSWORD:
        raise OSError("RCON is not configured")
    with rcon_lock:
        with socket.create_connection((RCON_HOST, RCON_PORT), timeout=5) as sock:
            _rcon_send(sock, 1, 3, RCON_PASSWORD)  # auth
            while True:
                req_id, ptype, _ = _rcon_recv(sock)
                if ptype == 2:
                    if req_id == -1:
                        raise OSError("RCON password rejected")
                    break
            _rcon_send(sock, 2, 2, command)
            while True:
                req_id, ptype, body = _rcon_recv(sock)
                if ptype == 0 and req_id == 2:
                    return body


# ---- Console log ----

def redact(line):
    return IP_RE.sub("<ip>", line)


def read_console(offset):
    """Return new complete log lines after `offset`. Without an offset, return the recent tail."""
    try:
        size = os.path.getsize(MC_LOG)
    except OSError:
        return {"offset": 0, "lines": [], "note": "no server log yet"}
    tail = offset is None or offset < 0 or offset > size
    start = max(0, size - 64 * 1024) if tail else offset
    with open(MC_LOG, "rb") as f:
        f.seek(start)
        data = f.read(size - start)
    if tail and start > 0 and b"\n" in data:
        data = data[data.index(b"\n") + 1:]  # drop the partial first line
    end = data.rfind(b"\n")
    if end == -1:
        return {"offset": start, "lines": []}
    chunk = data[: end + 1]
    lines = [redact(line) for line in chunk.decode("utf-8", "replace").splitlines()]
    return {"offset": start + end + 1, "lines": lines[-500:]}


# ---- Metrics ----

def _cpu_counters():
    with open("/proc/stat") as f:
        vals = [int(v) for v in f.readline().split()[1:8]]
    idle = vals[3] + vals[4]
    return idle, sum(vals)


def host_cpu_percent():
    idle1, total1 = _cpu_counters()
    time.sleep(0.3)
    idle2, total2 = _cpu_counters()
    dt = total2 - total1
    return round(100 * (1 - (idle2 - idle1) / dt), 1) if dt > 0 else 0.0


def host_memory():
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            key, _, rest = line.partition(":")
            info[key] = int(rest.split()[0])  # kB
    total = info["MemTotal"] // 1024
    used = (info["MemTotal"] - info["MemAvailable"]) // 1024
    return {"total_mb": total, "used_mb": used, "percent": round(100 * used / total, 1)}


def load_average():
    with open("/proc/loadavg") as f:
        return [round(float(v), 2) for v in f.read().split()[:3]]


def host_uptime_seconds():
    with open("/proc/uptime") as f:
        return int(float(f.read().split()[0]))


def temperatures():
    """Every hwmon temperature sensor on the host, in degrees Celsius."""
    readings = []
    for chip_dir in sorted(glob.glob(HWMON_GLOB)):
        try:
            with open(os.path.join(chip_dir, "name")) as f:
                chip = f.read().strip()
        except OSError:
            continue
        for input_file in sorted(glob.glob(os.path.join(chip_dir, "temp*_input"))):
            prefix = os.path.basename(input_file)[: -len("_input")]
            label_file = os.path.join(chip_dir, prefix + "_label")
            label = chip
            if os.path.exists(label_file):
                with open(label_file) as f:
                    label = f"{chip} {f.read().strip()}"
            try:
                with open(input_file) as f:
                    celsius = round(int(f.read().strip()) / 1000, 1)
            except (OSError, ValueError):
                continue
            readings.append({"sensor": label, "celsius": celsius})
    return readings


def minecraft_stats():
    result = ctl_call("stats")
    if not result.get("ok"):
        return None
    parts = [p.strip() for p in result["output"].split("|")]
    if len(parts) < 3:
        return None
    # An older helper sends three fields and no network figure; keep the rest working until it is restarted.
    cpu, mem_usage = parts[0], parts[1]
    net_io = parts[3] if len(parts) > 3 else None
    # Docker reports the container's limit as the host's RAM (no mem_limit is set), so only the used part is used.
    used = mem_usage.split("/")[0].strip()
    return {
        "cpu_text": cpu,
        "memory_used_text": used,
        "heap_max_mb": HEAP_MAX_MB,
        "network_text": net_io,  # received / sent since the container started
    }


PLAYERS_RE = re.compile(r"There are (\d+) of a max of (\d+) players online:?\s*(.*)")
TICK_RE = re.compile(r"Average time per tick: ([\d.]+)ms")


def players_and_tps():
    """Players online and server tick speed, from the vanilla console commands."""
    info = {"players_online": None, "players_max": None, "player_names": [], "tps": None, "mspt": None}
    try:
        m = PLAYERS_RE.search(rcon_command("list"))
        if m:
            info["players_online"] = int(m.group(1))
            info["players_max"] = int(m.group(2))
            info["player_names"] = [n.strip() for n in m.group(3).split(",") if n.strip()]
    except (OSError, ValueError):
        pass
    try:
        t = TICK_RE.search(rcon_command("tick query"))
        if t:
            mspt = float(t.group(1))  # milliseconds per tick; 50 ms is the full 20 TPS
            info["mspt"] = round(mspt, 1)
            info["tps"] = round(min(20.0, 1000 / mspt), 1) if mspt > 0 else 20.0
    except (OSError, ValueError):
        pass
    return info


def seconds_since(started):
    """Seconds since a Docker StartedAt timestamp, or None if it can't be read."""
    try:
        text = re.sub(r"(\.\d{6})\d+", r"\1", started.replace("Z", "+00:00"))  # Docker gives nanoseconds
        then = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    return int((datetime.datetime.now(datetime.timezone.utc) - then).total_seconds())


_world_cache = {"at": 0.0, "bytes": None}


def world_size_bytes():
    """Size of the world folder. Walking it is slow, so it is cached for ten minutes."""
    if _world_cache["bytes"] is not None and time.time() - _world_cache["at"] < 600:
        return _world_cache["bytes"]
    total = 0
    for root, _dirs, files in os.walk(os.path.join(DATA_DIR, "world")):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    _world_cache.update(at=time.time(), bytes=total)
    return total


def data_disk():
    st = os.statvfs(DATA_DIR)
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    return {
        "total_gb": round(total / 1e9, 1),
        "free_gb": round(free / 1e9, 1),
        "percent_used": round(100 * (total - free) / total, 1) if total else 0.0,
    }


def backup_summary():
    """Latest backup and count, from the backup service. None if it is unreachable."""
    try:
        with urllib.request.urlopen(BACKUP_API + "/api/backups", timeout=3) as resp:
            items = json.loads(resp.read()).get("backups", [])
    except (OSError, ValueError):
        return None
    latest = max((i.get("created", "") for i in items), default=None)
    return {
        "count": len(items),
        "latest": latest or None,
        "total_bytes": sum(i.get("size", 0) for i in items),
    }


def backup_call(method, path, timeout=10):
    """Call the backup service. Returns (status, body bytes)."""
    req = urllib.request.Request(BACKUP_API + path, method=method, data=b"" if method == "POST" else None)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()
    except OSError as err:
        log(f"backup service {method} {path} failed: {err}")
        return 502, json.dumps({"error": "the backup service is not reachable"}).encode()


def port_open(host, port):
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


def metrics():
    state = ctl_call("status")
    running = state.get("ok") and state.get("state") == "running"
    mc = None
    if running:
        mc = minecraft_stats() or {}
        mc.update(players_and_tps())
        mc["uptime_seconds"] = seconds_since(state.get("started_at", ""))
        mc["restarts"] = state.get("restarts", 0)
    return {
        "host": {
            "cpu_percent": host_cpu_percent(),
            "memory": host_memory(),
            "load": load_average(),
            "cpu_cores": os.cpu_count(),
            "uptime_seconds": host_uptime_seconds(),
        },
        "temperatures": temperatures(),
        "minecraft": mc,
        "storage": {"data_disk": data_disk(), "backups": backup_summary(), "world_bytes": world_size_bytes()},
        "connections": {
            "java": port_open("proxy", 25565),
            "bedrock_tcp": port_open("proxy", 19132),  # Geyser's TCP signaling; Bedrock traffic itself is UDP
        },
        "sampled_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }


# ---- Map: live players and coordinate pins ----

PINS_FILE = os.environ.get("PINS_FILE", "/site-data/pins.json")
PIN_BACKUP_DIR = os.environ.get("PIN_BACKUP_DIR", "/site-data/pin-backups")
PLAYERS_FILE = os.environ.get("PLAYERS_FILE", "/mc-data/bluemap/web/maps/world/live/players.json")
PIN_BACKUP_KEEP = 30
DIMENSIONS = {"overworld", "the_nether", "the_end"}
# Pin colours: name -> fill. The page's colour list must use the same names.
PIN_COLORS = {
    "red": "#d64545", "orange": "#e8872b", "yellow": "#e8c22b",
    "green": "#3fa34d", "blue": "#3b7dd8", "purple": "#8a4fd0",
}
DEFAULT_PIN_COLOR = "red"
ICONS_DIR = os.environ.get("ICONS_DIR", "/mc-icons")  # BlueMap's assets folder, read-write
PIN_ICON_TEMPLATE = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="32" viewBox="0 0 24 32">'
    '<path d="M12 0C5.4 0 0 5.4 0 12c0 9 12 20 12 20s12-11 12-20C24 5.4 18.6 0 12 0z" '
    'fill="{fill}" stroke="#000" stroke-width="1.5"/>'
    '<circle cx="12" cy="12" r="4.5" fill="#fff"/></svg>'
)
PIN_ID_RE = re.compile(r"^[0-9a-f]{32}$")
pins_lock = threading.Lock()


def load_pins():
    try:
        with open(PINS_FILE, encoding="utf-8") as f:
            pins = json.load(f)
        return pins if isinstance(pins, list) else []
    except (OSError, ValueError):
        return []


MAPS_DIR = os.environ.get("MAPS_DIR", "/mc-maps")  # BlueMap's maps folder in the world-data volume, read-write
MAP_CONFIGS = {"overworld": "world.conf", "the_nether": "world_the_nether.conf", "the_end": "world_the_end.conf"}
MARKER_BEGIN = "# BEGIN site pins (written by craft.jish.site; the block is replaced on every change)"
MARKER_END = "# END site pins"
MARKER_BLOCK_RE = re.compile(re.escape(MARKER_BEGIN) + r".*?" + re.escape(MARKER_END) + r"\n?", re.S)


def pin_color(pin):
    color = pin.get("color", DEFAULT_PIN_COLOR)
    return color if color in PIN_COLORS else DEFAULT_PIN_COLOR


def write_pin_icons():
    """Write one coloured pin image per colour into BlueMap's assets folder."""
    if not os.path.isdir(ICONS_DIR):
        return
    for name, fill in PIN_COLORS.items():
        with open(os.path.join(ICONS_DIR, f"pin-{name}.svg"), "w", encoding="utf-8") as f:
            f.write(PIN_ICON_TEMPLATE.format(fill=fill))


PIN_LABEL_MAX_DISTANCE = 1500  # blocks from the camera; labels hide when zoomed further out


def pin_label_html(pin):
    """The name shown above a pin. Escaped, so a name can't inject markup."""
    name = html.escape(str(pin["name"]))
    style = (
        "transform: translate(-50%, calc(-100% - 36px)); white-space: nowrap; "
        "background: rgba(20, 20, 20, 0.75); color: #fff; padding: 2px 6px; "
        "border-radius: 4px; font: 12px sans-serif; pointer-events: none;"
    )
    return f"<div style='{style}'>{name}</div>"


def marker_block(pins, dimension):
    lines = [
        MARKER_BEGIN,
        "marker-sets: {",
        "  pins: {",
        '    label: "Pins"',
        "    toggleable: true",
        "    default-hidden: false",
        "    markers: {",
    ]
    for pin in pins:
        if pin.get("dimension", "overworld") != dimension or not PIN_ID_RE.match(str(pin.get("id", ""))):
            continue
        lines += [
            f'      "pin-{pin["id"]}": {{',
            '        type: "poi"',
            f'        position: {{ x: {int(pin["x"])}, y: {int(pin["y"])}, z: {int(pin["z"])} }}',
            f'        icon: "assets/pin-{pin_color(pin)}.svg"',
            '        anchor: { x: 12, y: 32 }',
            f'        label: {json.dumps(str(pin["name"]))}',
            f'        detail: {json.dumps(str(pin.get("note", "")))}',
            "      }",
            # Name label above the pin, only shown when the camera is close enough to read it.
            f'      "pin-label-{pin["id"]}": {{',
            '        type: "html"',
            f'        position: {{ x: {int(pin["x"])}, y: {int(pin["y"])}, z: {int(pin["z"])} }}',
            f'        label: {json.dumps(str(pin["name"]))}',
            f'        html: {json.dumps(pin_label_html(pin))}',
            '        anchor: { x: 0, y: 0 }',
            '        listed: false',
            f'        min-distance: 0',
            f'        max-distance: {PIN_LABEL_MAX_DISTANCE}',
            "      }",
        ]
    lines += ["    }", "  }", "}", MARKER_END]
    return "\n".join(lines) + "\n"


def write_marker_files(pins):
    """Put the pins into each map's config, replacing only the block the site wrote last time."""
    write_pin_icons()
    for dimension, filename in MAP_CONFIGS.items():
        target = os.path.join(MAPS_DIR, filename)
        if not os.path.exists(target):
            continue  # BlueMap has not created this map yet
        with open(target, encoding="utf-8") as f:
            text = MARKER_BLOCK_RE.sub("", f.read()).rstrip("\n")
        text = text + "\n\n" + marker_block(pins, dimension)
        tmp = target + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, target)


def reload_bluemap():
    """Ask BlueMap to read its map configs again, so pin changes show on the map."""
    try:
        rcon_command("bluemap reload")
        rcon_command("bluemap update world")
    except (OSError, ValueError) as err:
        log(f"could not reload BlueMap: {err}")
        return

    def update_again():
        # BlueMap writes static markers on a later save, so a second update is needed.
        try:
            rcon_command("bluemap update world")
        except (OSError, ValueError) as err:
            log(f"second BlueMap update failed: {err}")

    threading.Timer(20, update_again).start()


def save_pins(pins):
    """Write pins.json, the BlueMap marker files, and keep a snapshot for today (last 30 days kept)."""
    os.makedirs(os.path.dirname(PINS_FILE), exist_ok=True)
    tmp = PINS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(pins, f, indent=1)
    os.replace(tmp, PINS_FILE)
    try:
        write_marker_files(pins)
    except OSError as err:
        log(f"could not write map markers: {err}")
    try:
        os.makedirs(PIN_BACKUP_DIR, exist_ok=True)
        today = datetime.date.today().isoformat()
        shutil.copyfile(PINS_FILE, os.path.join(PIN_BACKUP_DIR, f"pins-{today}.json"))
        snapshots = sorted(glob.glob(os.path.join(PIN_BACKUP_DIR, "pins-*.json")))
        for old in snapshots[:-PIN_BACKUP_KEEP]:
            os.remove(old)
    except OSError as err:
        log(f"pin backup failed: {err}")


def clean_pin(data):
    """Check a new pin from the admin form. Returns (pin, None) or (None, error message)."""
    name = str(data.get("name", "")).strip()
    note = str(data.get("note", "")).strip()
    dimension = str(data.get("dimension", "overworld"))
    color = str(data.get("color", DEFAULT_PIN_COLOR))
    if not 1 <= len(name) <= 60:
        return None, "give the pin a name, up to 60 characters"
    if len(note) > 200:
        return None, "the note can be up to 200 characters"
    if dimension not in DIMENSIONS:
        return None, "choose overworld, nether or end"
    if color not in PIN_COLORS:
        return None, "choose one of the listed colours"
    try:
        x, y, z = (int(data[k]) for k in ("x", "y", "z"))
    except (KeyError, TypeError, ValueError):
        return None, "coordinates must be whole numbers"
    if not (-30000000 <= x <= 30000000 and -30000000 <= z <= 30000000 and -64 <= y <= 320):
        return None, "those coordinates are out of range"
    return {
        "id": secrets.token_hex(16),
        "name": name,
        "x": x, "y": y, "z": z,
        "dimension": dimension,
        "color": color,
        "note": note,
        "created": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
    }, None


def pins_csv():
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["name", "x", "y", "z", "dimension", "color", "note", "created"])
    for pin in load_pins():
        row = [pin.get("name", ""), pin.get("x"), pin.get("y"), pin.get("z"),
               pin.get("dimension", ""), pin.get("color", DEFAULT_PIN_COLOR), pin.get("note", ""),
               pin.get("created", "")]
        # Stop spreadsheet programs from running text that starts like a formula.
        row = [("'" + v) if isinstance(v, str) and v[:1] in "=+-@" else v for v in row]
        writer.writerow(row)
    return out.getvalue().encode("utf-8")


def live_players():
    """Players on the map right now, from BlueMap's live file. Empty if the file is missing."""
    try:
        with open(PLAYERS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    entries = data.get("players", []) if isinstance(data, dict) else data
    players = []
    for p in entries if isinstance(entries, list) else []:
        if not isinstance(p, dict):
            continue
        pos = p.get("position", p)
        try:
            x, y, z = (round(float(pos[k])) for k in ("x", "y", "z"))
        except (KeyError, TypeError, ValueError):
            x = y = z = None
        players.append({"name": str(p.get("name", "?")), "x": x, "y": y, "z": z,
                        "world": str(p.get("world", ""))})
    return players


# ---- Mods and datapacks (Server Info) ----

MODS_DIR = os.environ.get("MODS_DIR", "/mc-data/mods")
DATAPACKS_DIR = os.environ.get("DATAPACKS_DIR", "/mc-data/world/datapacks")
SECTION_RE = re.compile(r"§.")
MAX_RECIPES = 1000  # per datapack; the page shows a few and tucks the rest away
_contents_cache = {"at": 0.0, "data": None}


def plain_text(component):
    """A Minecraft text component (string, object or list) as plain text."""
    if isinstance(component, str):
        return SECTION_RE.sub("", component)
    if isinstance(component, list):
        return "".join(plain_text(c) for c in component)
    if isinstance(component, dict):
        return plain_text(component.get("text", "")) + "".join(plain_text(c) for c in component.get("extra", []))
    return ""


def read_mods():
    mods = []
    ids = {}
    for path in sorted(glob.glob(os.path.join(MODS_DIR, "*.jar"))):
        name = os.path.basename(path)
        try:
            with zipfile.ZipFile(path) as zf:
                fm = json.loads(zf.read("fabric.mod.json").decode("utf-8", "replace"), strict=False)
        except (OSError, KeyError, ValueError, zipfile.BadZipFile):
            mods.append({"file": name, "id": None, "name": name, "version": None, "description": "",
                         "authors": [], "license": None, "duplicate": False, "unreadable": True})
            continue
        mod_id = fm.get("id")
        ids[mod_id] = ids.get(mod_id, 0) + 1
        authors = [a if isinstance(a, str) else a.get("name", "") for a in fm.get("authors", [])]
        mods.append({
            "file": name,
            "id": mod_id,
            "name": fm.get("name") or mod_id or name,
            "version": fm.get("version"),
            "description": fm.get("description", ""),
            "authors": [a for a in authors if a],
            "license": fm.get("license"),
            "duplicate": False,
            "unreadable": False,
        })
    for mod in mods:
        mod["duplicate"] = bool(mod["id"]) and ids.get(mod["id"], 0) > 1
    return mods


def clean_id(value):
    """'minecraft:iron_ingot' -> 'iron ingot'."""
    return str(value).replace("minecraft:", "").replace("_", " ")


def ingredient_name(value):
    if isinstance(value, str):
        return clean_id(value)
    if isinstance(value, list):
        return " or ".join(ingredient_name(v) for v in value) or "?"
    if isinstance(value, dict):
        if "item" in value:
            return clean_id(value["item"])
        if "tag" in value:
            return "any " + clean_id(value["tag"]).lstrip("#")
        if "id" in value:
            return clean_id(value["id"])
    return "?"


def result_name(value):
    """The item a recipe makes. Items with a custom name show that name (Waystones use this)."""
    if isinstance(value, str):
        return clean_id(value)
    if isinstance(value, dict):
        components = value.get("components", {})
        item_name = components.get("minecraft:item_name", {}) if isinstance(components, dict) else {}
        name = item_name.get("fallback") if isinstance(item_name, dict) else None
        if not name:
            name = clean_id(value.get("id") or value.get("item") or "?")
        count = value.get("count", 1)
        return f"{name} x{count}" if count not in (None, 1) else name
    return "?"


def describe_recipe(recipe):
    kind = clean_id(recipe.get("type", "recipe")).replace(" ", " ")
    result = result_name(recipe.get("result", recipe.get("output", "?")))
    if kind == "crafting shaped":
        key = recipe.get("key", {})
        counts = {}
        for row in recipe.get("pattern", []):
            for char in row:
                if char != " " and char in key:
                    name = ingredient_name(key[char])
                    counts[name] = counts.get(name, 0) + 1
        ingredients = [f"{n} x{c}" if c > 1 else n for n, c in counts.items()]
        how = "crafting"
    elif kind == "crafting shapeless":
        ingredients = [ingredient_name(i) for i in recipe.get("ingredients", [])]
        how = "crafting"
    else:
        source = recipe.get("ingredient", recipe.get("ingredients", []))
        ingredients = [ingredient_name(i) for i in source] if isinstance(source, list) else [ingredient_name(source)]
        how = kind
    return {"how": how, "ingredients": ingredients, "result": result}


def read_datapacks():
    packs = []
    for path in sorted(glob.glob(os.path.join(DATAPACKS_DIR, "*.zip"))):
        name = os.path.basename(path)
        recipes = []
        try:
            with zipfile.ZipFile(path) as zf:
                mc = json.loads(zf.read("pack.mcmeta").decode("utf-8", "replace"), strict=False)
                for entry in zf.namelist():
                    parts = entry.split("/")
                    if len(parts) < 4 or parts[0] != "data" or parts[2] not in ("recipe", "recipes"):
                        continue
                    if not entry.endswith(".json"):
                        continue
                    try:
                        recipe = json.loads(zf.read(entry).decode("utf-8", "replace"), strict=False)
                        recipes.append(describe_recipe(recipe))
                    except (ValueError, KeyError, TypeError, AttributeError):
                        continue
        except (OSError, KeyError, ValueError, zipfile.BadZipFile):
            packs.append({"file": name, "title": name, "description": "",
                          "recipes": {"count": 0, "items": []}, "unreadable": True})
            continue
        text = plain_text(mc.get("pack", {}).get("description", "")).strip()
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        title = lines[0] if lines else name
        description = " ".join(ln for ln in lines[1:] if ln.lower() != "vanillatweaks.net")
        packs.append({
            "file": name,
            "title": title,
            "description": description,
            "recipes": {"count": len(recipes), "items": recipes[:MAX_RECIPES]},
            "unreadable": False,
        })
    return packs


def contents_info():
    """Mods and datapacks on the server. Cached for five minutes; reading every jar and zip is slow."""
    if _contents_cache["data"] is not None and time.time() - _contents_cache["at"] < 300:
        return _contents_cache["data"]
    data = {
        "mods": read_mods(),
        "datapacks": read_datapacks(),
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    _contents_cache.update(at=time.time(), data=data)
    return data


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, obj, extra_headers=()):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        for name, value in extra_headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _token(self):
        for part in self.headers.get("Cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == "sid":
                return value
        return None

    def _client_ip(self):
        # Caddy appends the real client address, so the last X-Forwarded-For entry is the trusted one.
        forwarded = self.headers.get("X-Forwarded-For", "")
        return forwarded.split(",")[-1].strip() or self.client_address[0]

    def _cookie(self, token, max_age):
        return (
            "Set-Cookie",
            f"sid={token}; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age={max_age}",
        )

    def _body_json(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > 4096:
            raise ValueError("body too large")
        return json.loads(self.rfile.read(length) or b"{}")

    def _raw(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _download(self, name):
        if not NAME_OK.match(name) or not name.endswith(".tar.gz"):
            return self._send(400, {"error": "invalid backup name"})
        target = os.path.join(BACKUP_FILES, name)
        if not os.path.isfile(target):
            return self._send(404, {"error": "no such backup"})
        log(f"admin downloaded backup {name}")
        self.send_response(200)
        self.send_header("Content-Type", "application/gzip")
        self.send_header("Content-Length", str(os.path.getsize(target)))
        self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with open(target, "rb") as f:
            shutil.copyfileobj(f, self.wfile)

    def _require_admin_json(self):
        """Return an error response tuple if the request isn't an admin JSON request, else None."""
        if not is_admin(self._token()):
            return 401, {"error": "admin log in required"}
        # Browsers won't send a JSON Content-Type cross-site without a preflight, which blocks forged form posts.
        if "application/json" not in self.headers.get("Content-Type", ""):
            return 415, {"error": "expected application/json"}
        return None

    def do_GET(self):
        parts = urlsplit(self.path)
        path = parts.path
        if path == "/api/info":
            return self._send(200, {**INFO, "server_time": datetime.datetime.now(datetime.timezone.utc).isoformat()})
        if path == "/api/session":
            return self._send(200, {"admin": is_admin(self._token()), "user": ADMIN_USER})
        if path == "/api/server":
            return self._send(200, ctl_call("status"))
        if path == "/api/metrics":
            return self._send(200, metrics())
        if path == "/api/contents":
            return self._send(200, contents_info())
        if path == "/api/players":
            return self._send(200, {"players": live_players()})
        if path == "/api/splash":
            return self._send(200, splash_line())
        if path == "/api/pins":
            return self._send(200, {"pins": load_pins()})
        if path == "/api/pins.csv":
            body = pins_csv()
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="pins.csv"')
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/backups":
            return self._raw(*backup_call("GET", "/api/backups"))
        if path.startswith("/api/backups/files/"):
            return self._download(path[len("/api/backups/files/"):])
        if path == "/api/console":
            query = parse_qs(parts.query)
            offset = query.get("offset", [None])[0]
            try:
                offset = int(offset) if offset is not None else None
            except ValueError:
                return self._send(400, {"error": "bad offset"})
            return self._send(200, read_console(offset))
        self._send(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/api/login":
            ip = self._client_ip()
            if rate_limited(ip):
                log(f"login rate-limited for {ip}")
                return self._send(429, {"error": "too many attempts, try again later"})
            try:
                data = self._body_json()
            except (ValueError, json.JSONDecodeError):
                return self._send(400, {"error": "invalid request"})
            username = str(data.get("username", ""))
            password = str(data.get("password", ""))
            user_ok = hmac.compare_digest(username.encode(), ADMIN_USER.encode())
            if user_ok and check_password(password):
                token = new_session()
                log(f"admin login from {ip}")
                return self._send(200, {"admin": True}, [self._cookie(token, SESSION_TTL)])
            record_failure(ip)
            log(f"failed login from {ip}")
            return self._send(401, {"error": "wrong username or password"})
        if path == "/api/logout":
            end_session(self._token())
            return self._send(200, {"admin": False}, [self._cookie("", 0)])
        if path.startswith("/api/server/"):
            action = path[len("/api/server/"):]
            denied = self._require_admin_json()
            if denied:
                return self._send(*denied)
            if action not in ("start", "stop", "restart"):
                return self._send(404, {"error": "unknown action"})
            log(f"admin requested server {action} from {self._client_ip()}")
            result = ctl_call(action)
            code = 200 if result.get("ok") else 502
            return self._send(code, result)
        if path == "/api/pins":
            denied = self._require_admin_json()
            if denied:
                return self._send(*denied)
            try:
                data = self._body_json()
            except (ValueError, json.JSONDecodeError):
                return self._send(400, {"error": "invalid request"})
            pin, error = clean_pin(data)
            if error:
                return self._send(400, {"error": error})
            with pins_lock:
                pins = load_pins()
                pins.append(pin)
                save_pins(pins)
            reload_bluemap()
            log(f"admin added pin {pin['name']!r} at {pin['x']} {pin['y']} {pin['z']}")
            return self._send(201, pin)
        if path == "/api/backups":
            denied = self._require_admin_json()
            if denied:
                return self._send(*denied)
            log(f"admin started a backup from {self._client_ip()}")
            return self._raw(*backup_call("POST", "/api/backups"))
        match = re.fullmatch(r"/api/backups/([^/]+)/(pin|unpin)", path)
        if match:
            denied = self._require_admin_json()
            if denied:
                return self._send(*denied)
            if not NAME_OK.match(match.group(1)):
                return self._send(400, {"error": "invalid backup name"})
            log(f"admin {match.group(2)} backup {match.group(1)}")
            return self._raw(*backup_call("POST", path))
        if path == "/api/console":
            denied = self._require_admin_json()
            if denied:
                return self._send(*denied)
            try:
                data = self._body_json()
            except (ValueError, json.JSONDecodeError):
                return self._send(400, {"error": "invalid request"})
            command = str(data.get("command", "")).strip().lstrip("/")
            if not command or len(command) > 256 or "\n" in command or "\r" in command:
                return self._send(400, {"error": "enter one command, up to 256 characters"})
            log(f"admin console command from {self._client_ip()}: {command.split()[0]}")
            try:
                output = rcon_command(command)
            except OSError as err:
                log(f"rcon failed: {err}")
                return self._send(502, {"error": "the server is not accepting commands right now"})
            return self._send(200, {"output": output})
        self._send(404, {"error": "not found"})

    def do_DELETE(self):
        path = self.path.split("?")[0]
        pin_match = re.fullmatch(r"/api/pins/([^/]+)", path)
        if pin_match:
            denied = self._require_admin_json()
            if denied:
                return self._send(*denied)
            pin_id = pin_match.group(1)
            if not PIN_ID_RE.match(pin_id):
                return self._send(400, {"error": "invalid pin"})
            with pins_lock:
                pins = load_pins()
                kept = [p for p in pins if p.get("id") != pin_id]
                if len(kept) == len(pins):
                    return self._send(404, {"error": "no such pin"})
                save_pins(kept)
            reload_bluemap()
            log(f"admin deleted pin {pin_id}")
            return self._send(200, {"deleted": pin_id})
        match = re.fullmatch(r"/api/backups/([^/]+)", path)
        if not match:
            return self._send(404, {"error": "not found"})
        denied = self._require_admin_json()
        if denied:
            return self._send(*denied)
        if not NAME_OK.match(match.group(1)):
            return self._send(400, {"error": "invalid backup name"})
        log(f"admin deleted backup {match.group(1)}")
        return self._raw(*backup_call("DELETE", path))

    def log_message(self, fmt, *args):
        log("http " + (fmt % args))


# ---- Player statistics (read-only, from the world folder; public) ----
PLAYER_STATS_DIR = os.environ.get("PLAYER_STATS_DIR", "/mc-data/world/players/stats")
USERCACHE_FILE = os.environ.get("USERCACHE_FILE", "/mc-data/usercache.json")
LANG_JAR_GLOB = os.environ.get("LANG_JAR_GLOB", "/mc-data/versions/*/server-*.jar")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
BEDROCK_UUID_PREFIX = "00000000-0000-0000-0009-"  # Geyser's player ids
_lang = {}
_lang_lock = threading.Lock()


def game_lang():
    """English names from the server's own language file, read once."""
    with _lang_lock:
        if not _lang:
            jars = sorted(glob.glob(LANG_JAR_GLOB))
            if jars:
                try:
                    with zipfile.ZipFile(jars[-1]) as z:
                        _lang.update(json.loads(z.read("assets/minecraft/lang/en_us.json")))
                except (OSError, KeyError, ValueError, zipfile.BadZipFile) as err:
                    log(f"could not read the language file: {err}")
        return _lang


def pretty_id(ident):
    return ident.split(":", 1)[-1].replace("_", " ").title()


def object_label(ident):
    name = ident.split(":", 1)[-1]
    lang = game_lang()
    for prefix in ("block", "item", "entity"):
        key = f"{prefix}.minecraft.{name}"
        if key in lang:
            return lang[key]
    return pretty_id(ident)


def format_custom(name, value):
    if name.endswith("_one_cm"):  # distances are saved in centimetres
        metres = value / 100
        return f"{metres / 1000:,.2f} km" if metres >= 1000 else f"{metres:,.0f} m"
    if name.endswith("_time") or name.startswith("time_since"):  # times are saved in ticks (20 per second)
        seconds = value / 20
        hours, minutes = int(seconds // 3600), int(seconds % 3600 // 60)
        return f"{hours}h {minutes}m" if hours else f"{minutes}m"
    return f"{value:,}"


def player_names():
    try:
        with open(USERCACHE_FILE, encoding="utf-8") as f:
            entries = json.load(f)
    except (OSError, ValueError):
        return {}
    return {e.get("uuid"): e.get("name", "") for e in entries if isinstance(e, dict)}


def read_player_stats(uuid):
    """Returns (last saved time, stats dict) or (None, None) for an unknown player."""
    if not UUID_RE.match(uuid):
        return None, None
    path = os.path.join(PLAYER_STATS_DIR, uuid + ".json")
    try:
        saved = datetime.datetime.fromtimestamp(os.path.getmtime(path), datetime.timezone.utc)
        with open(path, encoding="utf-8") as f:
            return saved.isoformat(timespec="seconds"), json.load(f).get("stats", {})
    except (OSError, ValueError):
        return None, None


# ---- Home page splash: one fun stat, picked from the player stats, refreshed hourly ----
SPLASH_FILE = os.environ.get("SPLASH_FILE", "/site-data/splash.json")
SPLASH_INTERVAL_SECONDS = 3600
SPLASH_MIN_PLAY_TICKS = 20 * 3600  # one hour of play before a player counts in "fewest" lines
_splash_lock = threading.Lock()
CUSTOM_SUPERLATIVES = [
    ("mob_kills", "has killed the most mobs"),
    ("player_kills", "has killed the most players"),
    ("deaths", "has died the most"),
    ("jump", "has jumped the most"),
    ("walk_one_cm", "has walked the furthest"),
    ("sprint_one_cm", "has sprinted the furthest"),
    ("fly_one_cm", "has flown the furthest"),
    ("play_time", "has played the longest"),
    ("animals_bred", "has bred the most animals"),
    ("fish_caught", "has caught the most fish"),
    ("open_chest", "has opened the most chests"),
]
OBJECT_WORDING = {
    "mined": "has mined the most {obj}",
    "crafted": "has crafted the most {obj}",
    "used": "has used the most {obj}",
    "broken": "has broken the most {obj}",
    "picked_up": "has picked up the most {obj}",
    "killed": "has killed the most {obj}",
    "killed_by": "has died to {obj} the most",
}


def load_player_stats():
    """{uuid: (name, stats)} for every player with a stats file."""
    names = player_names()
    players = {}
    try:
        files = os.listdir(PLAYER_STATS_DIR)
    except OSError:
        return players
    for filename in files:
        if not filename.endswith(".json"):
            continue
        uuid = filename[:-5]
        _, stats = read_player_stats(uuid)
        if stats is not None:
            players[uuid] = (names.get(uuid, "").lstrip(".") or "Unknown player", stats)
    return players


def top_player(values):
    """(uuid, value) for the one player with the highest value above zero, or None on a tie."""
    ranked = sorted(((v, u) for u, v in values.items() if v > 0), reverse=True)
    if not ranked or (len(ranked) > 1 and ranked[0][0] == ranked[1][0]):
        return None
    return ranked[0][1], ranked[0][0]


def build_facts(players):
    """Every superlative line that the current stats support."""
    facts = []
    if len(players) < 2:
        return facts

    def custom(uuid, stat):
        return players[uuid][1].get("minecraft:custom", {}).get("minecraft:" + stat, 0)

    for stat, wording in CUSTOM_SUPERLATIVES:
        win = top_player({u: custom(u, stat) for u in players})
        if win:
            uuid, value = win
            facts.append(f"{players[uuid][0]} {wording}: {format_custom(stat, value)}")

    # Fewest deaths, counting only players who have played for at least an hour.
    experienced = [u for u in players if custom(u, "play_time") >= SPLASH_MIN_PLAY_TICKS]
    if len(experienced) >= 2:
        fewest = sorted((custom(u, "deaths"), u) for u in experienced)
        if fewest[0][0] < fewest[1][0]:
            facts.append(f"{players[fewest[0][1]][0]} has the fewest deaths: {fewest[0][0]:,}")

    # Objects, e.g. "has mined the most Diamond Ore", and "only player never killed by a Warden".
    objects = {}
    for uuid, (_, stats) in players.items():
        for stat_type, entries in stats.items():
            if stat_type == "minecraft:custom" or not isinstance(entries, dict):
                continue
            kind = stat_type.split(":", 1)[-1]
            if kind not in OBJECT_WORDING:
                continue
            for ident, value in entries.items():
                objects.setdefault((kind, ident), {})[uuid] = value
    for (kind, ident), values in sorted(objects.items()):
        obj = object_label(ident)
        win = top_player(values)
        if win:
            uuid, value = win
            facts.append(f"{players[uuid][0]} {OBJECT_WORDING[kind].format(obj=obj)}: {value:,}")
        if kind == "killed_by" and experienced:
            zero = [u for u in experienced if values.get(u, 0) == 0]
            if len(zero) == 1 and len(experienced) >= 2:
                facts.append(f"{players[zero[0]][0]} is the only player who has never been killed by {obj}")
    return facts


def splash_line():
    """The current home page line. Picked at random, kept for an hour, never the same line twice in a row."""
    with _splash_lock:
        try:
            with open(SPLASH_FILE, encoding="utf-8") as f:
                current = json.load(f)
        except (OSError, ValueError):
            current = {}
        fresh = time.time() - current.get("updated", 0) < SPLASH_INTERVAL_SECONDS
        if fresh and "text" in current:
            return current
        facts = build_facts(load_player_stats())
        previous = current.get("text")
        choices = [f for f in facts if f != previous] or facts
        current = {"text": random.choice(choices) if choices else None, "updated": time.time()}
        try:
            os.makedirs(os.path.dirname(SPLASH_FILE), exist_ok=True)
            tmp = SPLASH_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(current, f)
            os.replace(tmp, SPLASH_FILE)
        except OSError as err:
            log(f"could not save the splash line: {err}")
        return current


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "hash-password":
        import getpass
        print(make_hash(getpass.getpass("password: ")))
        return
    try:
        write_marker_files(load_pins())
    except OSError as err:
        log(f"could not write map markers at startup: {err}")
    server = ThreadingHTTPServer(("0.0.0.0", 8081), Handler)
    log("site api listening on :8081")
    server.serve_forever()


if __name__ == "__main__":
    main()
