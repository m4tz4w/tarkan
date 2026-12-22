"""Command line entry point: one subparser per command."""

import argparse
import getpass
import json
import subprocess
import sys
from pathlib import Path

import yaml

from tarkan import client, paths
from tarkan.build import build
from tarkan.config import ConfigError, load_agent
from tarkan.init import init
from tarkan.platform import apply, load_spaces, load_workers, render_platform, worker_image
from tarkan.secrets import needs_user, parse_target, save, secret_data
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
    command.add_argument("--json", action="store_true",
                         help="only what the dispatcher needs to start an actor: space and egress")
    command.set_defaults(run=run_render)

    command = commands.add_parser("apply", help="make the cluster match ~/.tarkan: worker pool and spaces")
    command.add_argument("--dry-run", action="store_true", help="only print what would be applied")
    command.set_defaults(run=run_apply)

    command = commands.add_parser("build", help="build the image, a new template and its golden")
    command.add_argument("agent", help="directory name in ~/.tarkan/agents")
    command.set_defaults(run=run_build)

    command = commands.add_parser("secret", help="manage the secrets agents use")
    secret_commands = command.add_subparsers(required=True, metavar="SUBCOMMAND")
    command = secret_commands.add_parser("set", help="save a token; you are asked for it")
    command.add_argument("target", help="<space>/<secret>, e.g. private/claude")
    command.add_argument("--key", default="token", help="key in the secret (default: token)")
    command.set_defaults(run=run_secret_set)

    # The commands below only talk to the dispatcher, so they work on any machine.
    command = commands.add_parser("send", help="hand a task to the dispatcher; it goes on without you")
    command.add_argument("actor", help="who does it, e.g. proj-123; created if needed")
    source = command.add_mutually_exclusive_group(required=True)
    source.add_argument("prompt", nargs="?", help="the task")
    source.add_argument("-f", "--file", help="read the task from a file, - for stdin")
    command.add_argument("--agent", default="", help="default: the name in ~/.config/tarkan/agent")
    command.add_argument("--new", action="store_true", help="start a new conversation in the actor")
    command.set_defaults(run=run_send)

    command = commands.add_parser("tasks", help="list the dispatcher's tasks, newest first")
    command.set_defaults(run=run_tasks)

    command = commands.add_parser("status", help="show a task: its state, last steps and result")
    command.add_argument("task", help="actor name (its latest task) or task id")
    command.set_defaults(run=run_status)

    command = commands.add_parser("cancel", help="stop a task and suspend its actor")
    command.add_argument("task", help="actor name (its unfinished task) or task id")
    command.set_defaults(run=run_cancel)

    command = commands.add_parser("check", help="check the connection to the dispatcher")
    command.set_defaults(run=run_check)

    args = parser.parse_args(argv)
    try:
        args.run(args)
    except (ConfigError, client.DispatcherError, OSError) as err:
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
    print("---\n# egress.yaml: attached to every actor by the dispatcher")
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
    print(f"Built {template}. To give a new actor its first task:")
    print(f"  dispatcher run {args.agent} <actor-name> <prompt>")


def run_secret_set(args: argparse.Namespace) -> None:
    space, name = parse_target(args.target)
    user = input(f"{name} account email: ") if needs_user(name, args.key) else ""
    # Not echoed, and never passed on a command line or written to a file.
    token = getpass.getpass(f"{name} {args.key} (hidden): ")
    data = secret_data(name, args.key, token, user)
    save(paths.home(), space, name, data)
    print(f"saved {', '.join(data)} in {name}, space {space}")


def run_send(args: argparse.Namespace) -> None:
    if args.file == "-":
        prompt = sys.stdin.read()
    elif args.file:
        prompt = Path(args.file).read_text(encoding="utf-8")
    else:
        prompt = args.prompt
    print(client.describe(client.send(args.actor, prompt, args.agent, args.new)))


def run_tasks(args: argparse.Namespace) -> None:
    for task in client.tasks():
        print(client.summary(task))


def run_status(args: argparse.Namespace) -> None:
    print(client.describe(client.status(args.task)))


def run_cancel(args: argparse.Namespace) -> None:
    print(client.describe(client.cancel(args.task)))


def run_check(args: argparse.Namespace) -> None:
    print(f"ok: {client.check()} at {client.address()}")


def to_yaml(data: dict) -> str:
    return yaml.safe_dump(data, sort_keys=False, width=120)
