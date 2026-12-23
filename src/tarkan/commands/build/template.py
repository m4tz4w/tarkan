"""The ActorTemplate in the cluster, and the golden snapshot that Substrate makes of it."""

import json
import tempfile
import time
from pathlib import Path

import yaml

from tarkan import constants
from tarkan.commands.render.actor_template import render_template
from tarkan.config import Agent, ConfigError
from tarkan.kubectl import kubectl_ate

GOLDEN_POLL_SECONDS = 5
# On top of the warmup timeout: booting and snapshotting the golden actor.
GOLDEN_EXTRA_SECONDS = 600


def create_template(agent: Agent, name: str, image: str) -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory, "template.yaml")
        path.write_text(yaml.safe_dump(render_template(agent, name, image), sort_keys=False))
        kubectl_ate(constants.HOME, "create", "actor-template", "-f", str(path))


def wait_for_golden(agent: Agent, template_name: str) -> None:
    deadline = time.monotonic() + agent.warmup_timeout + GOLDEN_EXTRA_SECONDS
    started = time.monotonic()
    while time.monotonic() < deadline:
        listed = kubectl_ate(constants.HOME, "get", "actor-templates", "-a", agent.space, "-o", "json")
        tag, error = golden_status(listed, template_name)
        if error:
            raise ConfigError(f"golden snapshot of {template_name} failed: {error}")
        if tag:
            print(f"  ready after {time.monotonic() - started:.0f}s")
            return
        time.sleep(GOLDEN_POLL_SECONDS)
    raise ConfigError(
        f"no golden snapshot of {template_name} after {agent.warmup_timeout + GOLDEN_EXTRA_SECONDS}s"
    )


def golden_status(listed: str, template_name: str) -> tuple[str, str]:
    """(golden tag, error) of one template in `get actor-templates -o json`."""
    for template in json.loads(listed).get("actorTemplates") or []:
        if template.get("metadata", {}).get("name") == template_name:
            golden = template.get("status", {}).get("goldenSnapshotStatus", {})
            return golden.get("goldenTag", {}).get("name", ""), golden.get("errorMessage", "")
    raise ConfigError(f"template {template_name} is not listed by Substrate")
