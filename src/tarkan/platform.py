"""tarkan apply: the cluster-wide pieces that every agent needs."""

import re
import subprocess
from pathlib import Path

import yaml

from tarkan.config import ConfigError, allow_keys, read_yaml, typed

NAMESPACE = "tarkan"
CONTEXT = "kind-tarkan"
# Agent templates select the pool by this label (see render.py).
POOL_LABELS = {"workload": "tarkan"}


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


def worker_image(home: Path) -> str:
    """The microVM worker image install.sh built from the installed substrate."""
    path = home / "var" / "worker-images.txt"
    if path.is_file():
        for line in path.read_text().splitlines():
            if line.startswith("ateworker-microvm: "):
                return line.split(": ", 1)[1].strip()
    raise ConfigError(f"no ateworker-microvm image in {path}; run install.sh")


def render_platform(workers: dict, image: str) -> list[dict]:
    return [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NAMESPACE}},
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


def to_yaml(manifests: list[dict]) -> str:
    return yaml.safe_dump_all(manifests, sort_keys=False)


def apply(home: Path, manifests: list[dict]) -> None:
    subprocess.run(
        ["kubectl", "--kubeconfig", str(home / "var" / "kubeconfig"), "--context", CONTEXT,
         "apply", "-f", "-"],
        input=to_yaml(manifests), text=True, check=True,
    )
