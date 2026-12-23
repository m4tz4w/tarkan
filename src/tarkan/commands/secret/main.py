"""tarkan secret set: save a token that the gateway puts into an agent's requests."""

import argparse
import getpass

from tarkan import constants
from tarkan.commands.secret.secrets import needs_user, parse_target, save, secret_data


def add_parser(commands) -> None:
    command = commands.add_parser("secret", help="manage the secrets agents use")
    secret_commands = command.add_subparsers(required=True, metavar="SUBCOMMAND")
    command = secret_commands.add_parser("set", help="save a token; you are asked for it")
    command.add_argument("target", help="<space>/<secret>, e.g. private/claude")
    command.add_argument("--key", default="token", help="key in the secret (default: token)")
    command.set_defaults(run=run_set)


def run_set(args: argparse.Namespace) -> None:
    space, name = parse_target(args.target)
    user = input(f"{name} account email: ") if needs_user(name, args.key) else ""
    # Not echoed, and never passed on a command line or written to a file.
    token = getpass.getpass(f"{name} {args.key} (hidden): ")
    data = secret_data(name, args.key, token, user)
    save(constants.HOME, space, name, data)
    print(f"saved {', '.join(data)} in {name}, space {space}")
