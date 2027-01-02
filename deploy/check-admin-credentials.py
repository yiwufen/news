"""Reject ambiguous Admin credential values using Compose's dotenv parser."""
from __future__ import annotations

import json
import os
import subprocess
import sys

CREDENTIALS = ("ADMIN_TOKEN", "JWT_SECRET")


def check_credentials(repo: str, env_file: str) -> bool:
    # With no service-level environment overrides, this disposable model
    # exposes which keys the file supplies, including explicit blank values.
    image = "news-config-probe:local"
    model = {"services": {
        "probe": {"image": image, "env_file": [env_file]},
        "caller": {"image": image, "environment": list(CREDENTIALS)},
    }}
    result = subprocess.run(
        ["docker", "compose", "--env-file", env_file, "--project-directory", repo,
         "-f", "-", "config", "--format", "json"],
        input=json.dumps(model), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, check=True, timeout=30,
    )
    services = json.loads(result.stdout)["services"]
    parsed = services["probe"].get("environment", {})
    caller = services["caller"].get("environment", {})
    # Compose's JSON escapes dollar signs. Compare like representations;
    # the caller service inherits variables through Compose's data model.
    return isinstance(parsed, dict) and isinstance(caller, dict) and all(
        name not in os.environ or (
            name in caller and (name not in parsed or parsed[name] == caller[name])
        ) for name in CREDENTIALS
    )


if __name__ == "__main__":
    try:
        allowed = check_credentials(sys.argv[1], sys.argv[2])
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        allowed = False
    sys.exit(0 if allowed else 1)
