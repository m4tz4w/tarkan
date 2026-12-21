"""The agent server tarkan puts in every agent image, on port 8080.

GET  /healthz     200 once the server runs: the wakeup probe.
POST /            run claude on the body as prompt and wait for the answer.
                  Fine for short questions: the router cuts requests at 5 min.
POST /jobs        start claude in the background, answer {"id": ...} at once.
                  ?session=<session_id> continues that claude conversation.
GET  /jobs/<id>   {"id", "status": running|done|failed, "output", "progress",
                  "session_id", "started", "finished"}. progress lists the
                  steps so far, one line per tool call or message.

Settings, from the agent's env:
  TARKAN_PLUGIN_DIRS   Claude Code plugin directories, separated by ':'
  TARKAN_JOB_TIMEOUT   seconds before a job is stopped (default 3600)
/opt/tarkan/PROMPT.md, when the agent has one, is appended to the system prompt.
/opt/tarkan/setup.sh, when the agent has one, runs once before the first claude
call. Unlike the image build and the golden boot, it runs with the egress
gateway, so it can log tools in with placeholders. A failed setup is retried
on the next request.
"""

import json
import os
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PROMPT_FILE = Path(os.environ.get("TARKAN_PROMPT_FILE", "/opt/tarkan/PROMPT.md"))
SETUP_FILE = Path(os.environ.get("TARKAN_SETUP_FILE", "/opt/tarkan/setup.sh"))
SETUP_TIMEOUT = 600
SETUP_LOCK = threading.Lock()
setup_done = False
SYNC_TIMEOUT = 600
JOBS = {}
JOBS_LOCK = threading.Lock()


PROGRESS_LINES = 500


def claude_command(prompt: str, stream: bool = False, session: str = "") -> list[str]:
    command = ["claude", "-p", "--permission-mode", "bypassPermissions"]
    if stream:
        # One JSON event per line while claude works.
        command += ["--output-format", "stream-json", "--verbose"]
    if session:
        command += ["--resume", session]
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


def run_claude(prompt: str, timeout: float) -> tuple[bool, str]:
    ok, error = ensure_setup()
    if not ok:
        return False, error
    try:
        result = subprocess.run(claude_command(prompt), capture_output=True, text=True,
                                timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"claude did not finish within {timeout:.0f}s\n"
    if result.returncode == 0:
        return True, result.stdout
    return False, result.stderr or result.stdout


def describe(event: dict) -> list[str]:
    """Short progress lines for one stream-json event."""
    lines = []
    if event.get("type") == "assistant":
        for part in event.get("message", {}).get("content", []):
            if part.get("type") == "tool_use":
                args = part.get("input", {})
                detail = (args.get("command") or args.get("file_path") or args.get("pattern")
                          or args.get("description") or args.get("prompt") or "")
                lines.append(f"{part.get('name')}: {str(detail).splitlines()[0][:200] if detail else ''}")
            elif part.get("type") == "text" and part.get("text", "").strip():
                lines.append("says: " + part["text"].strip().splitlines()[0][:200])
    return lines


def run_job(job_id: str, prompt: str, session: str, timeout: float) -> None:
    def update(**fields):
        with JOBS_LOCK:
            JOBS[job_id].update(fields)

    ok, error = ensure_setup()
    if not ok:
        update(status="failed", output=error, finished=time.time())
        return
    process = subprocess.Popen(claude_command(prompt, stream=True, session=session),
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    timer = threading.Timer(timeout, process.kill)
    timer.start()
    result = None
    for line in process.stdout:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("session_id"):
            update(session_id=event["session_id"])
        if event.get("type") == "result":
            result = event
        steps = describe(event)
        if steps:
            with JOBS_LOCK:
                progress = JOBS[job_id]["progress"]
                progress.extend(steps)
                del progress[:-PROGRESS_LINES]
    stderr = process.stderr.read()
    process.wait()
    timed_out = not timer.is_alive()
    timer.cancel()
    if timed_out:
        update(status="failed", output=f"claude did not finish within {timeout:.0f}s\n",
               finished=time.time())
    elif result is not None and not result.get("is_error") and process.returncode == 0:
        update(status="done", output=result.get("result", ""), finished=time.time())
    else:
        output = (result or {}).get("result") or stderr or f"claude exited with {process.returncode}\n"
        update(status="failed", output=output, finished=time.time())


def start_job(prompt: str, session: str = "") -> str:
    job_id = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        JOBS[job_id] = {"id": job_id, "status": "running", "output": "", "progress": [],
                        "session_id": session or None, "started": time.time(), "finished": None}

    def work():
        run_job(job_id, prompt, session, float(os.environ.get("TARKAN_JOB_TIMEOUT", "3600")))

    threading.Thread(target=work, daemon=True).start()
    return job_id


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            self.reply(200, "ok")
        elif self.path.startswith("/jobs/"):
            with JOBS_LOCK:
                job = dict(JOBS.get(self.path.removeprefix("/jobs/"), {}))
            if job:
                self.reply_json(200, job)
            else:
                self.reply(404, "no such job\n")
        else:
            self.reply(404, "not found\n")

    def do_POST(self):
        prompt = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        if not prompt.strip():
            self.reply(400, "send the prompt as the request body\n")
        elif self.path == "/jobs" or self.path.startswith("/jobs?"):
            query = parse_qs(urlparse(self.path).query)
            self.reply_json(202, {"id": start_job(prompt, query.get("session", [""])[0])})
        elif self.path == "/":
            ok, output = run_claude(prompt, SYNC_TIMEOUT)
            self.reply(200 if ok else 500, output)
        else:
            self.reply(404, "not found\n")

    def reply_json(self, status, data):
        self.reply(status, json.dumps(data) + "\n", "application/json")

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
