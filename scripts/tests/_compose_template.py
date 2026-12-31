"""Shared readers for the root Compose template fixtures."""


def load_compose_mega2_env(path):
    """Parse services.mega2.environment from a root Compose YAML template."""
    lines = path.read_text(encoding="utf-8").splitlines()
    in_services = False
    in_mega2 = False
    in_env = False
    in_shared_env = False
    shared_env = {}
    env = {}
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_services = stripped == "services:"
            in_shared_env = stripped == "x-mega2-env: &mega2-env"
            in_mega2 = False
            in_env = False
            continue
        if in_services and indent == 2 and stripped.endswith(":"):
            in_mega2 = stripped == "mega2:"
            in_env = False
            continue
        if in_mega2 and indent == 4:
            in_env = stripped == "environment:"
            if stripped == "environment: *mega2-env":
                env.update(shared_env)
            continue
        if ((in_env and indent >= 6) or (in_shared_env and indent == 2)) and ":" in stripped:
            key, val = stripped.split(":", 1)
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            target = shared_env if in_shared_env else env
            target[key.strip()] = val
    return env
