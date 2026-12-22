#!/usr/bin/env python3
"""Client of tarkan's dispatcher (A2A over HTTP). Standard library only.

  worker.py check
  worker.py send --actor proj-123 [--agent NAME] [--new] PLAN_FILE
  worker.py list
  worker.py status ACTOR_OR_TASK_ID
  worker.py cancel ACTOR_OR_TASK_ID

The dispatcher's address: $TARKAN_DISPATCHER, or the first line of
~/.config/tarkan/dispatcher, like http://100.x.y.z:8090
The default agent: the first line of ~/.config/tarkan/agent
"""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

CONFIG = Path.home() / ".config/tarkan"
MAX_PROMPT = 128 * 1024 - 1
FINISHED = {"completed", "failed", "canceled", "rejected"}
# The dispatcher is on the tailnet: never go through an HTTP proxy.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def setting(name):
    """The first line of a file in CONFIG, "" if there is none."""
    path = CONFIG / name
    return (path.read_text().splitlines() or [""])[0].strip() if path.is_file() else ""


def address():
    url = os.environ.get("TARKAN_DISPATCHER", "").strip() or setting("dispatcher")
    if not url:
        sys.exit(f"error: no dispatcher address; put http://<tailscale ip>:8090 in {CONFIG}/dispatcher")
    return url.rstrip("/")


def fetch(request, timeout):
    try:
        with OPENER.open(request, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as err:
        sys.exit(f"error: the dispatcher answered HTTP {err.code}: {err.read().decode(errors='replace')[:500]}")
    except (OSError, ValueError) as err:
        sys.exit(f"error: no answer from the dispatcher: {err}")


def call(method, params, timeout=30):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    answer = fetch(urllib.request.Request(
        address() + "/a2a", json.dumps(body).encode(),
        {"Content-Type": "application/json", "A2A-Version": "1.0"}), timeout)
    if "error" in answer:
        sys.exit(f"error: {answer['error'].get('message')}")
    return answer["result"]


def state(task):
    return task["status"]["state"].replace("TASK_STATE_", "").lower()


def text(parts):
    return "\n".join(part.get("text", "") for part in parts or [])


def all_tasks():
    """Newest first."""
    tasks, token = [], ""
    while True:
        params = {"pageSize": 100, "historyLength": 1}
        if token:
            params["pageToken"] = token
        page = call("ListTasks", params)
        tasks += page.get("tasks") or []
        token = page.get("nextPageToken")
        if not token:
            return tasks


def find(name, unfinished=False):
    """The id of a task, given that id or the name of its actor."""
    if re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", name):
        return name
    tasks = [task for task in all_tasks() if (task.get("metadata") or {}).get("actor") == name]
    if unfinished:
        tasks = [task for task in tasks if state(task) not in FINISHED]
        if len(tasks) > 1:
            ids = "\n".join(f"  {task['id']}  {state(task)}" for task in tasks)
            sys.exit(f"error: {name} has more than one unfinished task, give an id:\n{ids}")
    if not tasks:
        sys.exit(f"error: no {'unfinished ' if unfinished else ''}task of actor {name}; "
                 "the dispatcher forgets its tasks when it restarts")
    return tasks[0]["id"]


def show(task):
    data = task.get("metadata") or {}
    print(f"task    {task['id']}\nagent   {data.get('agent')}\nactor   {data.get('actor')}")
    print(f"state   {state(task)}  (since {task['status'].get('timestamp')})")
    steps = [text(m.get("parts")) for m in task.get("history") or [] if m.get("role") == "ROLE_AGENT"]
    if steps:
        print(f"steps   {len(steps)}, the last ones:")
        for step in steps[-8:]:
            print("  - " + " ".join(step.split())[:200])
    if task["status"].get("message"):
        print("message\n" + text(task["status"]["message"].get("parts")))
    for artifact in task.get("artifacts") or []:
        print("result\n" + text(artifact.get("parts")))


def main():
    parser = argparse.ArgumentParser(description="Client of tarkan's dispatcher.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check")
    send = commands.add_parser("send")
    send.add_argument("--agent", default=setting("agent"))
    send.add_argument("--actor", required=True)
    send.add_argument("--new", action="store_true", help="start a new conversation in the actor")
    send.add_argument("plan", type=Path)
    commands.add_parser("list")
    for name in ("status", "cancel"):
        commands.add_parser(name).add_argument("task", help="actor name or task id")
    args = parser.parse_args()

    if args.command == "check":
        card = fetch(address() + "/.well-known/agent-card.json", 10)
        print(f"ok: {card['name']} at {address()}")
    elif args.command == "send":
        if not args.agent:
            sys.exit(f"error: no agent; give --agent NAME or put the name in {CONFIG}/agent")
        plan = args.plan.read_text(encoding="utf-8")
        if len(plan.encode()) > MAX_PROMPT:
            sys.exit(f"error: the plan has {len(plan.encode())} bytes, the limit is {MAX_PROMPT}")
        result = call("SendMessage", {
            "message": {"messageId": str(uuid.uuid4()), "role": "ROLE_USER", "parts": [{"text": plan}]},
            "metadata": {"agent": args.agent, "actor": args.actor, "new": args.new},
            "configuration": {"returnImmediately": True},
        })
        show(result["task"])
    elif args.command == "list":
        for task in all_tasks():
            data = task.get("metadata") or {}
            print(f"{task['id']}  {state(task):<10} {data.get('actor')}  {task['status'].get('timestamp')}")
    elif args.command == "status":
        show(call("GetTask", {"id": find(args.task)}))
    elif args.command == "cancel":
        # The answer comes after the agent stopped and the actor is suspended.
        show(call("CancelTask", {"id": find(args.task, unfinished=True)}, timeout=360))


if __name__ == "__main__":
    main()
