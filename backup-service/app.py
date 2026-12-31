"""World backups for the Minecraft server.

- Takes live backups over RCON: save-off, save-all flush, tar the world folders, save-on.
- Runs a scheduled backup every INTERVAL_HOURS and keeps the newest KEEP_BACKUPS.
- Serves a small JSON API (list, start, delete). It is not published on any port.
  Caddy puts basic auth in front of it at /backups/api/.

Standard library only, so there are no dependencies to pin.
"""

import datetime
import json
import os
import pathlib
import re
import socket
import struct
import sys
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RCON_HOST = os.environ.get("RCON_HOST", "backend")
RCON_PORT = int(os.environ.get("RCON_PORT", "25575"))
RCON_PASSWORD = os.environ["RCON_PASSWORD"]
WORLD_DIR = pathlib.Path(os.environ.get("WORLD_DIR", "/data"))
BACKUP_DIR = pathlib.Path(os.environ.get("BACKUP_DIR", "/backups"))
WORLDS = [w for w in os.environ.get("WORLDS", "world,world_nether,world_the_end").split(",") if w]
INTERVAL_HOURS = float(os.environ.get("INTERVAL_HOURS", "6"))
KEEP = int(os.environ.get("KEEP_BACKUPS", "28"))
NAME_RE = re.compile(r"^world-\d{8}-\d{6}-(scheduled|manual)(-pinned)?\.tar\.gz$")
PIN_MARK = "-pinned"

lock = threading.Lock()
state = {"running": False, "last": None, "last_error": None, "next_scheduled": None}


def log(msg):
    print(datetime.datetime.now().isoformat(timespec="seconds"), msg, file=sys.stdout, flush=True)


class Rcon:
    """Minimal Source RCON client (the protocol Minecraft uses)."""

    def __init__(self, host, port, password):
        self.sock = socket.create_connection((host, port), timeout=60)
        self._send(1, 3, password)
        while True:
            rid, typ, _ = self._recv()
            if typ == 2:  # auth response
                if rid == -1:
                    raise RuntimeError("RCON authentication failed")
                break

    def _send(self, rid, typ, body):
        data = body.encode("utf-8") + b"\x00\x00"
        self.sock.sendall(struct.pack("<iii", len(data) + 8, rid, typ) + data)

    def _recv(self):
        (length,) = struct.unpack("<i", self._recv_exact(4))
        payload = self._recv_exact(length)
        rid, typ = struct.unpack("<ii", payload[:8])
        return rid, typ, payload[8:-2].decode("utf-8", "replace")

    def _recv_exact(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise RuntimeError("RCON connection closed")
            buf += chunk
        return buf

    def cmd(self, command):
        self._send(2, 2, command)
        _, _, body = self._recv()
        return body

    def close(self):
        self.sock.close()


def rcon(command):
    client = Rcon(RCON_HOST, RCON_PORT, RCON_PASSWORD)
    try:
        return client.cmd(command)
    finally:
        client.close()


def list_backups():
    items = []
    for f in sorted(BACKUP_DIR.glob("world-*.tar.gz"), reverse=True):
        st = f.stat()
        items.append({
            "name": f.name,
            "size": st.st_size,
            "created": datetime.datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
        })
    return items


def prune():
    # Pinned backups ("-pinned" in the name) are never pruned. Only unpinned ones count toward KEEP.
    unpinned = [b for b in list_backups() if PIN_MARK not in b["name"]]
    for old in unpinned[KEEP:]:
        (BACKUP_DIR / old["name"]).unlink(missing_ok=True)
        log(f"pruned {old['name']}")


def set_pinned(name, pinned):
    """Pin or unpin a backup by renaming it. Returns the new name."""
    if not NAME_RE.match(name):
        raise ValueError("invalid backup name")
    src = BACKUP_DIR / name
    if not src.exists():
        raise FileNotFoundError(name)
    base = name[: -len(".tar.gz")]
    base = base[: -len(PIN_MARK)] if base.endswith(PIN_MARK) else base
    new_name = base + (PIN_MARK if pinned else "") + ".tar.gz"
    if new_name != name:
        src.rename(BACKUP_DIR / new_name)
        log(f"{'pinned' if pinned else 'unpinned'} {new_name}")
    return new_name


def _skip_locks(info):
    return None if info.name.endswith("session.lock") else info


def make_backup(reason):
    """Take a live backup. Raises if another backup is running."""
    if not lock.acquire(blocking=False):
        raise RuntimeError("a backup is already running")
    state.update(running=True, last_error=None)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    tmp = BACKUP_DIR / f".tmp-{stamp}.tar.gz"
    final = BACKUP_DIR / f"world-{stamp}-{reason}.tar.gz"
    saved_off = False
    try:
        log(f"backup {reason}: save-off")
        rcon("save-off")
        saved_off = True
        rcon("save-all flush")
        with tarfile.open(tmp, "w:gz") as tf:
            for world in WORLDS:
                path = WORLD_DIR / world
                if path.exists():
                    tf.add(path, arcname=world, filter=_skip_locks)
        tmp.rename(final)
        state["last"] = final.name
        log(f"backup {reason}: wrote {final.name}")
        prune()
        return final.name
    except Exception as exc:
        state["last_error"] = str(exc)
        log(f"backup {reason} failed: {exc}")
        tmp.unlink(missing_ok=True)
        raise
    finally:
        if saved_off:
            try:
                rcon("save-on")
            except Exception as exc:
                # The server stays save-off until this succeeds. Say so loudly.
                state["last_error"] = f"save-on failed, world saving may still be off: {exc}"
                log(state["last_error"])
        state["running"] = False
        lock.release()


def run_in_background(reason):
    def target():
        try:
            make_backup(reason)
        except Exception:
            pass  # already logged and recorded in state

    threading.Thread(target=target, daemon=True).start()


def scheduler():
    interval = INTERVAL_HOURS * 3600
    while True:
        state["next_scheduled"] = (datetime.datetime.now() + datetime.timedelta(seconds=interval)).isoformat(timespec="seconds")
        time.sleep(interval)
        try:
            make_backup("scheduled")
        except Exception:
            pass


class Handler(BaseHTTPRequestHandler):
    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.split("?")[0] == "/api/backups":
            return self._json(200, {
                "backups": list_backups(),
                "status": state,
                "worlds": WORLDS,
                "keep": KEEP,
                "interval_hours": INTERVAL_HOURS,
            })
        self._json(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/api/backups":
            if lock.locked():
                return self._json(409, {"error": "a backup is already running"})
            run_in_background("manual")
            return self._json(202, {"started": True})
        match = re.fullmatch(r"/api/backups/([^/]+)/(pin|unpin)", path)
        if match:
            try:
                new_name = set_pinned(match.group(1), match.group(2) == "pin")
            except FileNotFoundError:
                return self._json(404, {"error": "no such backup"})
            except ValueError:
                return self._json(400, {"error": "invalid backup name"})
            return self._json(200, {"name": new_name})
        self._json(404, {"error": "not found"})

    def do_DELETE(self):
        match = re.fullmatch(r"/api/backups/([^/?]+)", self.path)
        if not match or not NAME_RE.match(match.group(1)):
            return self._json(400, {"error": "invalid backup name"})
        target = BACKUP_DIR / match.group(1)
        if not target.exists():
            return self._json(404, {"error": "no such backup"})
        target.unlink()
        log(f"deleted {target.name}")
        self._json(200, {"deleted": target.name})

    def log_message(self, fmt, *args):
        log("http " + (fmt % args))


def main():
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    if INTERVAL_HOURS > 0:
        threading.Thread(target=scheduler, daemon=True).start()
        log(f"scheduled backups every {INTERVAL_HOURS} h, keeping {KEEP}")
    server = ThreadingHTTPServer(("0.0.0.0", 8080), Handler)
    log("listening on :8080")
    server.serve_forever()


if __name__ == "__main__":
    main()
