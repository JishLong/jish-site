"""Host-side helper for craft.jish.site: start, stop, restart, and status of the backend container.

Runs on the host as the jish user (systemd unit: craft-ctl.service). It listens on a Unix socket
that only the site container can reach, and it runs exactly the commands in ACTIONS below. It never
runs a shell and never takes a container name or command from the client.

Protocol: the client sends one JSON line {"action": "..."} and reads one JSON line back.
"""

import json
import os
import socketserver
import subprocess
import sys
import threading

SOCKET_PATH = os.environ.get("CTL_SOCKET", "/run/craft-ctl/ctl.sock")
CONTAINER = os.environ.get("CTL_CONTAINER", "jish-site-backend-1")
STOP_GRACE = "90"  # seconds the server gets to save and shut down cleanly

ACTIONS = {
    "start": ["docker", "start", CONTAINER],
    "stop": ["docker", "stop", "-t", STOP_GRACE, CONTAINER],
    "restart": ["docker", "restart", "-t", STOP_GRACE, CONTAINER],
    "status": [
        "docker", "inspect", "-f",
        "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}|{{.State.StartedAt}}|{{.RestartCount}}",
        CONTAINER,
    ],
    # One sample of CPU and memory for the backend container (read-only).
    "stats": [
        "docker", "stats", "--no-stream", "--format",
        "{{.CPUPerc}}|{{.MemUsage}}|{{.MemPerc}}|{{.NetIO}}",
        CONTAINER,
    ],
}

# Only one start/stop/restart at a time. Status checks are always allowed.
lifecycle_lock = threading.Lock()


def log(msg):
    print(msg, file=sys.stdout, flush=True)


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            line = self.rfile.readline(512)
            request = json.loads(line.decode("utf-8"))
            action = request.get("action")
        except (ValueError, AttributeError):
            return self._reply(False, "bad request")

        if action not in ACTIONS:
            return self._reply(False, "unknown action")

        if action in ("status", "stats"):
            return self._run(action)

        if not lifecycle_lock.acquire(blocking=False):
            return self._reply(False, "another server action is already running")
        try:
            self._run(action)
        finally:
            lifecycle_lock.release()

    def _run(self, action):
        try:
            result = subprocess.run(
                ACTIONS[action], capture_output=True, text=True, timeout=180,
            )
        except subprocess.TimeoutExpired:
            log(f"{action}: timed out")
            return self._reply(False, "timed out")
        except OSError as err:
            log(f"{action}: could not run: {err}")
            return self._reply(False, "could not run the docker command")
        output = (result.stdout + result.stderr).strip()[-500:]
        log(f"{action}: exit {result.returncode}")
        self._reply(result.returncode == 0, output, action=action)

    def _reply(self, ok, output, action=None):
        payload = {"ok": ok, "output": output}
        if action:
            payload["action"] = action
        self.wfile.write((json.dumps(payload) + "\n").encode("utf-8"))


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def main():
    directory = os.path.dirname(SOCKET_PATH)
    os.makedirs(directory, mode=0o755, exist_ok=True)
    if os.path.exists(SOCKET_PATH):
        os.unlink(SOCKET_PATH)
    server = Server(SOCKET_PATH, Handler)
    # The site container runs as uid 1000, the same as jish, so owner access is enough.
    os.chmod(SOCKET_PATH, 0o660)
    log(f"craft-ctl listening on {SOCKET_PATH} for {CONTAINER}")
    server.serve_forever()


if __name__ == "__main__":
    main()
