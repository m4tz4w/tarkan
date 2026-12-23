"""Running kubectl on the tarkan cluster."""

import os
import subprocess
from pathlib import Path

from tarkan.config import ConfigError

CONTEXT = "kind-tarkan"


def kubectl(home: Path, *args: str, **kwargs) -> subprocess.CompletedProcess:
    """kubectl on the tarkan cluster, whatever the user's own kubeconfig says."""
    return subprocess.run(["kubectl", "--context", CONTEXT, *args],
                          env=tarkan_env(home), text=True, **kwargs)


def kubectl_ate(home: Path, *args: str) -> str:
    """The output of the kubectl-ate plugin. kubectl refuses flags before a plugin name, so
    the cluster comes from tarkan's kubeconfig alone, whose only context is tarkan's."""
    result = subprocess.run(["kubectl", "ate", *args], env=tarkan_env(home), text=True,
                            capture_output=True)
    if result.returncode != 0:
        raise ConfigError(f"kubectl ate {args[0]} {args[1]} failed:\n{without_warnings(result.stderr)}")
    return result.stdout


def tarkan_env(home: Path) -> dict[str, str]:
    return {**os.environ, "KUBECONFIG": str(home / "var" / "kubeconfig")}


def without_warnings(text: str) -> str:
    # kubectl ate warns on every call that it acts as the shared ate-client.
    return "\n".join(line for line in text.splitlines() if "no --token-file" not in line)
