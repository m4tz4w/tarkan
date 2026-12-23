"""tarkan task: hand work to the dispatcher and follow it, from any machine."""

from tarkan.commands.task.cancel import main as cancel
from tarkan.commands.task.check import main as check
from tarkan.commands.task.list import main as list_tasks
from tarkan.commands.task.send import main as send
from tarkan.commands.task.status import main as status


def add_parser(commands) -> None:
    task = commands.add_parser("task", help="send work to the dispatcher and follow it")
    subcommands = task.add_subparsers(required=True, metavar="SUBCOMMAND")

    send.add_parser(subcommands)
    list_tasks.add_parser(subcommands)
    status.add_parser(subcommands)
    cancel.add_parser(subcommands)
    check.add_parser(subcommands)
