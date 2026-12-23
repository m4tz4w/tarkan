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

# Prints its arguments, one per line, as the result.
FAKE_CLAUDE = """#!/usr/bin/env python3
import json, signal, sys, time
def event(**fields): print(json.dumps(fields), flush=True)
def says(*content): event(type="assistant", message={"content": list(content)})
prompt = sys.argv[-1]
if "fail" in prompt:
    sys.exit("boom")
event(type="system", subtype="init", session_id="s-1")
print("not json", flush=True)
says({"type": "text", "text": "Looking at it"},
     {"type": "tool_use", "name": "Bash", "input": {"command": "pytest -q\\nmore"}})
if "slow" in prompt:
    time.sleep(1)
if "stubborn" in prompt:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if "hang" in prompt:
    time.sleep(30)
says({"type": "tool_use", "name": "Read", "input": {"file_path": "/app/x.py"}})
event(type="result", is_error=False, session_id="s-1", result="\\n".join(sys.argv[1:]))
"""


def load_server():
    with as_file(files("tarkan").joinpath("commands", "build", "server.py")) as path:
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
               "TARKAN_SETUP_FILE": str(self.setup), "TARKAN_AGENT": "coder",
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

    def request(self, path, body=None, headers=None):
        req = urllib.request.Request(self.url + path, data=body and body.encode(),
                                     headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as err:
            return err.code, err.read().decode()

    def rpc(self, method, params, version="1.0"):
        body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": method, "params": params})
        status, answer = self.request("/a2a", body, {"A2A-Version": version})
        answer = json.loads(answer)
        self.assertEqual((status, answer["jsonrpc"], answer["id"]), (200, "2.0", 7))
        return answer

    def send(self, text, configuration=None, **fields):
        message = {"messageId": "m-1", "role": "ROLE_USER", "parts": [{"text": text}], **fields}
        return self.rpc("SendMessage", {"message": message, "configuration": configuration or {}})

    def run_task(self, text, **fields):
        return self.send(text, **fields)["result"]["task"]

    def output(self, task):
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        return task["artifacts"][0]["parts"][0]["text"]

    def texts(self, task):
        return [message["parts"][0]["text"] for message in task["history"]]

    def test_send_message_waits_for_the_result(self):
        self.prompt.write_text("Use the Jira API.")
        task = self.run_task("-hello")
        output = self.output(task)
        self.assertIn("--plugin-dir\n/app/plugins/a\n--plugin-dir\n/app/plugins/b", output)
        self.assertIn("--append-system-prompt\nUse the Jira API.", output)
        self.assertIn(f"--session-id\n{task['contextId']}\n", output)
        self.assertEqual(output.splitlines()[-2:], ["--", "-hello"])
        self.assertEqual(self.texts(task),
                         ["-hello", "Looking at it", "Bash: pytest -q", "Read: /app/x.py"])
        self.assertEqual([m["role"] for m in task["history"][:2]], ["ROLE_USER", "ROLE_AGENT"])

    def test_return_immediately_and_get_task(self):
        started = self.send("slow task", {"returnImmediately": True})["result"]["task"]
        self.assertNotIn(started["status"]["state"], ("TASK_STATE_COMPLETED", "TASK_STATE_FAILED"))
        busy = self.send("me too", contextId=started["contextId"])
        self.assertEqual(busy["error"]["code"], -32004)
        for _ in range(100):
            task = self.rpc("GetTask", {"id": started["id"], "historyLength": 2})["result"]
            if task["status"]["state"] == "TASK_STATE_COMPLETED":
                break
            time.sleep(0.05)
        self.assertIn("slow task", self.output(task))
        self.assertEqual(self.texts(task), ["Bash: pytest -q", "Read: /app/x.py"])
        self.assertNotIn("history", self.rpc("GetTask", {"id": started["id"], "historyLength": 0})["result"])

    def test_same_context_resumes_the_claude_session(self):
        first = self.run_task("one")
        second = self.run_task("two", contextId=first["contextId"])
        self.assertNotEqual(second["id"], first["id"])
        self.assertIn(f"--resume\n{first['contextId']}\n", self.output(second))

    def test_failed_claude_fails_the_task(self):
        task = self.run_task("fail please")
        self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
        self.assertEqual(task["status"]["message"]["parts"], [{"text": "boom\n"}])
        self.assertEqual(task["artifacts"], [])
        # No session was started, so there is nothing to resume.
        retry = self.run_task("again", contextId=task["contextId"])
        self.assertIn("--session-id", self.output(retry))

    def test_a_task_is_stopped_after_the_timeout(self):
        with mock.patch.dict(os.environ, {"TARKAN_TASK_TIMEOUT": "0.5"}):
            task = self.run_task("hang")
        self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
        self.assertIn("did not finish", task["status"]["message"]["parts"][0]["text"])

    def open_stream(self, method, params):
        body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": method, "params": params})
        req = urllib.request.Request(self.url + "/a2a", data=body.encode(),
                                     headers={"A2A-Version": "1.0"})
        resp = urllib.request.urlopen(req, timeout=10)
        self.addCleanup(resp.close)
        self.assertEqual(resp.headers["Content-Type"], "text/event-stream")
        return resp

    def events(self, resp):
        lines = [line for line in resp.read().decode().split("\n\n") if line.startswith("data: ")]
        answers = [json.loads(line.removeprefix("data: ")) for line in lines]
        self.assertEqual({answer["id"] for answer in answers}, {7})
        return [answer["result"] for answer in answers]

    def steps(self, events):
        return [event["statusUpdate"]["status"]["message"]["parts"][0]["text"]
                for event in events if "message" in event.get("statusUpdate", {}).get("status", {})]

    def test_streaming_message_sends_every_step_and_the_result(self):
        self.setup.write_text("sleep 0.3\n")  # subscribed before claude starts
        message = {"messageId": "m-1", "role": "ROLE_USER", "parts": [{"text": "go"}]}
        events = self.events(self.open_stream("SendStreamingMessage", {"message": message}))
        task = events[0]["task"]
        self.assertEqual(self.steps(events), ["Looking at it", "Bash: pytest -q", "Read: /app/x.py"])
        self.assertIn("go", events[-2]["artifactUpdate"]["artifact"]["parts"][0]["text"])
        self.assertEqual(events[-1]["statusUpdate"]["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual({(e["statusUpdate"]["taskId"], e["statusUpdate"]["contextId"])
                          for e in events if "statusUpdate" in e}, {(task["id"], task["contextId"])})

    def test_subscribers_get_the_same_events_and_may_leave(self):
        self.server_module.KEEPALIVE = 0.1
        self.setup.write_text("sleep 0.5\n")
        task = self.send("slow", {"returnImmediately": True})["result"]["task"]
        self.open_stream("SubscribeToTask", {"id": task["id"]}).close()
        streams = [self.open_stream("SubscribeToTask", {"id": task["id"]}) for _ in range(2)]
        self.assertTrue(streams[0].readline().startswith(b"data: "))
        self.assertEqual(streams[0].readline(), b"\n")
        self.assertEqual(streams[0].readline(), b": keepalive\n")
        first, second = (self.events(stream) for stream in streams)
        self.assertEqual(second[0]["task"]["id"], task["id"])
        self.assertEqual(first, second[1:])
        self.assertEqual(second[-1]["statusUpdate"]["status"]["state"], "TASK_STATE_COMPLETED")

    def test_cancel_ends_the_stream(self):
        task = self.send("hang", {"returnImmediately": True})["result"]["task"]
        stream = self.open_stream("SubscribeToTask", {"id": task["id"]})
        self.rpc("CancelTask", {"id": task["id"]})
        self.assertEqual(self.events(stream)[-1]["statusUpdate"]["status"]["state"],
                         "TASK_STATE_CANCELED")

    def start_and_cancel(self, text):
        task = self.send(text, {"returnImmediately": True})["result"]["task"]
        for _ in range(100):
            task = self.rpc("GetTask", {"id": task["id"]})["result"]
            if len(task["history"]) > 1:  # claude is up and past its first step
                break
            time.sleep(0.05)
        return self.rpc("CancelTask", {"id": task["id"]})["result"]

    def test_cancel_stops_claude_and_frees_the_context(self):
        task = self.start_and_cancel("hang")
        self.assertEqual(task["status"]["state"], "TASK_STATE_CANCELED")
        self.assertIsNotNone(self.server_module.TASKS[task["id"]].process.poll())
        self.assertEqual(self.rpc("CancelTask", {"id": task["id"]})["error"]["code"], -32002)
        self.assertIn("--resume", self.output(self.run_task("go on", contextId=task["contextId"])))

    def test_cancel_kills_a_claude_that_does_not_stop(self):
        self.server_module.STOP_GRACE = 0.3
        task = self.start_and_cancel("stubborn hang")
        self.assertEqual(task["status"]["state"], "TASK_STATE_CANCELED")

    def test_cancel_during_setup_never_starts_claude(self):
        self.setup.write_text("sleep 0.5\n")
        task = self.send("one", {"returnImmediately": True})["result"]["task"]
        task = self.rpc("CancelTask", {"id": task["id"]})["result"]
        self.assertEqual(task["status"]["state"], "TASK_STATE_CANCELED")
        self.assertIsNone(self.server_module.TASKS[task["id"]].process)

    def test_list_tasks(self):
        one, two, failed = (self.run_task(text) for text in ("one", "two", "fail"))

        def ids(**params):
            answer = self.rpc("ListTasks", params)["result"]
            return [task["id"] for task in answer["tasks"]]

        self.assertEqual(ids(), [failed["id"], two["id"], one["id"]])
        self.assertEqual(ids(contextId=one["contextId"]), [one["id"]])
        self.assertEqual(ids(status="TASK_STATE_FAILED"), [failed["id"]])
        self.assertEqual(ids(statusTimestampAfter=two["status"]["timestamp"]),
                         [failed["id"], two["id"]])
        first = self.rpc("ListTasks", {"pageSize": 2, "historyLength": 0})["result"]
        self.assertEqual((first["pageSize"], first["totalSize"]), (2, 3))
        self.assertNotIn("artifacts", first["tasks"][0])
        self.assertNotIn("history", first["tasks"][0])
        last = self.rpc("ListTasks", {"pageSize": 2, "pageToken": first["nextPageToken"],
                                      "includeArtifacts": True})["result"]
        self.assertEqual([task["id"] for task in last["tasks"]], [one["id"]])
        self.assertEqual(last["nextPageToken"], "")
        self.assertEqual(last["tasks"][0]["artifacts"], one["artifacts"])
        for bad in ({"pageSize": 0}, {"status": "done"}, {"statusTimestampAfter": "today"}):
            self.assertEqual(self.rpc("ListTasks", bad)["error"]["code"], -32602)

    def test_errors(self):
        done = self.run_task("one")

        def code(answer):
            return answer["error"]["code"]

        self.assertEqual(code(self.rpc("GetTask", {"id": "nope"})), -32001)
        self.assertEqual(code(self.rpc("GetTask", {"id": done["id"], "historyLength": -1})), -32602)
        self.assertEqual(code(self.rpc("GetTask", {"id": done["id"]}, version="")), -32009)
        self.assertEqual(code(self.rpc("GetTask", [])), -32602)
        self.assertEqual(code(self.rpc("Nope", {})), -32601)
        self.assertEqual(code(self.rpc("CancelTask", {"id": "nope"})), -32001)
        self.assertEqual(code(self.rpc("SendStreamingMessage", {})), -32602)
        self.assertEqual(code(self.rpc("SubscribeToTask", {"id": "nope"})), -32001)
        self.assertEqual(code(self.rpc("SubscribeToTask", {"id": done["id"]})), -32004)
        self.assertEqual(code(self.rpc("GetExtendedAgentCard", {})), -32004)
        self.assertEqual(code(self.rpc("ListTaskPushNotificationConfigs", {})), -32003)
        self.assertEqual(code(self.rpc("SendMessage", {})), -32602)
        self.assertEqual(code(self.send(" ")), -32602)
        self.assertEqual(code(self.send("x", parts=[{"url": "http://x"}])), -32005)
        self.assertEqual(code(self.send("x", contextId="nope")), -32602)
        self.assertEqual(code(self.send("x", taskId="nope")), -32001)
        self.assertEqual(code(self.send("x", taskId=done["id"])), -32004)
        self.assertEqual(code(self.send("x", taskId=done["id"], contextId="other")), -32602)
        self.assertEqual(code(json.loads(self.request("/a2a", "{")[1])), -32700)
        self.assertEqual(code(json.loads(self.request("/a2a", "[]")[1])), -32600)

    def test_agent_card_points_at_the_address_the_client_used(self):
        status, body = self.request("/.well-known/agent-card.json")
        self.assertEqual(status, 200)
        card = json.loads(body)
        self.assertEqual(card["name"], "coder")
        self.assertEqual(card["supportedInterfaces"], [
            {"url": f"{self.url}/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}])

    def test_setup_runs_once_before_claude(self):
        self.setup.write_text(f"echo ran >> {self.setup_log}\n")
        self.assertEqual(self.request("/healthz"), (200, "ok"))
        self.assertFalse(self.setup_log.exists())  # not at golden time
        self.output(self.run_task("one"))
        self.output(self.run_task("two"))
        self.assertEqual(self.setup_log.read_text(), "ran\n")

    def test_failed_setup_is_reported_and_retried(self):
        self.setup.write_text(f"echo try >> {self.setup_log}; echo no login >&2; exit 2\n")
        task = self.run_task("hi")
        self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
        error = task["status"]["message"]["parts"][0]["text"]
        self.assertIn("setup.sh failed with exit code 2", error)
        self.assertIn("no login", error)
        self.setup.write_text(f"echo ok >> {self.setup_log}\n")
        self.output(self.run_task("hi"))
        self.assertEqual(self.setup_log.read_text(), "try\nok\n")

    def test_unknown_paths(self):
        self.assertEqual(self.request("/nope")[0], 404)
        self.assertEqual(self.request("/", "hi")[0], 404)
        self.assertEqual(self.request("/healthz"), (200, "ok"))


if __name__ == "__main__":
    unittest.main()
