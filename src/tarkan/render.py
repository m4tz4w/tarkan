"""Turning an agent and its blocks into Substrate manifests."""

from tarkan.config import Agent, ConfigError

TRUST_DIR = "/run/ate/egress-trust-bundle"
TRUST_BUNDLE = f"{TRUST_DIR}/trust-bundle.pem"
# The egress gateway re-signs TLS traffic, so every client must trust its CA.
TRUST_ENV = {
    "NODE_EXTRA_CA_CERTS": TRUST_BUNDLE,
    "SSL_CERT_FILE": TRUST_BUNDLE,
    "REQUESTS_CA_BUNDLE": TRUST_BUNDLE,
    "GIT_SSL_CAINFO": TRUST_BUNDLE,
}


def render_template(agent: Agent, name: str, image: str) -> dict:
    """The ActorTemplate. name must be new on every build: templates are immutable."""
    containers = []
    for service in agent.services:
        container = {"name": service["name"], **service["container"]}
        container["env"] = env_list(container["env"])
        if not container["env"]:
            del container["env"]
        containers.append(container)
    containers.append({
        "name": "app",
        "image": image,
        "env": env_list(app_env(agent)),
        "wakeupProbe": {
            "httpGet": {"path": "/healthz", "port": 8080},
            "timeoutSeconds": agent.warmup_timeout,
        },
        "volumeMounts": [{"name": "system-info", "mountPath": TRUST_DIR}],
    })
    names = [container["name"] for container in containers]
    if repeated := sorted({n for n in names if names.count(n) > 1}):
        raise ConfigError(f"{agent.name}: more than one container named {', '.join(repeated)}")

    template = {
        "metadata": {"atespace": agent.space, "name": name},
        "workerSelector": {"matchLabels": {"workload": "tarkan"}},
        "containers": containers,
        "volumes": [{
            "name": "system-info",
            "systemInfo": {"dataSources": [{"trustBundle": {
                "names": ["egress-mitm.ate.dev", "system-roots.ate.dev"],
                "path": "trust-bundle.pem",
            }}]},
        }],
        "resources": {"limits": {
            "cpuMillicores": agent.cpu_millicores,
            "memoryBytes": agent.memory_bytes,
        }},
        "snapshotConfig": {"preferredFidelity": "SNAPSHOT_FIDELITY_MEMORY"},
    }
    return merge(template, agent.template)


def render_egress(agent: Agent) -> dict:
    """The EgressPolicy of every actor of this agent. No rules: no network."""
    rules = []
    allowed_by = {}
    for block in agent.access:
        for rule in block["egress"]:
            for host in rule["hosts"]:
                if host in allowed_by:
                    raise ConfigError(
                        f"{agent.name}: access '{allowed_by[host]}' and '{block['name']}' "
                        f"both have a rule for {host}"
                    )
                allowed_by[host] = block["name"]
            rules.append(egress_rule(rule, agent.space))
    return {"rules": rules}


def egress_rule(rule: dict, space: str) -> dict:
    if "secret" not in rule:
        return {"tlsPassthrough": {"hostnames": rule["hosts"], "ports": {"numbers": [443]}}}
    header = {"header": rule["header"]}
    if "prefix" in rule:
        header["prefix"] = rule["prefix"]
    header["credentialUri"] = f"ate-secret://k8s.io/default/{space}-secrets/{rule['secret']}"
    return {"https": {"hostnames": rule["hosts"], "effects": {"replaceHeaders": [header]}}}


def app_env(agent: Agent) -> dict[str, str]:
    """Blocks may not disagree with each other; the agent's own env wins over all."""
    env = dict(TRUST_ENV)
    set_by = dict.fromkeys(env, "tarkan")
    for block in agent.access:
        for name, value in block["env"].items():
            if env.get(name, value) != value and name not in agent.env:
                raise ConfigError(
                    f"{agent.name}: '{set_by[name]}' and '{block['name']}' set {name} to "
                    f"different values; set it in env of agent.yaml to choose one"
                )
            env[name] = value
            set_by[name] = block["name"]
    return env | agent.env


def env_list(env: dict[str, str]) -> list[dict]:
    return [{"name": name, "value": value} for name, value in env.items()]


def merge(base: object, extra: object) -> object:
    """Lay the agent's raw `template` over the generated one.

    Mappings merge key by key. Lists of named items (containers, volumes, env)
    merge item by item, so adding one keeps the others. Anything else is replaced.
    """
    if isinstance(base, dict) and isinstance(extra, dict):
        return base | {k: merge(base[k], v) if k in base else v for k, v in extra.items()}
    if isinstance(base, list) and isinstance(extra, list):
        # One volume can be mounted at several paths, so mounts go by path.
        for key in ("mountPath", "name"):
            if all(isinstance(item, dict) and key in item for item in base + extra):
                items = {item[key]: item for item in base}
                for item in extra:
                    items[item[key]] = merge(items.get(item[key], {}), item)
                return list(items.values())
    return extra
