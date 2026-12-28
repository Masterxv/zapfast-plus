"""Keep the administrative dashboard available independently of the bridge."""
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import threading
import time

BACKOFF_SECONDS = (10, 30, 60)

def bridge_state(path):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}

def report_state(path, connection, detail=None):
    state = bridge_state(path)
    state.update(connection=connection, qr=None, qr_until=0, bridge_detail=detail)
    if connection == "Unlinked":
        state.update(chats=[], chat_names={}, self_chat=None, selected=None, selected_at=0, entries=[])
        (path.parent / "aliases.json").unlink(missing_ok=True)
        (path.parent / "imports.json").unlink(missing_ok=True)
    fd, name = tempfile.mkstemp(prefix=".state-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)

def restart_delay(state, attempts):
    # Explicit unlinking is intentional. Do not try to relink automatically.
    if state.get("connection") == "Unlinked" or attempts >= len(BACKOFF_SECONDS):
        return None
    return BACKOFF_SECONDS[attempts]

def stop_child(child):
    if child is None or child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()

def main():
    path = Path(os.environ["DASHBOARD_RUNTIME"]) / "state.json"
    stopping = threading.Event()

    def stop(_signum, _frame):
        stopping.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    bridge = None
    web = None
    attempts = 0
    restart_at = 0.0
    restart_request = path.parent / "restart-request.json"
    last_manual_restart = float("-inf")
    restart_request.unlink(missing_ok=True)

    try:
        web = subprocess.Popen([
            "gunicorn", "--workers", "1", "--threads", "4",
            "--bind", "0.0.0.0:" + os.environ.get("PORT", "8080"),
            "app:create_app()",
        ])
        while not stopping.is_set():
            if web.poll() is not None:
                print("Dashboard web process exited; requesting container restart.", flush=True)
                return web.returncode or 1
            if bridge is not None and bridge.poll() is not None:
                exit_code = bridge.returncode
                print(f"WhatsApp bridge exited with code {exit_code}.", flush=True)
                bridge = None
                state = bridge_state(path)
                delay = restart_delay(state, attempts)
                if state.get("connection") == "Unlinked":
                    report_state(path, "Unlinked")
                    print("WhatsApp was unlinked; dashboard remains available.", flush=True)
                    restart_at = None
                elif delay is None:
                    report_state(path, "Bridge stopped", f"Bridge exited (code {exit_code}); automatic retries exhausted.")
                    print("WhatsApp bridge restart limit reached; dashboard remains available.", flush=True)
                    restart_at = None
                else:
                    report_state(path, "Reconnecting", f"Bridge exited (code {exit_code}); retrying in {delay} seconds.")
                    print(f"WhatsApp bridge exited; retrying in {delay}s.", flush=True)
                    restart_at = time.monotonic() + delay
                    attempts += 1
            if restart_request.exists():
                restart_request.unlink(missing_ok=True)
                if bridge is None and restart_at is None and bridge_state(path).get("connection") == "Bridge stopped":
                    elapsed = time.monotonic() - last_manual_restart
                    if elapsed >= 300:
                        last_manual_restart = time.monotonic()
                        attempts = 0
                        restart_at = time.monotonic()
                        report_state(path, "Reconnecting", "Manual reconnect requested.")
                        print("Manual WhatsApp bridge reconnect requested.", flush=True)
                    else:
                        report_state(path, "Bridge stopped", f"Please wait {int(300 - elapsed) + 1} seconds before reconnecting again.")
            if bridge is None and restart_at is not None and time.monotonic() >= restart_at:
                restart_at = None
                try:
                    bridge = subprocess.Popen(["personal-number-bridge"])
                except OSError as error:
                    report_state(path, "Bridge stopped", "Bridge could not start; inspect Railway deployment logs.")
                    print(f"WhatsApp bridge could not start: {type(error).__name__} (errno={error.errno}).", flush=True)
            stopping.wait(1)
        return 0
    finally:
        stop_child(bridge)
        stop_child(web)

if __name__ == "__main__":
    raise SystemExit(main())
