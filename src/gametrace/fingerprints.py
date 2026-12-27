import hashlib


def finding_fingerprint(rule_id: str, instance_key: str) -> str:
    """Return a stable, opaque identifier for one rule-specific incident instance."""
    value = f"{rule_id}\x1f{instance_key}".encode()
    return hashlib.sha256(value).hexdigest()
