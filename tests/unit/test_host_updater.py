"""Unit tests for deploy/updater/host_updater.py."""

from __future__ import annotations

import fcntl
import http.server
import importlib.util
import json
import subprocess
import sys
import threading
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
UPDATER_PATH = REPO_ROOT / "deploy" / "updater" / "host_updater.py"


def _load_updater_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("host_updater", UPDATER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["host_updater"] = module
    spec.loader.exec_module(module)
    return module


updater = _load_updater_module()

DIGEST_1 = "sha256:" + "1" * 64
DIGEST_2 = "sha256:" + "2" * 64
DIGEST_3 = "sha256:" + "3" * 64


class MockRegistryServer:
    """In-process OCI Registry v2 server supporting Bearer auth challenge & HEAD manifests."""

    def __init__(self, manifests: dict[tuple[str, str], str]) -> None:
        self.manifests = manifests
        self.requests: list[tuple[str, str]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                outer.requests.append(("GET", self.path))
                if self.path.startswith("/token"):
                    payload = json.dumps({"token": "mock-bearer-token"}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.send_response(404)
                self.end_headers()

            def do_HEAD(self) -> None:  # noqa: N802
                outer.requests.append(("HEAD", self.path))
                if self.headers.get("Authorization") != "Bearer mock-bearer-token":
                    self.send_response(401)
                    self.send_header(
                        "WWW-Authenticate",
                        f'Bearer realm="http://127.0.0.1:{outer.port}/token",service="mock"',
                    )
                    self.end_headers()
                    return

                # /v2/<repo>/manifests/<tag>
                prefix = "/v2/"
                marker = "/manifests/"
                if self.path.startswith(prefix) and marker in self.path:
                    rest = self.path[len(prefix) :]
                    image, tag = rest.split(marker, 1)
                    digest = outer.manifests.get((image, tag))
                    if digest is not None:
                        self.send_response(200)
                        self.send_header("Docker-Content-Digest", digest)
                        self.end_headers()
                        return
                self.send_response(404)
                self.end_headers()

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> MockRegistryServer:
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_origin_and_clone(tmp_path: Path, name: str, branch: str) -> tuple[Path, Path]:
    bare = tmp_path / f"{name}-origin.git"
    work = tmp_path / f"{name}-seed"
    clone = tmp_path / f"{name}-host"
    bare.mkdir()
    work.mkdir()

    _git(bare, "init", "--bare", f"--initial-branch={branch}")
    _git(work, "init", f"--initial-branch={branch}")
    _git(work, "config", "user.email", "test@example.invalid")
    _git(work, "config", "user.name", "Test")
    _git(work, "config", "commit.gpgsign", "false")
    (work / "README.md").write_text("init\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "initial")
    _git(work, "remote", "add", "origin", str(bare))
    _git(work, "push", "-u", "origin", branch)

    _git(tmp_path, "clone", str(bare), str(clone))
    _git(clone, "config", "user.email", "test@example.invalid")
    _git(clone, "config", "user.name", "Test")
    return work, clone


def _write_config(
    tmp_path: Path,
    port: int,
    apps: list[dict[str, Any]],
) -> Path:
    cfg = tmp_path / "apps.json"
    cfg.write_text(
        json.dumps(
            {
                "lock_file": str(tmp_path / "updater.lock"),
                "registry": f"127.0.0.1:{port}",
                "registry_scheme": "http",
                "registry_timeout_seconds": 5,
                "registry_retries": 1,
                "apps": apps,
            }
        ),
        encoding="utf-8",
    )
    return cfg


def test_semver_tag_updates_to_latest_published_and_skips_unpublished(tmp_path: Path) -> None:
    seed, host = _init_origin_and_clone(tmp_path, "fin-trace", "main")
    marker = tmp_path / "deployed.json"

    # v1.0.0 already deployed on host
    _git(seed, "tag", "v1.0.0")
    (seed / "v.txt").write_text("1.0.1\n", encoding="utf-8")
    _git(seed, "add", "v.txt")
    _git(seed, "commit", "-m", "release 1.0.1")
    _git(seed, "tag", "v1.0.1")

    # v1.0.2 tagged in git, but NOT published in GHCR yet (e.g. Trivy blocked or CI running)
    (seed / "v.txt").write_text("1.0.2\n", encoding="utf-8")
    _git(seed, "add", "v.txt")
    _git(seed, "commit", "-m", "release 1.0.2")
    _git(seed, "tag", "v1.0.2")
    _git(seed, "push", "origin", "main", "--tags")

    (host / ".env").write_text(
        f"IMAGE_TAG=v1.0.0\nIMAGE_REFERENCE=ghcr.io/yiwufen/fin-trace@{DIGEST_1}\n",
        encoding="utf-8",
    )

    manifests = {
        ("yiwufen/fin-trace", "v1.0.0"): DIGEST_1,
        ("yiwufen/fin-trace", "v1.0.1"): DIGEST_2,
        # v1.0.2 intentionally absent (404)
    }

    deploy_script = (
        "import json, pathlib, sys; "
        f"pathlib.Path({str(marker)!r}).write_text(json.dumps(sys.argv[1:]))"
    )
    with MockRegistryServer(manifests) as reg:
        cfg_path = _write_config(
            tmp_path,
            reg.port,
            [
                {
                    "name": "fin-trace",
                    "strategy": "semver-tag",
                    "repo_dir": str(host),
                    "env_file": str(host / ".env"),
                    "branch": "main",
                    "images": ["yiwufen/fin-trace"],
                    "deploy_cmd": [sys.executable, "-c", deploy_script, "{tag}", "{digest}"],
                }
            ],
        )
        cfg = updater.UpdaterConfig.from_file(cfg_path)
        results = updater.run_updater(cfg)

    assert len(results) == 1
    assert results[0].status == "updated"
    assert json.loads(marker.read_text(encoding="utf-8")) == ["v1.0.1", DIGEST_2]
    # Host repo was synced to latest main before running deploy_cmd
    assert (host / "v.txt").read_text(encoding="utf-8") == "1.0.2\n"


def test_semver_tag_up_to_date_and_no_auto_downgrade(tmp_path: Path) -> None:
    seed, host = _init_origin_and_clone(tmp_path, "fin-trace", "main")
    _git(seed, "tag", "v1.0.0")
    (seed / "v.txt").write_text("1.1.0\n", encoding="utf-8")
    _git(seed, "add", "v.txt")
    _git(seed, "commit", "-m", "release 1.1.0")
    _git(seed, "tag", "v1.1.0")
    _git(seed, "push", "origin", "main", "--tags")

    # Host is already on v1.1.0 with matching digest -> up_to_date
    (host / ".env").write_text(
        f"IMAGE_TAG=v1.1.0\nIMAGE_REFERENCE=ghcr.io/yiwufen/fin-trace@{DIGEST_2}\n",
        encoding="utf-8",
    )
    manifests = {
        ("yiwufen/fin-trace", "v1.0.0"): DIGEST_1,
        ("yiwufen/fin-trace", "v1.1.0"): DIGEST_2,
    }
    with MockRegistryServer(manifests) as reg:
        cfg_path = _write_config(
            tmp_path,
            reg.port,
            [
                {
                    "name": "fin-trace",
                    "strategy": "semver-tag",
                    "repo_dir": str(host),
                    "env_file": str(host / ".env"),
                    "branch": "main",
                    "images": ["yiwufen/fin-trace"],
                    "deploy_cmd": [sys.executable, "-c", "raise SystemExit(99)"],
                }
            ],
        )
        results = updater.run_updater(updater.UpdaterConfig.from_file(cfg_path))
    assert results[0].status == "up_to_date"

    # Even if v1.1.0 disappears from registry, must NOT downgrade to v1.0.0
    with MockRegistryServer({("yiwufen/fin-trace", "v1.0.0"): DIGEST_1}) as reg:
        cfg_path = _write_config(
            tmp_path,
            reg.port,
            [
                {
                    "name": "fin-trace",
                    "strategy": "semver-tag",
                    "repo_dir": str(host),
                    "env_file": str(host / ".env"),
                    "branch": "main",
                    "images": ["yiwufen/fin-trace"],
                    "deploy_cmd": [sys.executable, "-c", "raise SystemExit(99)"],
                }
            ],
        )
        results = updater.run_updater(updater.UpdaterConfig.from_file(cfg_path))
    assert results[0].status == "skipped"


def test_branch_sha_requires_all_images_ready_before_deploy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed, host = _init_origin_and_clone(tmp_path, "news", "master")
    (seed / "app.py").write_text("print('v2')\n", encoding="utf-8")
    _git(seed, "add", "app.py")
    _git(seed, "commit", "-m", "new feature")
    _git(seed, "push", "origin", "master")
    target_sha = _git(seed, "rev-parse", "HEAD")
    target_tag = f"sha-{target_sha}"

    env_file = tmp_path / "news.env"
    env_file.write_text("IMAGE_TAG=sha-0000000\n", encoding="utf-8")
    marker = tmp_path / "news-deployed.txt"

    # Only news-mcp published; news-admin missing -> must skip cleanly
    with MockRegistryServer({("yiwufen/news-mcp", target_tag): DIGEST_1}) as reg:
        cfg_path = _write_config(
            tmp_path,
            reg.port,
            [
                {
                    "name": "news",
                    "strategy": "branch-sha",
                    "repo_dir": str(host),
                    "env_file": str(env_file),
                    "branch": "master",
                    "reset_hard_before_deploy": True,
                    "images": ["yiwufen/news-mcp", "yiwufen/news-admin"],
                    "deploy_cmd": [
                        sys.executable,
                        "-c",
                        f"import os, pathlib; pathlib.Path({str(marker)!r}).write_text(os.environ['IMAGE_TAG'])",
                    ],
                    "deploy_env": {"IMAGE_TAG": "{tag}"},
                }
            ],
        )
        results = updater.run_updater(updater.UpdaterConfig.from_file(cfg_path))
    assert results[0].status == "skipped"
    assert not marker.exists()

    # The real changed-pin and verification entry points are covered by
    # test_news_deploy. Keep this fixture focused on registry publication.
    monkeypatch.setattr(updater, "verify_news_release", lambda _, env: env["IMAGE_TAG"] == target_tag)

    # Both images published -> deploys with IMAGE_TAG=sha-<sha>
    manifests = {
        ("yiwufen/news-mcp", target_tag): DIGEST_1,
        ("yiwufen/news-admin", target_tag): DIGEST_2,
    }
    with MockRegistryServer(manifests) as reg:
        cfg_path = _write_config(
            tmp_path,
            reg.port,
            [
                {
                    "name": "news",
                    "strategy": "branch-sha",
                    "repo_dir": str(host),
                    "env_file": str(env_file),
                    "branch": "master",
                    "reset_hard_before_deploy": True,
                    "images": ["yiwufen/news-mcp", "yiwufen/news-admin"],
                    "deploy_cmd": [
                        sys.executable,
                        "-c",
                        f"import os, pathlib; pathlib.Path({str(marker)!r}).write_text(os.environ['IMAGE_TAG'])",
                    ],
                    "deploy_env": {"IMAGE_TAG": "{tag}"},
                }
            ],
        )
        results = updater.run_updater(updater.UpdaterConfig.from_file(cfg_path))
    assert results[0].status == "updated"
    assert marker.read_text(encoding="utf-8") == target_tag


def test_hold_file_dry_run_dirty_worktree_and_multi_app_isolation(tmp_path: Path) -> None:
    seed_a, host_a = _init_origin_and_clone(tmp_path, "app-a", "main")
    seed_b, host_b = _init_origin_and_clone(tmp_path, "app-b", "master")

    _git(seed_a, "tag", "v2.0.0")
    _git(seed_a, "push", "origin", "main", "--tags")
    (seed_b / "x.txt").write_text("2\n", encoding="utf-8")
    _git(seed_b, "add", "x.txt")
    _git(seed_b, "commit", "-m", "second")
    _git(seed_b, "push", "origin", "master")
    sha_b = _git(seed_b, "rev-parse", "HEAD")

    # Dirty worktree on app-a causes app-a to fail, but app-b still updates!
    (host_a / "README.md").write_text("hand edited\n", encoding="utf-8")
    marker_b = tmp_path / "b-ok.txt"
    manifests = {
        ("yiwufen/a", "v2.0.0"): DIGEST_1,
        ("yiwufen/b", f"sha-{sha_b}"): DIGEST_3,
    }
    with MockRegistryServer(manifests) as reg:
        cfg_path = _write_config(
            tmp_path,
            reg.port,
            [
                {
                    "name": "app-a",
                    "strategy": "semver-tag",
                    "repo_dir": str(host_a),
                    "branch": "main",
                    "images": ["yiwufen/a"],
                    "deploy_cmd": [sys.executable, "-c", "pass"],
                },
                {
                    "name": "app-b",
                    "strategy": "branch-sha",
                    "repo_dir": str(host_b),
                    "branch": "master",
                    "reset_hard_before_deploy": True,
                    "images": ["yiwufen/b"],
                    "deploy_cmd": [
                        sys.executable,
                        "-c",
                        f"import pathlib; pathlib.Path({str(marker_b)!r}).write_text('ok')",
                    ],
                },
            ],
        )
        # Dry run first
        dry_results = updater.run_updater(updater.UpdaterConfig.from_file(cfg_path), dry_run=True)
        assert [r.status for r in dry_results] == ["failed", "dry_run"]
        assert not marker_b.exists()

        # Real run: app-a fails, app-b succeeds, main() returns exit code 1
        exit_code = updater.main(["--config", str(cfg_path)])
        assert exit_code == 1
        assert marker_b.read_text(encoding="utf-8") == "ok"

        # Hold file skips app-a cleanly
        (host_a / ".deploy-hold").write_text("rolled back\n", encoding="utf-8")
        hold_results = updater.run_updater(
            updater.UpdaterConfig.from_file(cfg_path), only_apps={"app-a"}
        )
        assert hold_results[0].status == "skipped"
        assert ".deploy-hold" in hold_results[0].detail


def test_flock_skips_when_lock_already_held(tmp_path: Path) -> None:
    cfg_path = _write_config(tmp_path, 9, [])
    cfg = updater.UpdaterConfig.from_file(cfg_path)
    with cfg.lock_file.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        results = updater.run_updater(cfg)
    assert results == []


def test_apps_example_json_is_valid_config() -> None:
    example = REPO_ROOT / "deploy" / "updater" / "apps.example.json"
    cfg = updater.UpdaterConfig.from_file(example)
    names = [app.name for app in cfg.apps]
    assert names == ["fin-trace", "news"]
    assert cfg.apps[0].strategy == "semver-tag"
    assert cfg.apps[1].strategy == "branch-sha"


def test_edge_net_isolation_contract() -> None:
    app_compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    infra_compose = (REPO_ROOT / "deploy" / "infra" / "docker-compose.yml").read_text(encoding="utf-8")

    # App compose: mcp and admin join both knowledge-net and edge-net; neo4j stays private on knowledge-net
    neo4j_block = app_compose.split("\n  neo4j:\n", 1)[1].split("\nnetworks:\n", 1)[0]
    neo4j_lines = [line.strip() for line in neo4j_block.splitlines() if not line.lstrip().startswith("#")]
    assert "- knowledge-net" in neo4j_lines
    assert "- edge-net" not in neo4j_lines
    assert "edge-net:\n    external: true" in app_compose

    # Infra compose: edge-caddy & edge-cloudflared only on edge-net, never knowledge-net,
    # keeping knowledge-caddy alias for zero-downtime Cloudflare Tunnel migration
    assert "container_name: edge-caddy" in infra_compose
    assert "container_name: edge-cloudflared" in infra_compose
    assert "knowledge-caddy" in infra_compose  # alias for smooth tunnel cutover
    assert "\n  knowledge-net:" not in infra_compose
    assert "\n  edge-net:\n    external: true" in infra_compose



@pytest.mark.parametrize("ready", [True, False])
@pytest.mark.parametrize("dry_run", [True, False])
def test_news_matching_pin_requires_running_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ready: bool, dry_run: bool,
) -> None:
    tag = "sha-" + "a" * 40
    config = updater.AppConfig.from_dict({
        "name": "news", "strategy": "branch-sha", "repo_dir": str(tmp_path),
        "branch": "master", "images": ["yiwufen/news-mcp", "yiwufen/news-admin"],
        "deploy_cmd": ["bash", "deploy.sh"],
    })
    config.env_file.write_text(f"IMAGE_TAG={tag}\n")
    monkeypatch.setattr(updater, "git_out", lambda *_: "a" * 40)
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        assert kwargs["env"]["ENV_FILE"] == str(config.env_file)
        assert kwargs["env"]["IMAGE_TAG"] == tag
        assert kwargs.get("capture_output", True)
        return subprocess.CompletedProcess(command, int(not ready), "", "")

    monkeypatch.setattr(updater, "run_cmd", run)
    result = updater.process_app(config, None, dry_run=dry_run, force=False)
    assert result.status == ("up_to_date" if ready else "failed")
    assert calls == [["bash", "deploy/verify-release.sh", "--persisted", tag, str(tmp_path), str(config.env_file)]]
    assert config.env_file.read_text() == f"IMAGE_TAG={tag}\n"
