"""Command line entry point: one subparser per command."""

import argparse
import sys

import yaml

from tarkan import paths
from tarkan.config import ConfigError, load_agent
from tarkan.init import init
from tarkan.render import render_egress, render_template


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tarkan", description="Build and run sandboxed AI agents from config blocks."
    )
    commands = parser.add_subparsers(required=True, metavar="COMMAND")

    command = commands.add_parser("init", help="create the tarkan home directory (~/.tarkan)")
    command.set_defaults(run=run_init)

    command = commands.add_parser("render", help="show the Substrate manifests of an agent")
    command.add_argument("agent", help="directory name in ~/.tarkan/agents")
    command.set_defaults(run=run_render)

    args = parser.parse_args(argv)
    try:
        args.run(args)
    except (ConfigError, OSError) as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    return 0


def run_init(args: argparse.Namespace) -> None:
    home = paths.home()
    created = init(home)
    for path in created:
        print(f"  created  {path}")
    print(f"{home} is ready" if created else f"{home} was already set up, nothing changed")


def run_render(args: argparse.Namespace) -> None:
    agent = load_agent(paths.home(), args.agent)
    # The real name and digest exist only after a build.
    template = render_template(agent, f"{agent.name}-STAMP", f"{agent.name}@sha256:DIGEST")
    egress = render_egress(agent)
    print("# template.yaml: the name and app image are filled in by tarkan build")
    print(to_yaml(template), end="")
    print("---\n# egress.yaml: attached to every actor by tarkan run")
    print(to_yaml(egress), end="")


def to_yaml(data: dict) -> str:
    return yaml.safe_dump(data, sort_keys=False, width=120)
