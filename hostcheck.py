"""Only accept an explicit HTTPS DNS name, never a URL or an address literal."""
import re


def hostname(value):
    parts = value.split(".")
    if (len(value) > 253 or len(parts) < 2
            or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                       for part in parts)
            or not re.fullmatch("[a-z]{2,63}", parts[-1])
            or parts[-1] in {"local", "localhost", "internal", "onion"}):
        raise ValueError("Expected a lowercase DNS name without a scheme, port or path")
    return value
