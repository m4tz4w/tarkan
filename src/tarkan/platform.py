"""Names in the cluster that several commands share."""


def secrets_namespace(space: str) -> str:
    """Where the gateway reads the secrets of a space's agents from."""
    return f"{space}-secrets"
