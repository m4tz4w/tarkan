"""tarkan apply: make the cluster match ~/.tarkan, so that agents have where to run."""

import argparse
from pathlib import Path

from tarkan import constants
from tarkan.commands.apply.cluster import render_cluster, to_yaml
from tarkan.commands.apply.config import load_spaces, load_workers, worker_image
from tarkan.config import ConfigError
from tarkan.kubectl import kubectl, kubectl_ate, without_warnings


def add_parser(commands) -> None:
    command = commands.add_parser("apply", help="make the cluster match ~/.tarkan: worker pool and spaces")
    command.add_argument("--dry-run", action="store_true", help="only print what would be applied")
    command.set_defaults(run=run)


def run(args: argparse.Namespace) -> None:
    home = constants.HOME
    spaces = load_spaces(home)
    manifests = render_cluster(load_workers(home), worker_image(home), spaces)
    if args.dry_run:
        print(to_yaml(manifests), end="")
        print(f"# atespaces: {', '.join(spaces) or 'none, there are no agents yet'}")
        return
    apply(home, manifests, spaces)
    print("Applied. To check the workers:")
    print(f"  KUBECONFIG={home}/var/kubeconfig kubectl get pods -n tarkan")


def apply(home: Path, manifests: list[dict], spaces: list[str]) -> None:
    kubectl(home, "apply", "--server-side", "--field-manager=tarkan", "--force-conflicts",
            "-f", "-", input=to_yaml(manifests), check=True)
    for space in spaces:
        create_atespace(home, space)


def create_atespace(home: Path, name: str) -> None:
    result = kubectl_ate(home, "create", "atespace", name, capture_output=True)
    if result.returncode == 0:
        print(f"atespace/{name} created")
    elif "already exists" in result.stderr:
        print(f"atespace/{name} unchanged")
    else:
        raise ConfigError(f"could not create atespace {name}:\n{without_warnings(result.stderr)}")
