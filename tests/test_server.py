import importlib.util
import json
import os
import stat
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from importlib.resources import as_file, files
from pathlib import Path
from unittest import mock

FAKE_CLAUDE = """#!/bin/sh
case "$*" in *slow*) sleep 1;; esac
case "$*" in *fail*) echo boom >&2; exit 3;; esac
case "$*" in *stream-json*)
  echo '{"type":"system","subtype":"init","session_id":"s-1"}'
  echo 'not json'
  printf '%s\\n' '{"type":"assistant","message":{"content":[{"type":"text","text":"Looking at it"},{"type":"tool_use","name":"Bash","input":{"command":"pytest -q\\nmore"}}]}}'
  echo '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Read","input":{"file_path":"/app/x.py"}}]}}'
  printf '{"type":"result","subtype":"success","is_error":false,"session_id":"s-1","result":"%s"}\\n' "$*"
  exit 0;;
esac
printf '%s\\n' "$@"
"""


def load_server():
    with as_file(files("tarkan").joinpath("runtime", "server.py")) as path:
        spec = importlib.util.spec_from_file_location("agent_server", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class ServerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        bin_dir = Path(tmp.name)
        claude = bin_dir / "claude"
        claude.write_text(FAKE_CLAUDE)
        claude.chmod(claude.stat().st_mode | stat.S_IEXEC)
        self.prompt = bin_dir / "PROMPT.md"
        self.setup = bin_dir / "setup.sh"
        self.setup_log = bin_dir / "setup.log"
        env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "TARKAN_PROMPT_FILE": str(self.prompt),
               "TARKAN_SETUP_FILE": str(self.setup),
               "TARKAN_PLUGIN_DIRS": "/app/plugins/a: /app/plugins/b"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.server_module = load_server()
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), self.server_module.Handler)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{httpd.server_address[1]}"

    def request(self, path, body=None):
        req = urllib.request.Request(self.url + path, data=body and body.encode())
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as err:
            return err.code, err.read().decode()

    def test_sync_prompt_gets_plugins_and_prompt_file(self):
        self.prompt.write_text("Use the Jira API.")
        status, body = self.request("/", "-hello")
        self.assertEqual(status, 200)
        args = body.splitlines()
        self.assertEqual(args[:3], ["-p", "--permission-mode", "bypassPermissions"])
        self.assertIn("--plugin-dir\n/app/plugins/a\n--plugin-dir\n/app/plugins/b", body)
        self.assertIn("--append-system-prompt\nUse the Jira API.", body)
        self.assertEqual(args[-2:], ["--", "-hello"])

    def test_job_runs_in_background(self):
        status, body = self.request("/jobs", "slow task")
        self.assertEqual(status, 202)
        job_id = json.loads(body)["id"]
        self.assertEqual(json.loads(self.request(f"/jobs/{job_id}")[1])["status"], "running")
        for _ in range(50):
            job = json.loads(self.request(f"/jobs/{job_id}")[1])
            if job["status"] != "running":
                break
            time.sleep(0.1)
        self.assertEqual(job["status"], "done")
        self.assertIn("slow task", job["output"])
        self.assertIsNotNone(job["finished"])
        self.assertEqual(job["progress"], ["says: Looking at it", "Bash: pytest -q", "Read: /app/x.py"])
        self.assertEqual(job["session_id"], "s-1")

    def test_job_can_continue_a_session(self):
        job_id = json.loads(self.request("/jobs?session=s-0", "next step")[1])["id"]
        for _ in range(50):
            job = json.loads(self.request(f"/jobs/{job_id}")[1])
            if job["status"] != "running":
                break
            time.sleep(0.1)
        self.assertIn("--resume s-0", job["output"])

    def test_failed_job_keeps_the_error(self):
        job_id = json.loads(self.request("/jobs", "fail please")[1])["id"]
        for _ in range(50):
            job = json.loads(self.request(f"/jobs/{job_id}")[1])
            if job["status"] != "running":
                break
            time.sleep(0.1)
        self.assertEqual((job["status"], job["output"]), ("failed", "boom\n"))
        self.assertEqual(job["progress"], [])

    def test_setup_runs_once_before_claude(self):
        self.setup.write_text(f"echo ran >> {self.setup_log}\n")
        self.assertEqual(self.request("/healthz"), (200, "ok"))
        self.assertFalse(self.setup_log.exists())  # not at golden time
        self.assertEqual(self.request("/", "one")[0], 200)
        self.assertEqual(self.request("/", "two")[0], 200)
        self.assertEqual(self.setup_log.read_text(), "ran\n")

    def test_failed_setup_is_reported_and_retried(self):
        self.setup.write_text(f"echo try >> {self.setup_log}; echo no login >&2; exit 2\n")
        status, body = self.request("/", "hi")
        self.assertEqual(status, 500)
        self.assertIn("setup.sh failed with exit code 2", body)
        self.assertIn("no login", body)
        self.setup.write_text(f"echo ok >> {self.setup_log}\n")
        self.assertEqual(self.request("/", "hi")[0], 200)
        self.assertEqual(self.setup_log.read_text(), "try\nok\n")

    def test_bad_requests(self):
        self.assertEqual(self.request("/jobs/nope")[0], 404)
        self.assertEqual(self.request("/", " ")[0], 400)
        self.assertEqual(self.request("/healthz"), (200, "ok"))


if __name__ == "__main__":
    unittest.main()
