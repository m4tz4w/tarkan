import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from tarkan.cli import main

ID = "01a29dd7-4457-71c6-881e-516e3dd0355f"


class FakeDispatcher(BaseHTTPRequestHandler):
    tasks = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.answer({"name": "tarkan-dispatcher"})

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        params, method = request["params"], request["method"]
        if method == "SendMessage" and params["metadata"]["agent"] == "unknown":
            self.answer({"error": {"code": -32602, "message": "no such agent"}})
            return
        if method == "SendMessage":
            task = {"id": ID, "metadata": params["metadata"], "history": [params["message"]],
                    "status": {"state": "TASK_STATE_WORKING", "timestamp": "now"}}
            self.tasks.insert(0, task)
            result = {"task": task}
        elif method == "ListTasks":  # one task per page
            page = int(params.get("pageToken", 0))
            more = page + 1 < len(self.tasks)
            result = {"tasks": self.tasks[page:page + 1], "nextPageToken": str(page + 1) if more else ""}
        else:
            result = next(task for task in self.tasks if task["id"] == params["id"])
            if method == "CancelTask":
                result["status"]["state"] = "TASK_STATE_CANCELED"
        self.answer({"result": result})

    def answer(self, data):
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ClientTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.config = self.home / ".config/tarkan"
        self.config.mkdir(parents=True)
        FakeDispatcher.tasks = []
        server = HTTPServer(("127.0.0.1", 0), FakeDispatcher)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        (self.config / "dispatcher").write_text(f"http://127.0.0.1:{server.server_port}/\n")
        (self.config / "agent").write_text("coder\n")
        env = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TARKAN_DISPATCHER", None)
        # Away from this repo, which has a .tarkan of its own.
        self.enterContext(contextlib.chdir(self.home))

    def run_cli(self, *args, stdin="", code=0):
        out, err = io.StringIO(), io.StringIO()
        with (contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
              mock.patch("sys.stdin", io.StringIO(stdin))):
            self.assertEqual(main(["task", *args]), code, err.getvalue())
        return err.getvalue() if code else out.getvalue()

    def test_check(self):
        self.assertIn("ok: tarkan-dispatcher", self.run_cli("check"))

    def test_send_from_argument_file_and_stdin(self):
        plan = self.home / "plan.md"
        plan.write_text('# Plan "zażółć"\n', encoding="utf-8")
        self.assertIn(ID, self.run_cli("send", "proj-1", "do it"))
        self.run_cli("send", "proj-1", "--file", str(plan), "--agent", "other", "--new")
        self.run_cli("send", "proj-1", "--file", "-", stdin="from stdin")
        sent = [(task["history"][0]["parts"][0]["text"], task["metadata"]) for task in FakeDispatcher.tasks]
        self.assertEqual(sent, [
            ("from stdin", {"agent": "coder", "actor": "proj-1", "new": False}),
            ('# Plan "zażółć"\n', {"agent": "other", "actor": "proj-1", "new": True}),
            ("do it", {"agent": "coder", "actor": "proj-1", "new": False}),
        ])

    def test_agent_of_the_repo(self):
        (self.home / "repo/src").mkdir(parents=True)
        (self.home / "repo/.tarkan").write_text("repo-agent\n")
        with contextlib.chdir(self.home / "repo/src"):
            self.run_cli("send", "proj-1", "x")
            self.run_cli("send", "proj-1", "x", "--agent", "other")
        (self.home / ".tarkan").mkdir()  # the tarkan home of a server
        self.run_cli("send", "proj-1", "x")
        agents = [task["metadata"]["agent"] for task in FakeDispatcher.tasks]
        self.assertEqual(agents, ["coder", "other", "repo-agent"])

    def test_status_and_cancel_by_actor(self):
        done = {"id": "old", "metadata": {"actor": "proj-1"}, "status": {"state": "TASK_STATE_COMPLETED"},
                "artifacts": [{"parts": [{"text": "all done"}]}]}
        FakeDispatcher.tasks.append(done)
        self.assertIn("all done", self.run_cli("status", "proj-1"))
        self.assertIn("no unfinished task", self.run_cli("cancel", "proj-1", code=1))
        self.run_cli("send", "proj-1", "more")
        self.assertEqual(len(self.run_cli("list").splitlines()), 2)
        self.assertIn("canceled", self.run_cli("cancel", "proj-1"))
        self.assertIn("no task of actor proj-2", self.run_cli("status", "proj-2", code=1))

    def test_errors(self):
        self.assertIn("no such agent", self.run_cli("send", "proj-1", "x", "--agent", "unknown", code=1))
        self.assertIn("the limit is", self.run_cli("send", "proj-1", "x" * 128 * 1024, code=1))
        (self.config / "agent").unlink()
        self.assertIn("no agent", self.run_cli("send", "proj-1", "x", code=1))
        (self.config / "dispatcher").write_text("http://127.0.0.1:1")
        self.assertIn("no answer", self.run_cli("check", code=1))
        (self.config / "dispatcher").unlink()
        self.assertIn("no dispatcher address", self.run_cli("check", code=1))


if __name__ == "__main__":
    unittest.main()
