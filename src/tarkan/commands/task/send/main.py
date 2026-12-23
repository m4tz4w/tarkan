"""tarkan task send: hand a task to the dispatcher."""

import argparse
import sys
from pathlib import Path

from tarkan.commands.task import client


def add_parser(commands) -> None:
    command = commands.add_parser("send", help="hand over a task; it goes on without you")
    command.add_argument("actor", help="who does it, e.g. proj-123; created if needed")

    # The task itself: either as text or from a file.
    source = command.add_mutually_exclusive_group(required=True)
    source.add_argument("prompt", nargs="?", help="the task")
    source.add_argument("-f", "--file", help="read the task from a file, - for stdin")

    command.add_argument("--agent", default="", help="default: the name in .tarkan in the repo, then in ~/.config/tarkan/agent")
    command.add_argument("--new", action="store_true", help="start a new conversation in the actor")
    command.set_defaults(run=run)


def run(args: argparse.Namespace) -> None:
    if args.file == "-":
        prompt = sys.stdin.read()
    elif args.file:
        prompt = Path(args.file).read_text(encoding="utf-8")
    else:
        prompt = args.prompt

    task = client.send_message(args.actor, prompt, args.agent, args.new)
    print(task.describe())
