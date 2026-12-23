"""Reading the user's YAML files: agents and blocks."""

import re
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path

import yaml

NAME = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?")
PARAM = re.compile(r"\$\{(\w+)\}")
MEMORY_UNITS = {"Mi": 1024**2, "Gi": 1024**3}


class ConfigError(Exception):
    """A mistake in the user's files; the message says where and what."""


@dataclass
class Agent:
    name: str
    space: str
    access: list[dict] = field(default_factory=list)
    services: list[dict] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cpu_millicores: int = 1000
    memory_bytes: int = 2 * 1024**3
    warmup_timeout: int = 300
    template: dict = field(default_factory=dict)
    # Extra docker build contexts: name -> directory, for COPY --from=name.
    contexts: dict[str, Path] = field(default_factory=dict)


def load_agent(home: Path, name: str) -> Agent:
    check_name(name, "agent name")
    path = home / "agents" / name / "agent.yaml"
    if not path.is_file():
        raise ConfigError(f"no agent '{name}': {path} does not exist")
    data = read_yaml(path)
    allow_keys(
        data,
        {"space", "access", "services", "resources", "env", "warmup_timeout", "template", "build"},
        path,
    )
    if "space" not in data:
        raise ConfigError(f"{path}: 'space' is required, e.g. space: private")
    check_name(data["space"], f"{path}: space")
    resources = typed(data, "resources", dict, path)
    allow_keys(resources, {"cpu", "memory"}, f"{path}: resources")
    template = typed(data, "template", dict, path)
    if "metadata" in template:
        raise ConfigError(f"{path}: template.metadata is set by tarkan and cannot be changed")

    agent = Agent(
        name=name,
        space=data["space"],
        access=[load_block(home, "access", use, path) for use in typed(data, "access", list, path)],
        services=[
            load_block(home, "services", use, path) for use in typed(data, "services", list, path)
        ],
        env=env_strings(typed(data, "env", dict, path), path),
        template=template,
        contexts=build_contexts(typed(data, "build", dict, path), path),
    )
    if "cpu" in resources:
        agent.cpu_millicores = millicores(resources["cpu"], path)
    if "memory" in resources:
        agent.memory_bytes = memory_bytes(resources["memory"], path)
    if "warmup_timeout" in data:
        agent.warmup_timeout = data["warmup_timeout"]
        if type(agent.warmup_timeout) is not int or not 1 <= agent.warmup_timeout <= 3600:
            raise ConfigError(f"{path}: warmup_timeout must be 1 to 3600 seconds")
    return agent


def build_contexts(build: dict, path: Path) -> dict[str, Path]:
    allow_keys(build, {"contexts"}, f"{path}: build")
    contexts = {}
    for name, directory in typed(build, "contexts", dict, path).items():
        check_name(name, f"{path}: build context")
        # ~ and paths relative to the agent's directory both work.
        directory = (path.parent / Path(str(directory)).expanduser()).resolve()
        if not directory.is_dir():
            raise ConfigError(f"{path}: build context {name}: {directory} is not a directory")
        contexts[name] = directory
    return contexts


def load_block(home: Path, kind: str, use: object, used_in: Path) -> dict:
    """Load a block listed as `name` or `{name: {param: value}}`.

    A file in the user's blocks/ wins over the built-in one of the same name.
    """
    params = {}
    if isinstance(use, dict) and len(use) == 1:
        [(use, params)] = use.items()
        params = params or {}
    if not isinstance(params, dict):
        raise ConfigError(f"{used_in}: parameters of '{use}' must be a mapping")
    check_name(use, f"{used_in}: {kind} block")

    own = home / "blocks" / kind
    builtin = files("tarkan").joinpath("blocks", kind)
    path = next((d / f"{use}.yaml" for d in (own, builtin) if (d / f"{use}.yaml").is_file()), None)
    if path is None:
        known = {f.name[:-5] for d in (own, builtin) if d.is_dir()
                 for f in d.iterdir() if f.name.endswith(".yaml")}
        raise ConfigError(
            f"{used_in}: no {kind} block '{use}'; available: {', '.join(sorted(known))}"
        )

    block = read_yaml(path)
    allow_keys(block, {"params", "env", "egress"} if kind == "access" else {"params", "container"}, path)
    defaults = typed(block, "params", dict, path)
    allow_keys(params, set(defaults), f"{used_in}: parameters of '{use}'")
    params = {**defaults, **params}
    if missing := [name for name, value in params.items() if value is None]:
        raise ConfigError(f"{used_in}: '{use}' needs a value for {', '.join(missing)}")
    block = fill_params({k: v for k, v in block.items() if k != "params"}, params, path)
    block["name"] = use
    if kind == "access":
        block["env"] = env_strings(typed(block, "env", dict, path), path)
        block["egress"] = [check_egress(rule, path) for rule in typed(block, "egress", list, path)]
    else:
        container = typed(block, "container", dict, path)
        if "image" not in container:
            raise ConfigError(f"{path}: container.image is required")
        container["env"] = env_strings(typed(container, "env", dict, path), path)
        block["container"] = container
    return block


def check_egress(rule: object, path: Path) -> dict:
    if not isinstance(rule, dict) or not rule.get("hosts") or not isinstance(rule["hosts"], list):
        raise ConfigError(f"{path}: every egress rule needs a list of hosts")
    allow_keys(rule, {"hosts", "header", "prefix", "secret"}, f"{path}: egress")
    if ("secret" in rule) != ("header" in rule):
        raise ConfigError(f"{path}: an egress rule needs both 'secret' and 'header', or neither")
    if "secret" in rule and not re.fullmatch(r"[\w.-]+/[\w.-]+", str(rule["secret"])):
        raise ConfigError(f"{path}: secret must be <name>/<key>, not '{rule['secret']}'")
    return rule


def fill_params(value: object, params: dict, path: Path) -> object:
    """Replace ${name} in every string of a block."""
    if isinstance(value, dict):
        return {k: fill_params(v, params, path) for k, v in value.items()}
    if isinstance(value, list):
        return [fill_params(v, params, path) for v in value]
    if not isinstance(value, str):
        return value

    def param(match: re.Match) -> str:
        if match[1] not in params:
            raise ConfigError(f"{path}: {match[0]} is not listed in params")
        return str(params[match[1]])

    return PARAM.sub(param, value)


def read_yaml(path: Path) -> dict:
    try:
        data = yaml.safe_load(path.read_text())
    except yaml.YAMLError as err:
        raise ConfigError(f"{path}: not valid YAML: {err}") from err
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected a mapping at the top level")
    return data


def typed(data: dict, key: str, kind: type, path: Path) -> dict | list:
    """The value of an optional key; missing or empty means an empty dict or list."""
    value = data.get(key)
    if value is None:
        return kind()
    if not isinstance(value, kind):
        raise ConfigError(f"{path}: '{key}' must be a {'list' if kind is list else 'mapping'}")
    return value


def allow_keys(data: dict, allowed: set[str], where: object) -> None:
    unknown = [str(key) for key in data if key not in allowed]
    if unknown:
        raise ConfigError(
            f"{where}: unknown {', '.join(unknown)}; allowed: {', '.join(sorted(allowed)) or 'none'}"
        )


def check_name(name: object, what: str) -> None:
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ConfigError(f"{what} '{name}' must use only lowercase letters, digits and '-'")


def env_strings(env: dict, path: Path) -> dict[str, str]:
    result = {}
    for name, value in env.items():
        if isinstance(value, bool):
            value = str(value).lower()
        if not isinstance(value, (str, int, float)):
            raise ConfigError(f"{path}: env {name} must be a single value")
        result[str(name)] = str(value)
    return result


def millicores(value: object, path: Path) -> int:
    """2, 0.5, "2" and "500m" as millicores."""
    match = re.fullmatch(r"(\d+)m|(\d+(?:\.\d+)?)", str(value))
    result = (int(match[1]) if match[1] else round(float(match[2]) * 1000)) if match else 0
    if result <= 0:
        raise ConfigError(f"{path}: cpu must look like 2 or 500m, not '{value}'")
    return result


def memory_bytes(value: object, path: Path) -> int:
    match = re.fullmatch(r"([1-9]\d*)(Mi|Gi)", str(value))
    if not match:
        raise ConfigError(f"{path}: memory must look like 512Mi or 6Gi, not '{value}'")
    return int(match[1]) * MEMORY_UNITS[match[2]]
