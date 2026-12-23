"""The EgressPolicy: which hosts an agent may reach, and with which secrets."""

from tarkan.config import Agent, ConfigError
from tarkan.constants import secrets_namespace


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
    header["credentialUri"] = f"ate-secret://k8s.io/default/{secrets_namespace(space)}/{rule['secret']}"
    return {"https": {"hostnames": rule["hosts"], "effects": {"replaceHeaders": [header]}}}
