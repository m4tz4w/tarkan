"""The agent server tarkan puts in every agent image, on port 8080.

GET  /healthz     200 once the server runs: the wakeup probe.
GET  /.well-known/agent-card.json
                  the A2A Agent Card: who this agent is and where to talk to it.
POST /a2a         A2A 1.0 over JSON-RPC (send the header "A2A-Version: 1.0"):
    SendMessage   starts a task: claude works on the text of the message.
                  Waits for the end of the task; the router cuts requests at
                  5 min, so long work needs configuration.returnImmediately.
                  A contextId from an earlier task continues its conversation.
    GetTask       the task's state, progress (status and history) and result
                  (artifacts).
    SendStreamingMessage
                  like SendMessage, but answers with a stream of Server-Sent
                  Events: the task, then every change until its end.
    SubscribeToTask
                  the same stream for a task that already runs. A closed
                  stream does not stop the task: subscribe again.
    CancelTask    stops claude and what it runs.
    ListTasks     all tasks, latest update first; filter by contextId, status.
A contextId is also the claude session id, so claude --resume accepts it.

Settings, from the agent's env:
  TARKAN_AGENT         the agent's name, set by tarkan build
  TARKAN_PLUGIN_DIRS   Claude Code plugin directories, separated by ':'
  TARKAN_TASK_TIMEOUT  seconds before a task is stopped (default 3600)
/opt/tarkan/PROMPT.md, when the agent has one, is appended to the system prompt.
/opt/tarkan/setup.sh, when the agent has one, runs once before the first claude
call. Unlike the image build and the golden boot, it runs with the egress
gateway, so it can log tools in with placeholders. A failed setup is retried
on the next request.
"""

import contextlib
import json
import os
import queue
import signal
import subprocess
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PROMPT_FILE = Path(os.environ.get("TARKAN_PROMPT_FILE", "/opt/tarkan/PROMPT.md"))
SETUP_FILE = Path(os.environ.get("TARKAN_SETUP_FILE", "/opt/tarkan/setup.sh"))
SETUP_TIMEOUT = 600
SETUP_LOCK = threading.Lock()
setup_done = False
A2A_VERSION = "1.0"
# Progress messages kept in a task's history, after the user's own message.
HISTORY_LIMIT = 500
# Seconds claude gets to end its own commands before it is killed.
STOP_GRACE = 5
# Seconds of silence before a stream sends a comment, so that proxies keep the
# connection and a client that has gone away is noticed.
KEEPALIVE = 15
TASK_STATES = {f"TASK_STATE_{name}" for name in (
    "SUBMITTED", "WORKING", "COMPLETED", "FAILED", "CANCELED", "INPUT_REQUIRED", "REJECTED",
    "AUTH_REQUIRED")}

# Guards TASKS, SESSIONS and the fields of every task.
LOCK = threading.Lock()
TASKS = {}
# contextId -> whether claude has started a session under that id.
SESSIONS = {}


def agent_card(host: str) -> dict:
    """The A2A Agent Card. host is the address the client reached us at: behind
    the proxy or the router, the agent cannot know it by itself."""
    return {
        "name": os.environ.get("TARKAN_AGENT", "tarkan-agent"),
        "description": "A coding agent: Claude Code working in a project's repository.",
        "version": "1.0.0",
        "supportedInterfaces": [
            {"url": f"http://{host}/a2a", "protocolBinding": "JSONRPC",
             "protocolVersion": A2A_VERSION},
        ],
        "capabilities": {"streaming": True, "pushNotifications": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [
            {"id": "code", "name": "Work on the code",
             "description": "Changes, tests and explains the code of the project.",
             "tags": ["coding"]},
        ],
    }


def claude_command(prompt: str, session: str, resume: bool) -> list[str]:
    command = ["claude", "-p", "--permission-mode", "bypassPermissions",
               # One JSON event per line while claude works.
               "--output-format", "stream-json", "--verbose",
               "--resume" if resume else "--session-id", session]
    for directory in os.environ.get("TARKAN_PLUGIN_DIRS", "").split(":"):
        if directory.strip():
            command += ["--plugin-dir", directory.strip()]
    if PROMPT_FILE.is_file():
        command += ["--append-system-prompt", PROMPT_FILE.read_text()]
    # "--" so that a prompt starting with "-" is not read as an option.
    return command + ["--", prompt]


def ensure_setup() -> tuple[bool, str]:
    """Run setup.sh once; concurrent requests wait for the first one."""
    global setup_done
    with SETUP_LOCK:
        if setup_done or not SETUP_FILE.is_file():
            return True, ""
        try:
            result = subprocess.run(["bash", str(SETUP_FILE)], capture_output=True, text=True,
                                    timeout=SETUP_TIMEOUT)
        except subprocess.TimeoutExpired:
            return False, f"setup.sh did not finish within {SETUP_TIMEOUT}s\n"
        if result.returncode != 0:
            return False, f"setup.sh failed with exit code {result.returncode}:\n{result.stderr or result.stdout}"
        setup_done = True
        return True, ""


class A2AError(Exception):
    def __init__(self, code: int, message: str, reason: str = ""):
        super().__init__(message)
        self.code = code
        self.reason = reason

    def to_json(self) -> dict:
        error = {"code": self.code, "message": str(self)}
        if self.reason:
            error["data"] = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo",
                              "reason": self.reason, "domain": "a2a-protocol.org"}]
        return error


def invalid_params(message: str) -> A2AError:
    return A2AError(-32602, message)


def unsupported(message: str) -> A2AError:
    return A2AError(-32004, message, "UNSUPPORTED_OPERATION")


class Task:
    """One A2A task: one run of claude. Use its methods with LOCK held."""

    def __init__(self, context_id: str, message_id: str, prompt: str):
        self.id = str(uuid.uuid4())
        self.context_id = context_id
        self.artifacts = []
        self.streams = []
        self.history = [self.message("ROLE_USER", prompt, message_id)]
        self.finished = threading.Event()
        self.canceled = False
        self.process = None
        self.killer = None
        self.set_status("TASK_STATE_SUBMITTED")

    def message(self, role: str, text: str, message_id: str = "") -> dict:
        return {"messageId": message_id or str(uuid.uuid4()), "role": role, "taskId": self.id,
                "contextId": self.context_id, "parts": [{"text": text}]}

    def set_status(self, state: str, text: str = "") -> None:
        self.state = state
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        previous = getattr(self, "status", {}).get("message")
        if previous:
            # The status holds only the latest message; older ones become history.
            self.history.append(previous)
            del self.history[1:-HISTORY_LIMIT]
        self.status = {"state": state, "timestamp": now.replace("+00:00", "Z")}
        if text:
            self.status["message"] = self.message("ROLE_AGENT", text)
        self.emit("statusUpdate", status=self.status)

    def emit(self, kind: str, **fields) -> None:
        for events in self.streams:
            events.put({kind: {"taskId": self.id, "contextId": self.context_id, **fields}})

    def subscribe(self, history_length: int | None = None) -> queue.Queue:
        """The task as it is now, then its events, then None at the end."""
        events = queue.Queue()
        events.put({"task": self.to_json(history_length)})
        if self.finished.is_set():
            events.put(None)
        else:
            self.streams.append(events)
        return events

    def finish(self, ok: bool, output: str) -> None:
        if ok:
            artifact = {"artifactId": "result", "name": "result", "parts": [{"text": output}]}
            self.artifacts.append(artifact)
            self.emit("artifactUpdate", artifact=artifact, lastChunk=True)
            self.set_status("TASK_STATE_COMPLETED")
        elif self.canceled:
            self.set_status("TASK_STATE_CANCELED")
        else:
            self.set_status("TASK_STATE_FAILED", output)
        self.finished.set()
        for events in self.streams:
            events.put(None)
        self.streams.clear()

    def stop(self) -> None:
        """Ask claude to end; kill it if it does not."""
        if self.process and not self.killer:
            self.signal(signal.SIGTERM)
            self.killer = threading.Timer(STOP_GRACE, self.signal, [signal.SIGKILL])
            self.killer.daemon = True
            self.killer.start()

    def signal(self, number: int) -> None:
        # The whole group: claude's children can keep its stdout open.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.process.pid, number)

    def to_json(self, history_length: int | None = None, artifacts: bool = True) -> dict:
        data = {"id": self.id, "contextId": self.context_id, "status": self.status}
        if artifacts:
            data["artifacts"] = list(self.artifacts)
        if history_length != 0:
            data["history"] = self.history[-(history_length or 0):]
        return data


def describe(event: dict) -> list[str]:
    """Short progress lines for one stream-json event."""
    lines = []
    if event.get("type") == "assistant":
        for part in event.get("message", {}).get("content", []):
            if part.get("type") == "tool_use":
                args = part.get("input", {})
                detail = (args.get("command") or args.get("file_path") or args.get("pattern")
                          or args.get("description") or args.get("prompt") or "")
                lines.append(f"{part.get('name')}: {first_line(str(detail))}")
            elif part.get("type") == "text" and part.get("text", "").strip():
                lines.append(first_line(part["text"]))
    return lines


def first_line(text: str) -> str:
    return text.strip().partition("\n")[0][:200]


def run_claude(task: Task, prompt: str, timeout: float) -> tuple[bool, str]:
    """Run claude to its end, reporting progress on the task."""
    ok, error = ensure_setup()
    if not ok:
        return False, error
    timed_out = threading.Event()
    result = None
    # stderr goes to a file: a pipe nobody reads would block claude once full.
    with tempfile.TemporaryFile("w+") as stderr:
        with LOCK:
            if task.canceled:
                return False, ""
            task.set_status("TASK_STATE_WORKING")
            command = claude_command(prompt, task.context_id, SESSIONS[task.context_id])
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=stderr, text=True,
                                       start_new_session=True)
            task.process = process

        def on_timeout():
            timed_out.set()
            with LOCK:
                task.stop()

        timer = threading.Timer(timeout, on_timeout)
        timer.start()
        try:
            for line in process.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("type") == "result":
                    result = event
                with LOCK:
                    if event.get("session_id"):
                        SESSIONS[task.context_id] = True
                    for step in describe(event):
                        task.set_status("TASK_STATE_WORKING", step)
            process.wait()
        finally:
            timer.cancel()
            process.stdout.close()
            with LOCK:
                if task.killer:
                    task.killer.cancel()
        stderr.seek(0)
        errors = stderr.read()
    if result is not None and not result.get("is_error") and process.returncode == 0:
        return True, result.get("result", "")
    if timed_out.is_set():
        return False, f"claude did not finish within {timeout:.0f}s"
    return False, (result or {}).get("result") or errors or f"claude exited with {process.returncode}"


def run_task(task: Task, prompt: str) -> None:
    try:
        ok, output = run_claude(task, prompt, float(os.environ.get("TARKAN_TASK_TIMEOUT", "3600")))
    except Exception as err:  # a task must never stay "working" for ever
        ok, output = False, f"{type(err).__name__}: {err}"
    with LOCK:
        task.finish(ok, output)


def find_task(task_id) -> Task:
    """Call with LOCK held."""
    if not isinstance(task_id, str) or task_id not in TASKS:
        raise A2AError(-32001, "Task not found", "TASK_NOT_FOUND")
    return TASKS[task_id]


def history_length(params: dict) -> int | None:
    value = params.get("historyLength")
    if value is not None and (type(value) is not int or value < 0):
        raise invalid_params("historyLength must be a number, 0 or more")
    return value


def message_text(message: dict) -> str:
    parts = message.get("parts")
    if not isinstance(parts, list) or not parts:
        raise invalid_params("message.parts must have at least one part")
    for part in parts:
        if not isinstance(part, dict) or not isinstance(part.get("text"), str):
            raise A2AError(-32005, "Only text parts are supported", "CONTENT_TYPE_NOT_SUPPORTED")
    text = "\n".join(part["text"] for part in parts)
    if not text.strip():
        raise invalid_params("the message has no text")
    return text


def start_task(params: dict) -> tuple[Task, dict]:
    """Check a SendMessageRequest and start its task; also returns its configuration."""
    message = params.get("message")
    configuration = params.get("configuration") or {}
    if not isinstance(message, dict) or not isinstance(configuration, dict):
        raise invalid_params("message and configuration must be objects")
    if not isinstance(message.get("messageId"), str) or not message["messageId"]:
        raise invalid_params("message.messageId is required")
    if message.get("role") != "ROLE_USER":
        raise invalid_params("message.role must be ROLE_USER")
    prompt = message_text(message)
    history_length(configuration)
    context_id = message.get("contextId")
    with LOCK:
        if message.get("taskId"):
            task = find_task(message["taskId"])
            if context_id and context_id != task.context_id:
                raise invalid_params("contextId is not the context of this task")
            # claude -p takes one prompt, so a task takes one message.
            raise unsupported("A task takes one message; send the next one with only its contextId")
        if not context_id:
            context_id = str(uuid.uuid4())
            SESSIONS[context_id] = False
        elif not isinstance(context_id, str) or context_id not in SESSIONS:
            raise invalid_params("Unknown contextId; leave it out to start a new conversation")
        elif any(t.context_id == context_id and not t.finished.is_set() for t in TASKS.values()):
            # Two claude processes would write to one session.
            raise unsupported("Another task is still running in this context")
        task = Task(context_id, message["messageId"], prompt)
        TASKS[task.id] = task
    threading.Thread(target=run_task, args=(task, prompt), daemon=True).start()
    return task, configuration


def send_message(params: dict) -> dict:
    task, configuration = start_task(params)
    if not configuration.get("returnImmediately"):
        task.finished.wait()
    with LOCK:
        return {"task": task.to_json(history_length(configuration))}


def stream_message(params: dict) -> queue.Queue:
    task, configuration = start_task(params)
    with LOCK:
        return task.subscribe(history_length(configuration))


def subscribe_to_task(params: dict) -> queue.Queue:
    with LOCK:
        task = find_task(params.get("id"))
        if task.finished.is_set():
            raise unsupported(f"Task is already over: {task.state}; use GetTask")
        return task.subscribe()


def get_task(params: dict) -> dict:
    length = history_length(params)
    with LOCK:
        return find_task(params.get("id")).to_json(length)


def cancel_task(params: dict) -> dict:
    with LOCK:
        task = find_task(params.get("id"))
        if task.finished.is_set():
            raise A2AError(-32002, f"Task is already over: {task.state}", "TASK_NOT_CANCELABLE")
        task.canceled = True
        task.stop()
    # Not for ever: a task that still waits for setup.sh ends only after it.
    task.finished.wait(STOP_GRACE + 5)
    with LOCK:
        return task.to_json()


def list_tasks(params: dict) -> dict:
    length = history_length(params)
    size = params.get("pageSize", 50)
    if type(size) is not int or not 1 <= size <= 100:
        raise invalid_params("pageSize must be a number from 1 to 100")
    state = params.get("status")
    if state and state not in TASK_STATES:
        raise invalid_params(f"status must be one of {', '.join(sorted(TASK_STATES))}")
    after = params.get("statusTimestampAfter")
    if after:
        try:
            after = parse_time(after)
        except (ValueError, TypeError, AttributeError):
            raise invalid_params("statusTimestampAfter must be like 2026-01-31T10:00:00Z") from None

    def position(task: Task) -> str:
        return f"{task.status['timestamp']} {task.id}"

    with LOCK:
        found = [task for task in TASKS.values()
                 if (not params.get("contextId") or task.context_id == params["contextId"])
                 and (not state or task.state == state)
                 and (not after or parse_time(task.status["timestamp"]) >= after)]
        found.sort(key=position, reverse=True)
        # A page token is the position of the last task on the page before.
        token = params.get("pageToken")
        rest = [task for task in found if position(task) < str(token)] if token else found
        page = rest[:size]
        return {"tasks": [task.to_json(length, bool(params.get("includeArtifacts")))
                          for task in page],
                "nextPageToken": position(page[-1]) if len(rest) > size else "",
                "pageSize": size, "totalSize": len(found)}


def parse_time(text: str) -> datetime:
    time = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if time.tzinfo is None:
        raise ValueError("no time zone")
    return time


METHODS = {"SendMessage": send_message, "GetTask": get_task, "CancelTask": cancel_task,
           "ListTasks": list_tasks, "SendStreamingMessage": stream_message,
           "SubscribeToTask": subscribe_to_task}


def call(request, version: str) -> dict:
    """Answer one JSON-RPC request. The result of a streaming method is a queue of events."""
    request_id = request.get("id") if isinstance(request, dict) else None
    try:
        if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
                or not isinstance(request.get("method"), str)):
            raise A2AError(-32600, "Not a JSON-RPC 2.0 request")
        if version != A2A_VERSION:
            # No version means 0.3 in the specification.
            raise A2AError(-32009, f"A2A version {version or '0.3'} is not supported; "
                           f"send the header A2A-Version: {A2A_VERSION}", "VERSION_NOT_SUPPORTED")
        method = request["method"]
        if "PushNotificationConfig" in method:
            raise A2AError(-32003, "Push notifications are not supported",
                           "PUSH_NOTIFICATION_NOT_SUPPORTED")
        if method == "GetExtendedAgentCard":
            raise unsupported(f"{method} is not supported")
        if method not in METHODS:
            raise A2AError(-32601, f"Method not found: {method}")
        params = request.get("params", {})
        if not isinstance(params, dict):
            raise invalid_params("params must be an object")
        return {"jsonrpc": "2.0", "id": request_id, "result": METHODS[method](params)}
    except A2AError as err:
        return {"jsonrpc": "2.0", "id": request_id, "error": err.to_json()}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            self.reply(200, "ok")
        elif self.path == "/.well-known/agent-card.json":
            card = agent_card(self.headers.get("Host", "localhost:8080"))
            self.reply(200, json.dumps(card), "application/json")
        else:
            self.reply(404, "not found\n")

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        url = urlparse(self.path)
        if url.path != "/a2a":
            self.reply(404, "not found\n")
            return
        version = (self.headers.get("A2A-Version")
                   or parse_qs(url.query).get("A2A-Version", [""])[0])
        try:
            request = json.loads(body)
        except ValueError:
            error = A2AError(-32700, "Invalid JSON payload").to_json()
            answer = {"jsonrpc": "2.0", "id": None, "error": error}
        else:
            answer = call(request, version)
        if isinstance(answer.get("result"), queue.Queue):
            self.stream(answer["id"], answer["result"])
        else:
            self.reply(200, json.dumps(answer) + "\n", "application/json")

    def stream(self, request_id, events: queue.Queue):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        # No Content-Length: the end of the connection ends the stream.
        self.send_header("Connection", "close")
        self.end_headers()
        # A client that leaves ends its stream, not the task.
        with contextlib.suppress(ConnectionError):
            while True:
                try:
                    event = events.get(timeout=KEEPALIVE)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    continue
                if event is None:
                    return
                data = json.dumps({"jsonrpc": "2.0", "id": request_id, "result": event})
                self.wfile.write(f"data: {data}\n\n".encode())

    def reply(self, status, body, content_type="text/plain; charset=utf-8"):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    print("tarkan agent listening on :8080", flush=True)
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
