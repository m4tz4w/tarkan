"""Kubernetes Secrets: tokens go straight to the cluster, never to a file."""

import base64
import json
import re
from pathlib import Path

from tarkan.config import ConfigError, check_name
from tarkan.constants import secrets_namespace
from tarkan.kubectl import kubectl

KEY = re.compile(r"[A-Za-z0-9._-]+")


def parse_target(target: str) -> tuple[str, str]:
    """'private/claude' -> ('private', 'claude')."""
    space, _, name = target.partition("/")
    if not name:
        raise ConfigError(f"'{target}' must be <space>/<secret>, e.g. private/claude")
    check_name(space, "space")
    check_name(name, "secret name")
    return space, name


def needs_user(name: str, key: str) -> bool:
    """Jira's Basic auth pairs the token with the account's email."""
    return name == "jira" and key == "token"


def secret_data(name: str, key: str, value: str, user: str = "") -> dict[str, str]:
    """The keys to store. GitHub needs the token twice, for the API and for git."""
    if not value.strip():
        raise ConfigError("the value is empty, nothing was saved")
    value = value.strip()
    if name == "github" and key == "token":
        basic = base64.b64encode(f"x-access-token:{value}".encode()).decode()
        return {"token": value, "basic": basic}
    if needs_user(name, key):
        if "@" not in user:
            raise ConfigError("Jira needs the email you log in with, nothing was saved")
        return {"basic": base64.b64encode(f"{user.strip()}:{value}".encode()).decode()}
    if not KEY.fullmatch(key):
        raise ConfigError(f"key '{key}' may use only letters, digits, '.', '_' and '-'")
    return {key: value}


def secret_manifest(space: str, name: str, data: dict[str, str]) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name, "namespace": secrets_namespace(space)},
        "type": "Opaque",
        "data": {k: base64.b64encode(v.encode()).decode() for k, v in data.items()},
    }


def save(home: Path, space: str, name: str, data: dict[str, str]) -> None:
    namespace = secrets_namespace(space)
    found = kubectl(home, "get", "namespace", namespace, capture_output=True)
    if found.returncode != 0:
        raise ConfigError(
            f"namespace {namespace} does not exist: add an agent with space: {space}, "
            f"then run tarkan apply"
        )
    # Through stdin, so the value never shows in ps. Server-side apply does not
    # copy the value into a last-applied annotation, as client-side apply would.
    result = kubectl(
        home, "apply", "--server-side", "--field-manager=tarkan", "--force-conflicts", "-f", "-",
        input=json.dumps(secret_manifest(space, name, data)), capture_output=True,
    )
    if result.returncode != 0:
        raise ConfigError(f"could not save the secret:\n{result.stderr.strip()}")
