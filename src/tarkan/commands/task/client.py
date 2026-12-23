"""Client of the dispatcher (A2A over HTTP): the part of tarkan that also runs
away from the server, for example on a laptop.

Settings are one-line files in ~/.config/tarkan:
  dispatcher  its address, like http://100.x.y.z:8090 ($TARKAN_DISPATCHER wins)
  agent       the default agent, for repos without a .tarkan file
"""

import json
import os
import re
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from tarkan.commands.task.task import Task

# claude gets the prompt as one argument; this is Linux's limit for one.
MAX_PROMPT = 128 * 1024 - 1
TASK_ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# The dispatcher is on the tailnet: never go through an HTTP proxy.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class DispatcherError(Exception):
    """The dispatcher cannot be reached or refused the request."""


def config_dir() -> Path:
    return Path.home() / ".config/tarkan"


def setting(name: str) -> str:
    return first_line(config_dir() / name)


def repo_agent() -> str:
    """The agent named in .tarkan, in this directory or the nearest one above it."""
    here = Path.cwd()
    # ~/.tarkan is a directory on the server, so it never counts.
    return next((first_line(d / ".tarkan") for d in (here, *here.parents) if (d / ".tarkan").is_file()), "")


def first_line(path: Path) -> str:
    return (path.read_text().splitlines() or [""])[0].strip() if path.is_file() else ""


def address() -> str:
    url = os.environ.get("TARKAN_DISPATCHER", "").strip() or setting("dispatcher")
    if not url:
        raise DispatcherError("no dispatcher address; put http://<tailscale ip>:8090 "
                              f"in {config_dir() / 'dispatcher'}")
    return url.rstrip("/")


def fetch(request: urllib.request.Request | str, timeout: int) -> dict:
    try:
        with OPENER.open(request, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as err:
        with err:
            body = err.read().decode(errors="replace")[:500]
        raise DispatcherError(f"the dispatcher answered HTTP {err.code}: {body}") from None
    except (OSError, ValueError) as err:
        raise DispatcherError(f"no answer from the dispatcher: {err}") from None


def call(method: str, params: dict, timeout: int = 30) -> dict:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    answer = fetch(urllib.request.Request(
        address() + "/a2a", json.dumps(body).encode(),
        {"Content-Type": "application/json", "A2A-Version": "1.0"}), timeout)
    if "error" in answer:
        raise DispatcherError(answer["error"].get("message"))
    return answer["result"]


def check() -> str:
    """The name in the dispatcher's Agent Card."""
    return fetch(address() + "/.well-known/agent-card.json", 10)["name"]


def send_message(actor: str, prompt: str, agent: str = "", new: bool = False) -> Task:
    agent = agent or repo_agent() or setting("agent")
    if not agent:
        raise DispatcherError("no agent; give --agent NAME, or put the name in .tarkan "
                              f"in the repo or in {config_dir() / 'agent'}")
    size = len(prompt.encode())
    if size > MAX_PROMPT:
        raise DispatcherError(f"the prompt has {size} bytes, the limit is {MAX_PROMPT}")
    answer = call("SendMessage", {
        "message": {"messageId": str(uuid.uuid4()), "role": "ROLE_USER", "parts": [{"text": prompt}]},
        "metadata": {"agent": agent, "actor": actor, "new": new},
        "configuration": {"returnImmediately": True},
    })
    return Task.from_a2a(answer["task"])


def list_tasks() -> list[Task]:
    """All tasks, newest first."""
    found, token = [], ""
    while True:
        params = {"pageSize": 100, "historyLength": 1}
        if token:
            params["pageToken"] = token
        page = call("ListTasks", params)
        found += [Task.from_a2a(task) for task in page.get("tasks") or []]
        token = page.get("nextPageToken")
        if not token:
            return found


def get_task(name: str) -> Task:
    return Task.from_a2a(call("GetTask", {"id": find(name)}))


def cancel_task(name: str) -> Task:
    # The answer comes after the agent stopped and its actor is suspended.
    return Task.from_a2a(call("CancelTask", {"id": find(name, unfinished=True)}, timeout=360))


def find(name: str, unfinished: bool = False) -> str:
    """The id of a task, given that id or the name of its actor."""
    if TASK_ID.fullmatch(name):
        return name
    found = [task for task in list_tasks() if task.actor == name]
    if unfinished:
        found = [task for task in found if not task.finished]
        if len(found) > 1:
            ids = "\n".join(f"  {task.id}  {task.state}" for task in found)
            raise DispatcherError(f"{name} has more than one unfinished task, give an id:\n{ids}")
    if not found:
        raise DispatcherError(f"no {'unfinished ' if unfinished else ''}task of actor {name}; "
                              "the dispatcher forgets its tasks when it restarts")
    return found[0].id
