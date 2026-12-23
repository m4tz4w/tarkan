"""tarkan build: from an agent's files to a template with a golden snapshot."""

import argparse
from datetime import datetime
from pathlib import Path

from tarkan import constants
from tarkan.commands.build.image import build_agent, build_project, push
from tarkan.commands.build.template import create_template, wait_for_golden
from tarkan.config import ConfigError, load_agent, read_yaml


def add_parser(commands) -> None:
    command = commands.add_parser("build", help="build the image, a new template and its golden")
    command.add_argument("agent", help="directory name in ~/.tarkan/agents")
    command.set_defaults(run=run)


def run(args: argparse.Namespace) -> None:
    print(f"tarkan home: {constants.HOME}")
    template = build(constants.HOME, args.agent)
    print(f"Built {template}. To give a new actor its first task:")
    print(f"  dispatcher run {args.agent} <actor-name> <prompt>")


def build(home: Path, name: str) -> str:
    """Build the image, create a new template and wait for its golden snapshot."""
    agent = load_agent(home, name)
    agent_dir = home / "agents" / name
    if not (agent_dir / "Dockerfile").is_file():
        raise ConfigError(f"{name}: {agent_dir / 'Dockerfile'} is missing; every agent needs one")

    repository = f"{registry(home)}/{name}"
    project_image = f"{repository}-project:latest"
    # Templates are immutable, so every build gets a new name.
    template_name = f"{name}-{datetime.now():%Y%m%d-%H%M%S}"

    print(f"==> project image from {agent_dir / 'Dockerfile'}", flush=True)
    build_project(agent, agent_dir, project_image)

    print(f"==> agent image {repository}", flush=True)
    build_agent(name, agent_dir, project_image, f"{repository}:latest")
    image = f"{repository}@{push(f'{repository}:latest')}"
    print(f"  {image}")

    print(f"==> template {template_name}", flush=True)
    create_template(home, agent, template_name, image)

    print("==> golden snapshot", flush=True)
    wait_for_golden(home, agent, template_name)

    return template_name


def registry(home: Path) -> str:
    config = read_yaml(home / "config.yaml") if (home / "config.yaml").is_file() else {}
    return str(config.get("registry", "localhost:5001"))
