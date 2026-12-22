"""Command line entry point: one subparser per command."""

import argparse
import getpass
import json
import subprocess
import sys

import yaml

from tarkan import paths
from tarkan.build import build, run_actor
from tarkan.config import ConfigError, load_agent
from tarkan.init import init
from tarkan.platform import apply, load_spaces, load_workers, render_platform, worker_image
from tarkan.secrets import needs_user, parse_target, save, secret_data
from tarkan.render import render_egress, render_template

# The A2A request that tarkan run shows as an example.
HELLO = {
    "jsonrpc": "2.0", "id": 1, "method": "SendMessage",
    "params": {"message": {"messageId": "m1", "role": "ROLE_USER", "parts": [{"text": "Hello"}]}},
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tarkan", description="Build and run sandboxed AI agents from config blocks."
    )
    commands = parser.add_subparsers(required=True, metavar="COMMAND")

    command = commands.add_parser("init", help="create the tarkan home directory (~/.tarkan)")
    command.set_defaults(run=run_init)

    command = commands.add_parser("render", help="show the Substrate manifests of an agent")
    command.add_argument("agent", help="directory name in ~/.tarkan/agents")
    command.add_argument("--json", action="store_true",
                         help="only what the dispatcher needs to start an actor: space and egress")
    command.set_defaults(run=run_render)

    command = commands.add_parser("apply", help="make the cluster match ~/.tarkan: worker pool and spaces")
    command.add_argument("--dry-run", action="store_true", help="only print what would be applied")
    command.set_defaults(run=run_apply)

    command = commands.add_parser("build", help="build the image, a new template and its golden")
    command.add_argument("agent", help="directory name in ~/.tarkan/agents")
    command.set_defaults(run=run_build)

    command = commands.add_parser("run", help="start an actor from the agent's latest build")
    command.add_argument("agent", help="directory name in ~/.tarkan/agents")
    command.add_argument("actor", help="name of the new actor, e.g. coder-1")
    command.add_argument("--template", default="", help="use this template instead of the newest")
    command.set_defaults(run=run_run)

    command = commands.add_parser("secret", help="manage the secrets agents use")
    secret_commands = command.add_subparsers(required=True, metavar="SUBCOMMAND")
    command = secret_commands.add_parser("set", help="save a token; you are asked for it")
    command.add_argument("target", help="<space>/<secret>, e.g. private/claude")
    command.add_argument("--key", default="token", help="key in the secret (default: token)")
    command.set_defaults(run=run_secret_set)

    args = parser.parse_args(argv)
    try:
        args.run(args)
    except (ConfigError, OSError) as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as err:
        print(f"error: {err.cmd[0]} failed, see above", file=sys.stderr)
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
    if args.json:
        print(json.dumps({"space": agent.space, "egress": render_egress(agent)}))
        return
    # The real name and digest exist only after a build.
    template = render_template(agent, f"{agent.name}-STAMP", f"{agent.name}@sha256:DIGEST")
    egress = render_egress(agent)
    print("# template.yaml: the name and app image are filled in by tarkan build")
    print(to_yaml(template), end="")
    print("---\n# egress.yaml: attached to every actor by tarkan run")
    print(to_yaml(egress), end="")


def run_apply(args: argparse.Namespace) -> None:
    home = paths.home()
    spaces = load_spaces(home)
    manifests = render_platform(load_workers(home), worker_image(home), spaces)
    if args.dry_run:
        print(yaml.safe_dump_all(manifests, sort_keys=False), end="")
        print(f"# atespaces: {', '.join(spaces) or 'none, there are no agents yet'}")
        return
    apply(home, manifests, spaces)
    print("Applied. To check the workers:")
    print(f"  KUBECONFIG={home}/var/kubeconfig kubectl get pods -n tarkan")


def run_build(args: argparse.Namespace) -> None:
    print(f"tarkan home: {paths.home()}")
    template = build(paths.home(), args.agent)
    print(f"Built {template}. To start an actor from it:")
    print(f"  tarkan run {args.agent} <actor-name>")


def run_run(args: argparse.Namespace) -> None:
    space, template = run_actor(paths.home(), args.agent, args.actor, args.template)
    print(f"Created {args.actor} from {template}, suspended until its first request. To talk to it:")
    print(f"  KUBECONFIG={paths.home()}/var/kubeconfig kubectl ate proxy actor {args.actor} 8000:8080 -a {space}")
    print("  curl -s localhost:8000/a2a -H 'A2A-Version: 1.0' --data '" + json.dumps(HELLO) + "'")


def run_secret_set(args: argparse.Namespace) -> None:
    space, name = parse_target(args.target)
    user = input(f"{name} account email: ") if needs_user(name, args.key) else ""
    # Not echoed, and never passed on a command line or written to a file.
    token = getpass.getpass(f"{name} {args.key} (hidden): ")
    data = secret_data(name, args.key, token, user)
    save(paths.home(), space, name, data)
    print(f"saved {', '.join(data)} in {name}, space {space}")


def to_yaml(data: dict) -> str:
    return yaml.safe_dump(data, sort_keys=False, width=120)
