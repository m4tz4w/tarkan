"""Kubernetes objects that every agent needs: worker pool, namespaces, secrets policy."""

import yaml

from tarkan.constants import secrets_namespace

NAMESPACE = "tarkan"
# Agent templates select the pool by this label (see commands/render/actor_template.py).
POOL_LABELS = {"workload": "tarkan"}
POLICY_CONFIGMAP = "k8s-credential-provider-namespace-policy"


def render_cluster(workers: dict, image: str, spaces: list[str]) -> list[dict]:
    """All of these objects. Atespaces are not here: they are made through Substrate."""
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
