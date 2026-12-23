"""tarkan render: show the Substrate manifests of an agent."""

import argparse
import json

import yaml

from tarkan import constants
from tarkan.commands.render.actor_template import render_template
from tarkan.commands.render.egress import render_egress
from tarkan.config import load_agent


def add_parser(commands) -> None:
    command = commands.add_parser("render", help="show the Substrate manifests of an agent")
    command.add_argument("agent", help="directory name in ~/.tarkan/agents")
    command.add_argument("--json", action="store_true",
                         help="only what the dispatcher needs to start an actor: space and egress")
    command.set_defaults(run=run)


def run(args: argparse.Namespace) -> None:
    agent = load_agent(constants.HOME, args.agent)
    if args.json:
        print(json.dumps({"space": agent.space, "egress": render_egress(agent)}))
        return
    # The real name and digest exist only after a build.
    template = render_template(agent, f"{agent.name}-STAMP", f"{agent.name}@sha256:DIGEST")
    egress = render_egress(agent)
    print("# template.yaml: the name and app image are filled in by tarkan build")
    print(to_yaml(template), end="")
    print("---\n# egress.yaml: attached to every actor by the dispatcher")
    print(to_yaml(egress), end="")


def to_yaml(data: dict) -> str:
    return yaml.safe_dump(data, sort_keys=False, width=120)
