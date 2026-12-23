"""tarkan init: create the user's directory with a starter config."""

import argparse
from pathlib import Path

from tarkan import constants

DIRECTORIES = (
    "agents",           # one directory per agent
    "blocks/access",    # own access blocks, e.g. jira.yaml
    "blocks/services",  # own service blocks, e.g. mysql.yaml
    "var",              # generated: substrate, kubeconfig, state, logs
)


def add_parser(commands) -> None:
    command = commands.add_parser("init", help="create the tarkan home directory (~/.tarkan)")
    command.set_defaults(run=run)


def run(args: argparse.Namespace) -> None:
    home = constants.HOME
    created = init(home)
    for path in created:
        print(f"  created  {path}")
    print(f"{home} is ready" if created else f"{home} was already set up, nothing changed")


def init(home: Path) -> list[Path]:
    """Create what is missing in home and return it. Never changes existing files."""
    created = []
    for name in DIRECTORIES:
        directory = home / name
        if not directory.is_dir():
            directory.mkdir(parents=True)
            created.append(directory)

    starter_files = {
        "config.yaml": Path(__file__).with_name("config.yaml").read_text(),
        # The home can be a private git repo; var/ holds the kubeconfig.
        ".gitignore": "var/\n",
    }
    for name, content in starter_files.items():
        path = home / name
        if not path.exists():
            path.write_text(content)
            created.append(path)
    return created
