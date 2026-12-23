"""tarkan task check: is the dispatcher reachable?"""

import argparse

from tarkan.commands.task import client


def add_parser(commands) -> None:
    command = commands.add_parser("check", help="check the connection to the dispatcher")
    command.set_defaults(run=run)


def run(args: argparse.Namespace) -> None:
    print(f"ok: {client.check()} at {client.address()}")
