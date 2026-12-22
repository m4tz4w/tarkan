"""tarkan build and tarkan run: from an agent's files to a running actor."""

import json
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime
from importlib.resources import as_file, files
from pathlib import Path

import yaml

from tarkan.config import Agent, ConfigError, load_agent, read_yaml
from tarkan.platform import kubectl_ate, without_warnings
from tarkan.render import render_egress, render_template

GOLDEN_POLL_SECONDS = 5
# On top of the warmup timeout: booting and snapshotting the golden actor.
GOLDEN_EXTRA_SECONDS = 600


def registry(home: Path) -> str:
    config = read_yaml(home / "config.yaml") if (home / "config.yaml").is_file() else {}
    return str(config.get("registry", "localhost:5001"))


def build_dir(home: Path, agent: str) -> Path:
    return home / "var" / "builds" / agent


def build(home: Path, name: str) -> str:
    """Build the image, create a new template and wait for its golden snapshot."""
    agent = load_agent(home, name)
    agent_dir = home / "agents" / name
    if not (agent_dir / "Dockerfile").is_file():
        raise ConfigError(f"{name}: {agent_dir / 'Dockerfile'} is missing; every agent needs one")
    # Templates are immutable, so every build gets a new name.
    template_name = f"{name}-{datetime.now():%Y%m%d-%H%M%S}"
    repository = f"{registry(home)}/{name}"
    runtime_image = f"{registry(home)}/tarkan-runtime:latest"
    project_image = f"{repository}-project:latest"

    step("runtime layer")
    with as_file(files("tarkan").joinpath("runtime")) as context:
        run(["docker", "build", "-t", runtime_image, str(context)])

    step(f"project image from {agent_dir / 'Dockerfile'}")
    extra = [f"--build-context={n}={d}" for n, d in agent.contexts.items()]
    run(["docker", "build", *extra, "-t", project_image, str(agent_dir)])
    user = run(["docker", "image", "inspect", "-f", "{{.Config.User}}", project_image],
               capture=True).strip()
    if user in ("", "root", "0") or user.startswith(("root:", "0:")):
        # Claude Code refuses --permission-mode bypassPermissions as root.
        print(f"  warning: {agent_dir / 'Dockerfile'} sets no non-root USER; "
              f"the agent will likely fail to run claude")

    step(f"agent image {repository}")
    needs_git = any(block["name"] == "github" for block in agent.access)
    extras = [f for f in AGENT_FILES if (agent_dir / f).is_file()]
    with tempfile.TemporaryDirectory() as context:
        for name in extras:
            shutil.copy(agent_dir / name, Path(context, name))
        Path(context, "Dockerfile").write_text(
            agent_dockerfile(name, project_image, runtime_image, user, needs_git, extras))
        run(["docker", "build", "-t", f"{repository}:latest", context])
    check_image(f"{repository}:latest", needs_git)
    pushed = run(["docker", "push", f"{repository}:latest"], capture=True)
    image = f"{repository}@{pushed_digest(pushed)}"
    print(f"  {image}")

    step(f"template {template_name}")
    out = build_dir(home, name) / template_name
    out.mkdir(parents=True)
    (out / "template.yaml").write_text(to_yaml(render_template(agent, template_name, image)))
    (out / "egress.yaml").write_text(to_yaml(render_egress(agent)))
    ate(home, "create", "actor-template", "-f", str(out / "template.yaml"))

    step("golden snapshot")
    wait_for_golden(home, agent, template_name)
    (build_dir(home, name) / "current").write_text(template_name + "\n")
    return template_name


# Files of the agent's directory that go next to the runtime in /opt/tarkan.
AGENT_FILES = ("PROMPT.md", "setup.sh")


def agent_dockerfile(agent: str, project_image: str, runtime_image: str, user: str,
                     needs_git: bool, extras: tuple | list = ()) -> str:
    """The runtime layered over the user's image, which keeps its user and workdir."""
    lines = [f"FROM {project_image}", "USER root"]
    if needs_git:
        # The github block needs git; install it only if the project image lacks it.
        lines.append(
            "RUN command -v git >/dev/null || (apt-get update"
            " && apt-get install -y --no-install-recommends git ca-certificates"
            " && rm -rf /var/lib/apt/lists/*)"
        )
    lines += [
        f"COPY --from={runtime_image} /opt/tarkan /opt/tarkan",
        *(f"COPY --chmod=0755 {name} /opt/tarkan/{name}" for name in extras),
        "ENV PATH=/opt/tarkan/bin:$PATH",
        # The name on the Agent Card.
        f"ENV TARKAN_AGENT={agent}",
        f"USER {user or 'root'}",
        # Replaces the project's own ENTRYPOINT and CMD.
        'ENTRYPOINT ["python3", "-u", "/opt/tarkan/server.py"]',
        "",
    ]
    return "\n".join(lines)


def check_image(image: str, needs_git: bool) -> None:
    """Fail now, not after a 15 minute golden boot, if the image cannot run the agent."""
    needed = ["python3", "claude"] + (["git"] if needs_git else [])
    script = "; ".join(f"command -v {cmd} >/dev/null || echo {cmd}" for cmd in needed)
    missing = run(["docker", "run", "--rm", "--entrypoint", "sh", image, "-c", script],
                  capture=True).split()
    if missing:
        raise ConfigError(
            f"{image} has no {', '.join(missing)}; install it in the agent's Dockerfile"
        )


def run_actor(home: Path, name: str, actor: str, template: str = "") -> tuple[str, str]:
    """Create an actor with its egress policy; returns (space, template).

    The template is the newest one of this agent whose golden snapshot is ready,
    as Substrate lists them, so it does not depend on local build files.
    """
    agent = load_agent(home, name)
    listed = ate(home, "get", "actor-templates", "-a", agent.space, "-o", "json")
    template = template or newest_ready(listed, name)
    print(f"  template {template}")

    ate(home, "create", "actor", actor, "--template", template, "-a", agent.space)
    # A new actor starts suspended, so the policy is in place before its first
    # wakeup. Without any policy the gateway denies everything anyway.
    egress = render_egress(agent)
    if egress["rules"]:
        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as policy:
            policy.write(to_yaml(egress))
            policy.flush()
            ate(home, "create", "egress-policy", actor, "-a", agent.space, "-f", policy.name)
    return agent.space, template


def newest_ready(listed: str, name: str) -> str:
    """The newest template of an agent with a ready golden snapshot."""
    # Build names end in a timestamp, so they sort by time.
    pattern = re.compile(rf"{re.escape(name)}-\d{{8}}-\d{{4,6}}")
    ready = sorted(
        t["metadata"]["name"] for t in json.loads(listed).get("actorTemplates") or []
        if pattern.fullmatch(t.get("metadata", {}).get("name", ""))
        and t.get("status", {}).get("goldenSnapshotStatus", {}).get("goldenTag", {}).get("name")
    )
    if not ready:
        raise ConfigError(f"{name} has no template with a ready golden snapshot; run tarkan build {name}")
    return ready[-1]


def wait_for_golden(home: Path, agent: Agent, template_name: str) -> None:
    deadline = time.monotonic() + agent.warmup_timeout + GOLDEN_EXTRA_SECONDS
    started = time.monotonic()
    while time.monotonic() < deadline:
        listed = ate(home, "get", "actor-templates", "-a", agent.space, "-o", "json")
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


def pushed_digest(output: str) -> str:
    # The registry's own digest, from the push. RepoDigests can be wrong.
    match = re.search(r"digest: (sha256:[0-9a-f]{64})", output)
    if not match:
        raise ConfigError(f"docker push printed no digest:\n{output}")
    return match[1]


def ate(home: Path, *args: str) -> str:
    result = kubectl_ate(home, *args, capture_output=True)
    if result.returncode != 0:
        raise ConfigError(f"kubectl ate {args[0]} {args[1]} failed:\n{without_warnings(result.stderr)}")
    return result.stdout


def run(argv: list[str], capture: bool = False) -> str:
    result = subprocess.run(argv, text=True, capture_output=capture)
    if result.returncode != 0:
        raise ConfigError(f"{' '.join(argv[:2])} failed" + (f":\n{result.stderr}" if capture else ""))
    return result.stdout if capture else ""


def step(text: str) -> None:
    print(f"==> {text}", flush=True)


def to_yaml(data: dict) -> str:
    return yaml.safe_dump(data, sort_keys=False, width=120)
