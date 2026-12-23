"""tarkan apply: the cluster-wide pieces that every agent needs."""

import os
import re
import subprocess
from pathlib import Path

import yaml

from tarkan.config import ConfigError, allow_keys, load_agent, read_yaml, typed

NAMESPACE = "tarkan"
CONTEXT = "kind-tarkan"
# Agent templates select the pool by this label (see commands/render/actor_template.py).
POOL_LABELS = {"workload": "tarkan"}
POLICY_CONFIGMAP = "k8s-credential-provider-namespace-policy"


def secrets_namespace(space: str) -> str:
    """Where the gateway reads the secrets of a space's agents from."""
    return f"{space}-secrets"


def load_workers(home: Path) -> dict:
    path = home / "config.yaml"
    if not path.is_file():
        raise ConfigError(f"{path} does not exist; run tarkan init")
    config = read_yaml(path)
    allow_keys(config, {"registry", "workers"}, path)
    workers = typed(config, "workers", dict, path)
    allow_keys(workers, {"replicas", "cpu", "memory"}, f"{path}: workers")
    replicas = workers.get("replicas", 3)
    cpu = str(workers.get("cpu", "3"))
    memory = str(workers.get("memory", "6656Mi"))
    if type(replicas) is not int or replicas < 1:
        raise ConfigError(f"{path}: workers.replicas must be a whole number, 1 or more")
    if not re.fullmatch(r"[1-9]\d*(m)?|\d+\.\d+", cpu):
        raise ConfigError(f"{path}: workers.cpu must look like 3 or 3000m, not '{cpu}'")
    if not re.fullmatch(r"[1-9]\d*(Mi|Gi)", memory):
        raise ConfigError(f"{path}: workers.memory must look like 6656Mi or 6Gi, not '{memory}'")
    return {"replicas": replicas, "cpu": cpu, "memory": memory}


def load_spaces(home: Path) -> list[str]:
    """Every space an agent uses. Loading each agent also checks its files."""
    agents = home / "agents"
    names = sorted(p.name for p in agents.iterdir() if (p / "agent.yaml").is_file()) if agents.is_dir() else []
    return sorted({load_agent(home, name).space for name in names})


def worker_image(home: Path) -> str:
    """The microVM worker image install.sh built from the installed substrate."""
    path = home / "var" / "worker-images.txt"
    if path.is_file():
        for line in path.read_text().splitlines():
            if line.startswith("ateworker-microvm: "):
                return line.split(": ", 1)[1].strip()
    raise ConfigError(f"no ateworker-microvm image in {path}; run install.sh")


def render_platform(workers: dict, image: str, spaces: list[str]) -> list[dict]:
    """Kubernetes objects of the platform; atespaces are made through Substrate instead."""
    manifests = [
        namespace(NAMESPACE),
        {
            "apiVersion": "ate.dev/v1",
            "kind": "WorkerPool",
            "metadata": {"name": "agents", "namespace": NAMESPACE, "labels": POOL_LABELS},
            "spec": {
                "replicas": workers["replicas"],
                "sandboxClasses": [{"name": "microvm", "configRef": {"name": "microvm"}}],
                "workerImage": image,
                "template": {"resources": {
                    # Substrate sizes a worker by its limits. The low cpu request
                    # only lets all workers fit on one node; memory cannot be
                    # shared, so its request is the full limit.
                    "limits": {"cpu": workers["cpu"], "memory": workers["memory"]},
                    "requests": {"cpu": "250m", "memory": workers["memory"]},
                }},
            },
        },
    ]
    manifests += [namespace(secrets_namespace(space)) for space in spaces]
    # Each space may read only its own secrets. tarkan owns this ConfigMap:
    # an apply replaces any other entry in it.
    policy = {"policies": [
        {"atespace": space, "allowedNamespaces": [secrets_namespace(space)]} for space in spaces
    ]}
    manifests.append({
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": POLICY_CONFIGMAP, "namespace": "ate-system"},
        "data": {"namespace-policy.yaml": yaml.safe_dump(policy, sort_keys=False)},
    })
    return manifests


def namespace(name: str) -> dict:
    return {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": name}}


def to_yaml(manifests: list[dict]) -> str:
    return yaml.safe_dump_all(manifests, sort_keys=False)


def kubectl(home: Path, *args: str, **kwargs) -> subprocess.CompletedProcess:
    """kubectl on the tarkan cluster, whatever the user's own kubeconfig says."""
    return subprocess.run(["kubectl", "--context", CONTEXT, *args],
                          env=tarkan_env(home), text=True, **kwargs)


def kubectl_ate(home: Path, *args: str, **kwargs) -> subprocess.CompletedProcess:
    """The kubectl-ate plugin. kubectl refuses flags before a plugin name, so the
    cluster comes from tarkan's kubeconfig alone, whose only context is tarkan's."""
    return subprocess.run(["kubectl", "ate", *args], env=tarkan_env(home), text=True, **kwargs)


def tarkan_env(home: Path) -> dict[str, str]:
    return {**os.environ, "KUBECONFIG": str(home / "var" / "kubeconfig")}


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


def without_warnings(text: str) -> str:
    # kubectl ate warns on every call that it acts as the shared ate-client.
    return "\n".join(line for line in text.splitlines() if "no --token-file" not in line)
