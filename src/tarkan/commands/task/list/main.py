"""tarkan task list: all tasks of the dispatcher."""

import argparse

from tarkan.commands.task import client


def add_parser(commands) -> None:
    command = commands.add_parser("list", help="list all tasks, newest first")
    command.set_defaults(run=run)


def run(args: argparse.Namespace) -> None:
    for task in client.list_tasks():
        print(task.summary())
