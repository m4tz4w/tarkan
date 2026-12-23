"""tarkan task status: how one task is going."""

import argparse

from tarkan.commands.task import client


def add_parser(commands) -> None:
    command = commands.add_parser("status", help="show a task: its state, last steps and result")
    command.add_argument("task", help="actor name (its latest task) or task id")
    command.set_defaults(run=run)


def run(args: argparse.Namespace) -> None:
    task = client.get_task(args.task)
    print(task.describe())
