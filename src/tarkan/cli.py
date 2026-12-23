"""Command line entry point: one subparser per command."""

import argparse
import subprocess
import sys

from tarkan.commands.apply import main as apply
from tarkan.commands.build import main as build
from tarkan.commands.init import main as init
from tarkan.commands.render import main as render
from tarkan.commands.secret import main as secret
from tarkan.commands.task import main as task
from tarkan.commands.task.client import DispatcherError
from tarkan.config import ConfigError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tarkan", description="Build and run sandboxed AI agents from config blocks."
    )
    commands = parser.add_subparsers(required=True, metavar="COMMAND")

    init.add_parser(commands)
    render.add_parser(commands)
    apply.add_parser(commands)
    build.add_parser(commands)
    secret.add_parser(commands)
    task.add_parser(commands)

    args = parser.parse_args(argv)
    try:
        args.run(args)
    except (ConfigError, DispatcherError, OSError) as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as err:
        print(f"error: {err.cmd[0]} failed, see above", file=sys.stderr)
        return 1
    return 0
