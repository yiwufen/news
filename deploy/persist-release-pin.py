"""Atomically persist a verified News pin without editing unrelated env bytes."""
from __future__ import annotations

import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
from pathlib import Path


class PinCancelled(Exception):
    """Cancellation must escape subprocess's retries for interrupted I/O."""


def identity(info: os.stat_result) -> tuple[int, int, int]:
    return info.st_dev, info.st_ino, info.st_ctime_ns


def validate_pin(tag: str, repo: Path, env_file: Path, env: dict[str, str]) -> None:
    result = subprocess.run(
        ["docker", "compose", "--env-file", str(env_file), "--project-directory", str(repo),
         "-f", str(repo / "docker-compose.yml"), "config", "--images", "mcp", "admin"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=30,
    )
    images = result.stdout.splitlines()
    for role in ("mcp", "admin"):
        prefix = f"ghcr.io/yiwufen/news-{role}:".encode("ascii")
        if [image for image in images if image.startswith(prefix)] != [prefix + tag.encode("ascii")]:
            raise ValueError("Effective pin does not select both expected images")


def persist_pin(tag: str, repo: Path, env_file: Path) -> None:
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", tag):
        raise ValueError("Invalid image tag")
    selected = env_file.absolute()
    selected_stat = selected.lstat()
    target = selected.resolve(strict=True)
    original_stat = target.stat()
    if not stat.S_ISREG(original_stat.st_mode):
        raise ValueError("Expected a regular env file")
    original = target.read_bytes()
    env = os.environ.copy()
    env.pop("IMAGE_TAG", None)
    # Preserve the selected file's Compose fallback even when the temp file
    # is next to a symlink target in a different directory.
    env["NEWS_DEPLOY_ENV_DIR"] = str(selected.parent)

    pin = f"IMAGE_TAG={tag}".encode("ascii")
    updated = original
    # Append one final assignment so unrelated bytes, including multiline
    # values and configuration above the pin, survive unchanged.
    if not original.splitlines() or original.splitlines()[-1] != pin:
        if original and not original.endswith(b"\n"):
            updated += b"\n"
        updated += pin + b"\n"

    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".news-pin-", delete=False) as out:
        staged = Path(out.name)
        try:
            out.write(updated)
            out.flush()
            validate_pin(tag, repo, staged, env)
            subprocess.run(
                ["bash", str(Path(__file__).with_name("verify-release.sh")), tag, str(repo), str(selected)],
                env=env, stdout=subprocess.DEVNULL, check=True, timeout=60,
            )
            if updated != original:
                staged_stat = os.fstat(out.fileno())
                if (staged_stat.st_uid, staged_stat.st_gid) != (original_stat.st_uid, original_stat.st_gid):
                    os.fchown(out.fileno(), original_stat.st_uid, original_stat.st_gid)
                os.fchmod(out.fileno(), original_stat.st_mode & 0o7777)
                os.fsync(out.fileno())

            if (identity(target.stat()) != identity(original_stat) or target.read_bytes() != original
                    or identity(selected.lstat()) != identity(selected_stat)
                    or selected.resolve(strict=True) != target):
                raise OSError("Selected environment file changed before pin commit")
            if updated != original:
                # Commit point. A cancellation after the rename can report
                # failure even though the pin is already on disk.
                os.replace(staged, target)
                expected = os.fstat(out.fileno())
            else:
                expected = original_stat

            validate_pin(tag, repo, selected, env)
            current = selected.stat()
            if (selected.resolve(strict=True) != target
                    or (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino)
                    or selected.read_bytes() != updated
                    or (stat.S_ISLNK(selected_stat.st_mode)
                        and identity(selected.lstat()) != identity(selected_stat))):
                raise OSError("Selected environment file changed after pin commit")
        finally:
            staged.unlink(missing_ok=True)


def finish_deploy(tag: str, domain: str) -> None:
    print("[4/4] Cleaning up dangling images...", flush=True)
    try:
        subprocess.run(["docker", "image", "prune", "-f"], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        print("WARNING: Image cleanup failed.", file=sys.stderr)
    print(f"=== Deploy complete. Verified Admin and MCP at {tag}. ===")
    print(f"MCP endpoint: https://{domain}/mcp")


def interrupted(_signum: int, _frame: object) -> None:
    raise PinCancelled("Pin write interrupted")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    try:
        persist_pin(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]))
        if len(sys.argv) == 6 and sys.argv[4] == "--finish-deploy":
            finish_deploy(sys.argv[1], sys.argv[5])
    except (PinCancelled, OSError, ValueError, subprocess.SubprocessError):
        print("ERROR: Could not confirm completion of the requested News pin. Inspect running roles and the persisted pin.", file=sys.stderr)
        sys.exit(1)
