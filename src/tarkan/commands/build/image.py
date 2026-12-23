"""The docker images of an agent: the project's own, and tarkan's server on top of it."""

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from tarkan.config import Agent, ConfigError

# Files of the agent's directory that go next to server.py in /opt/tarkan.
# PROMPT.md and setup.sh are described in server.py. warmup.sh runs in the
# golden boot, before the server starts, so what it leaves behind (a filled
# database, caches) is in the golden snapshot and every new actor has it. It has
# no network but the agent's own services, and warmup_timeout seconds.
AGENT_FILES = ("PROMPT.md", "setup.sh", "warmup.sh")


def build_project(agent: Agent, agent_dir: Path, image: str) -> None:
    contexts = [f"--build-context={name}={path}" for name, path in agent.contexts.items()]
    run(["docker", "build", *contexts, "-t", image, str(agent_dir)])


def build_agent(name: str, agent_dir: Path, project_image: str, image: str) -> None:
    here = Path(__file__).parent
    with tempfile.TemporaryDirectory() as context:
        copied = Path(context, "files")
        copied.mkdir()
        shutil.copy(here / "server.py", copied)
        for file in AGENT_FILES:
            if (agent_dir / file).is_file():
                shutil.copy(agent_dir / file, copied)

        dockerfile = (here / "agent.Dockerfile").read_text()
        Path(context, "Dockerfile").write_text(
            dockerfile.format(agent=name, project_image=project_image))
        run(["docker", "build", "-t", image, context])


def push(image: str) -> str:
    """Push the image and return its digest."""
    output = run(["docker", "push", image], capture=True)
    # The registry's own digest, from the push. RepoDigests can be wrong.
    match = re.search(r"digest: (sha256:[0-9a-f]{64})", output)
    if not match:
        raise ConfigError(f"docker push printed no digest:\n{output}")
    return match[1]


def run(argv: list[str], capture: bool = False) -> str:
    result = subprocess.run(argv, text=True, capture_output=capture)
    if result.returncode != 0:
        raise ConfigError(f"{' '.join(argv[:2])} failed" + (f":\n{result.stderr}" if capture else ""))
    return result.stdout if capture else ""
