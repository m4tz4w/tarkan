"""What tarkan apply reads: worker settings, the spaces of all agents, the worker image."""

import re
from pathlib import Path

from tarkan.config import ConfigError, allow_keys, load_agent, read_yaml, typed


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
