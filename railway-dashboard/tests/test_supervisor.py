import json
import os
import subprocess
import sys
import time
from pathlib import Path
import tempfile
import unittest
from supervisor import bridge_state, report_state, restart_delay

class SupervisorTests(unittest.TestCase):
    def test_backoff_and_explicit_unlink(self):
        self.assertEqual(restart_delay({"connection":"Disconnected"},0),10)
        self.assertEqual(restart_delay({"connection":"Disconnected"},1),30)
        self.assertEqual(restart_delay({"connection":"Disconnected"},2),60)
        self.assertIsNone(restart_delay({"connection":"Disconnected"},3))
        self.assertIsNone(restart_delay({"connection":"Unlinked"},0))

    @unittest.skipUnless(os.name == "posix", "Linux process supervision test")
    def test_web_survives_bridge_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, command in [("gunicorn", "exec sleep 60"), ("personal-number-bridge", "exit 1")]:
                tool = root / name
                tool.write_text("#!/bin/sh\n" + command + "\n")
                tool.chmod(0o700)
            env = dict(os.environ, DASHBOARD_RUNTIME=directory, PATH=directory+os.pathsep+os.environ["PATH"])
            process = subprocess.Popen([sys.executable, "-m", "supervisor"], env=env, stdout=subprocess.DEVNULL)
            try:
                state = {}
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline and process.poll() is None:
                    state = bridge_state(root/"state.json")
                    if state.get("connection") == "Reconnecting":
                        break
                    time.sleep(0.1)
                self.assertEqual(state.get("connection"),"Reconnecting")
                self.assertIsNone(process.poll())
            finally:
                process.terminate()
                process.wait(timeout=15)

    @unittest.skipUnless(os.name == "posix", "Linux process supervision test")
    def test_manual_reconnect_after_exits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, command in [
                ("gunicorn", "exec sleep 60"),
                ("personal-number-bridge", 'echo start >> "$DASHBOARD_RUNTIME/starts"; exit 2'),
            ]:
                tool = root / name
                tool.write_text("#!/bin/sh\n" + command + "\n")
                tool.chmod(0o700)
            env = dict(os.environ, DASHBOARD_RUNTIME=directory, PATH=directory+os.pathsep+os.environ["PATH"])
            process = subprocess.Popen([sys.executable, "-c", "import supervisor; supervisor.BACKOFF_SECONDS=(); supervisor.main()"], env=env, stdout=subprocess.DEVNULL)
            try:
                def wait_for(predicate):
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline:
                        if predicate():
                            return
                        time.sleep(0.1)
                    self.fail("Timed out waiting for supervisor")
                state = root/"state.json"
                starts = root/"starts"
                request = root/"restart-request.json"
                wait_for(lambda: bridge_state(state).get("connection") == "Bridge stopped")
                self.assertIn("code 2",bridge_state(state)["bridge_detail"])
                request.write_text("{}")
                wait_for(lambda: starts.read_text().count("start") == 2 and bridge_state(state).get("connection") == "Bridge stopped")
                request.write_text("{}")
                wait_for(lambda: "Please wait" in bridge_state(state).get("bridge_detail",""))
                self.assertEqual(starts.read_text().count("start"),2)
            finally:
                process.terminate()
                process.wait(timeout=15)

    def test_unlinked_status_clears_qr_and_results(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"state.json"
            path.write_text(json.dumps({"qr":"synthetic", "qr_until":999, "entries":[{"number":"12025550100"}], "chats":["example"]}))
            report_state(path,"Unlinked")
            state = bridge_state(path)
            self.assertEqual(state["connection"],"Unlinked")
            self.assertIsNone(state["qr"])
            self.assertEqual(state["entries"],[])
            self.assertEqual(state["chats"],[])

if __name__ == "__main__":
    unittest.main()
