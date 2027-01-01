"""API for craft.jish.site.

Phase 1: public server info, and admin login/logout with a single admin account.
Standard library only. Caddy reverse-proxies /api/* here; this port is not published.

Password storage: ADMIN_PASSWORD_HASH is a scrypt hash in the form
    scrypt$<n>$<r>$<p>$<salt hex>$<hash hex>
Create one with: python3 app.py hash-password
"""

import datetime
import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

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
    "countdown_target": "2027-01-02T17:00:00-05:00",
}

sessions = {}  # token -> expiry (epoch seconds)
failures = {}  # client ip -> list of failure timestamps
lock = threading.Lock()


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


CTL_SOCKET = os.environ.get("CTL_SOCKET", "/run/craft-ctl/ctl.sock")


def ctl_call(action):
    """Ask the host helper to run one fixed action. Returns a dict with ok and output."""
    import socket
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
        state, _, health = result.get("output", "").partition("|")
        return {"ok": True, "state": state or "unknown", "health": health or "none"}
    return result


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

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/info":
            return self._send(200, {**INFO, "server_time": datetime.datetime.now(datetime.timezone.utc).isoformat()})
        if path == "/api/session":
            return self._send(200, {"admin": is_admin(self._token()), "user": ADMIN_USER})
        if path == "/api/server":
            return self._send(200, ctl_call("status"))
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
            if not is_admin(self._token()):
                return self._send(401, {"error": "admin log in required"})
            # Browsers won't send a JSON Content-Type cross-site without a preflight, which blocks forged form posts.
            if "application/json" not in self.headers.get("Content-Type", ""):
                return self._send(415, {"error": "expected application/json"})
            if action not in ("start", "stop", "restart"):
                return self._send(404, {"error": "unknown action"})
            log(f"admin requested server {action} from {self._client_ip()}")
            result = ctl_call(action)
            code = 200 if result.get("ok") else 502
            return self._send(code, result)
        self._send(404, {"error": "not found"})

    def log_message(self, fmt, *args):
        log("http " + (fmt % args))


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "hash-password":
        import getpass
        print(make_hash(getpass.getpass("password: ")))
        return
    server = ThreadingHTTPServer(("0.0.0.0", 8081), Handler)
    log("site api listening on :8081")
    server.serve_forever()


if __name__ == "__main__":
    main()
