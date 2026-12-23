"""tarkan task cancel: stop a task."""

import argparse

from tarkan.commands.task import client


def add_parser(commands) -> None:
    command = commands.add_parser("cancel", help="stop a task and suspend its actor")
    command.add_argument("task", help="actor name (its unfinished task) or task id")
    command.set_defaults(run=run)


def run(args: argparse.Namespace) -> None:
    task = client.cancel_task(args.task)
    print(task.describe())
