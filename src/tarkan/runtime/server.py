"""The agent server tarkan puts in every agent image, on port 8080.

GET  /healthz     200 once the server runs: the wakeup probe.
POST /            run claude on the body as prompt and wait for the answer.
                  Fine for short questions: the router cuts requests at 5 min.
POST /jobs        start claude in the background, answer {"id": ...} at once.
GET  /jobs/<id>   {"id", "status": running|done|failed, "output", "started", "finished"}.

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

PROMPT_FILE = Path(os.environ.get("TARKAN_PROMPT_FILE", "/opt/tarkan/PROMPT.md"))
SETUP_FILE = Path(os.environ.get("TARKAN_SETUP_FILE", "/opt/tarkan/setup.sh"))
SETUP_TIMEOUT = 600
SETUP_LOCK = threading.Lock()
setup_done = False
SYNC_TIMEOUT = 600
JOBS = {}
JOBS_LOCK = threading.Lock()


def claude_command(prompt: str) -> list[str]:
    command = ["claude", "-p", "--permission-mode", "bypassPermissions"]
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


def start_job(prompt: str) -> str:
    job_id = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        JOBS[job_id] = {"id": job_id, "status": "running", "output": "",
                        "started": time.time(), "finished": None}

    def work():
        ok, output = run_claude(prompt, float(os.environ.get("TARKAN_JOB_TIMEOUT", "3600")))
        with JOBS_LOCK:
            JOBS[job_id].update(status="done" if ok else "failed", output=output,
                                finished=time.time())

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
        elif self.path == "/jobs":
            self.reply_json(202, {"id": start_job(prompt)})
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
