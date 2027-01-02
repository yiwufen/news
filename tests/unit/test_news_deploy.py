"""Exercise the shell entry point with a disposable project and fake Docker."""
from __future__ import annotations

import concurrent.futures
import os
import shutil
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy.sh"


@pytest.fixture
def sandbox(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    (tmp_path / "docker-compose.yml").write_text("services: {}\n")
    env_file = tmp_path / ".env"
    env_file.write_text("IMAGE_TAG=sha-prior\n# fixture\n")
    binaries = tmp_path / "bin"
    binaries.mkdir()
    commands = {
        "git": "exit 0",
        "sleep": "exit 0",
        "docker": '''
printf '%s\\n' "$*" >> "$NEWS43_CALLS"
case "$1 $2" in
    "compose --env-file")
        envfile="$3"
        [[ "$4" == --project-directory && "$6" == -f ]] || exit 1
        if [[ "$7" == - ]]; then
            [[ -n "${NEWS43_REAL_DOCKER:-}" ]] || exit 1
            exec "$NEWS43_REAL_DOCKER" "$@"
        fi
        [[ "$7" == "$5/docker-compose.yml" ]] || exit 1
        case "$8" in
            config)
                [[ -z "${IMAGE_TAG+x}" ]] || exit 1
                if [[ "$NEWS43_CASE" == pin_parse_error ]]; then
                    echo 'FAKE_PRIVATE_SENTINEL from staged config' >&2
                    exit 1
                fi
                if [[ "$NEWS43_CASE" == post_stage_disappears ]]; then touch "$NEWS43_CALLS.lost"; fi
                if [[ "$NEWS43_CASE" == blocked && "$envfile" == */.news-pin-* ]]; then
                    touch "$NEWS43_CALLS.ready"
                    while [[ ! -e "$NEWS43_CALLS.release" ]]; do /bin/sleep 0.01; done
                fi
                tag=$(sed -n 's/^IMAGE_TAG=//p' "$envfile" | tail -1)
                if [[ "$NEWS43_CASE" == pin_wrong ]]; then tag=sha-other; fi
                printf 'ghcr.io/yiwufen/news-mcp:%s\\nghcr.io/yiwufen/news-admin:%s\\n' "$tag" "$tag"
                ;;
            pull)
                if [[ "$NEWS43_CASE" == real_parser_error && -n "${NEWS43_REAL_DOCKER:-}" ]]; then
                    exec "$NEWS43_REAL_DOCKER" "${@:1:7}" config --format json admin
                fi
                if [[ "$NEWS43_CASE" == pull ]]; then
                    echo 'FAKE_PRIVATE_SENTINEL pull stdout'
                    echo 'FAKE_PRIVATE_SENTINEL pull stderr' >&2
                    exit 1
                fi
                ;;
            up)
                if [[ "$NEWS43_CASE" == up ]]; then
                    echo 'FAKE_PRIVATE_SENTINEL up stdout'
                    echo 'FAKE_PRIVATE_SENTINEL up stderr' >&2
                    exit 1
                fi
                if [[ -n "${NEWS43_REAL_DOCKER:-}" ]]; then
                    set -o pipefail
                    "$NEWS43_REAL_DOCKER" "${@:1:7}" config --format json admin 2>/dev/null |
                        python3 -c 'import json, os, sys
actual = json.load(sys.stdin)["services"]["admin"]["environment"]
for name in ("ADMIN_TOKEN", "JWT_SECRET"):
    assert actual[name] == os.environ["NEWS43_EXPECT_" + name]
' >/dev/null 2>&1 || exit 1
                    touch "$NEWS43_CALLS.credentials"
                fi
                ;;
            ps)
                [[ "$NEWS43_CASE" != daemon ]] || exit 1
                printf '%s\\n' "$IMAGE_TAG" > "$NEWS43_CALLS.tag"
                role="${!#}"
                if [[ "$role" == mcp && -f "$NEWS43_CALLS.lost" ]]; then
                    if [[ "$NEWS43_CASE" == replaced ]]; then echo mcp-new; fi
                    exit 0
                fi
                if [[ "$NEWS43_CASE" == private_error ]]; then
                    echo 'FAKE_PRIVATE_SENTINEL from Compose' >&2
                    exit 1
                fi
                if [[ "$role" == admin && "$NEWS43_CASE" == missing ]]; then exit 0; fi
                printf '%s\\n' "$role"
                if [[ "$role" == admin && "$NEWS43_CASE" == duplicate ]]; then printf '%s\\n' admin; fi
                if [[ "$role" == mcp ]]; then printf '%s\\n' worker; fi
                ;;
        esac ;;
    "image inspect")
        printf 'sha256:%s\\n' "${!#}" ;;
    "container inspect")
        role="${!#}"
        if [[ "$role" == worker ]]; then
            echo 'True sha256:worker running healthy'
            exit 0
        fi
        status=running health=healthy tag=$(cat "$NEWS43_CALLS.tag")
        if [[ "$role" == admin && ( "$NEWS43_CASE" == vanished || "$NEWS43_CASE" == replaced ) ]]; then
            touch "$NEWS43_CALLS.lost"
        fi
        if [[ "$role" == mcp-new ]]; then role=mcp; fi
        if [[ "$role" == admin ]]; then
            case "$NEWS43_CASE" in
                stale) tag=sha-prior ;;
                unhealthy|starting) health="$NEWS43_CASE" ;;
                stopped) status=exited ;;
                nohealth) health=missing ;;
            esac
        fi
        printf 'False sha256:ghcr.io/yiwufen/news-%s:%s %s %s started-at\\n' "$role" "$tag" "$status" "$health" ;;
esac
''',
    }
    for name, body in commands.items():
        executable = binaries / name
        executable.write_text("#!/bin/bash\n" + body + "\n")
        executable.chmod(0o700)
    env = {
        "PATH": f"{binaries}{os.pathsep}{os.defpath}",
        "REPO_DIR": str(tmp_path), "ENV_FILE": str(env_file),
        "DATA_DIR": str(tmp_path / "data"), "NEWS43_CALLS": str(tmp_path / "calls"),
        "RETRY_ATTEMPTS": "1", "IMAGE_TAG": "sha-candidate",
    }
    return env_file, env


@pytest.mark.parametrize("failure", ["pull", "up", "unhealthy", "starting", "stale", "stopped", "missing", "daemon", "duplicate", "nohealth"])
def test_failed_deploy_keeps_prior_pin(sandbox: tuple[Path, dict[str, str]], failure: str) -> None:
    env_file, env = sandbox
    result = subprocess.run(["bash", str(SCRIPT)], env={**env, "NEWS43_CASE": failure},
                            capture_output=True, text=True, timeout=5)
    assert result.returncode != 0
    assert env_file.read_text() == "IMAGE_TAG=sha-prior\n# fixture\n"
    assert "Deploy complete" not in result.stdout
    calls = Path(env["NEWS43_CALLS"]).read_text()
    assert "image prune" not in calls
    if failure == "pull":
        assert " up " not in calls


def test_verified_deploy_no_change_and_explicit_rollback(sandbox: tuple[Path, dict[str, str]]) -> None:
    env_file, env = sandbox
    env["NEWS43_CASE"] = "success"
    calls = Path(env["NEWS43_CALLS"])
    expected = env_file.read_text()
    for tag in ("sha-candidate", "sha-prior"):
        env["IMAGE_TAG"] = tag
        deploy = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=5)
        assert deploy.returncode == 0, deploy.stderr
        expected += f"IMAGE_TAG={tag}\n"
        assert env_file.read_text() == expected
        assert "up -d --no-build mcp admin" in calls.read_text()
        assert "--remove-orphans" not in calls.read_text()
        calls.write_text("")
        assert verify(env).returncode == 0
        assert all(any(probe in line for probe in (" ps ", "image inspect", "container inspect"))
                   for line in calls.read_text().splitlines())


VERIFIER = SCRIPT.parent / "deploy" / "verify-release.sh"


def verify(env: dict[str, str], *, fixture: str = "success") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(VERIFIER), env["IMAGE_TAG"], env["REPO_DIR"], env["ENV_FILE"]],
        env={**env, "NEWS43_CASE": fixture}, capture_output=True, text=True, timeout=5,
    )


def test_verifier_treats_env_as_data_and_uses_requested_pin(sandbox: tuple[Path, dict[str, str]]) -> None:
    env_file, env = sandbox
    proof = env_file.parent / "PROOF"
    data = f"VALUE=$(touch {proof})\nREQUESTED_TAG=sha-other\nIMAGE_TAG=sha-other\n"
    env_file.write_text(data)
    # The argument remains authoritative even with conflicting shell state.
    result = subprocess.run(
        ["bash", str(VERIFIER), env["IMAGE_TAG"], env["REPO_DIR"], env["ENV_FILE"]],
        env={**env, "IMAGE_TAG": "sha-shell-other", "NEWS43_CASE": "success"},
        capture_output=True, text=True, timeout=5,
    )
    assert not proof.exists()
    assert result.returncode == 0
    assert env_file.read_text() == data
    calls = Path(env["NEWS43_CALLS"]).read_text()
    assert ":sha-candidate" in calls and ":sha-other" not in calls and ":sha-shell-other" not in calls


def test_verifier_does_not_log_parser_error(sandbox: tuple[Path, dict[str, str]]) -> None:
    env_file, env = sandbox
    env_file.write_text("VALUE=broken FAKE_PRIVATE_SENTINEL\n")
    result = verify(env, fixture="private_error")
    assert result.returncode != 0
    assert "FAKE_PRIVATE_SENTINEL" not in result.stdout + result.stderr


def test_initial_pin_preserves_unterminated_env_bytes(sandbox: tuple[Path, dict[str, str]]) -> None:
    env_file, env = sandbox
    env_file.write_bytes(b"JWT_SECRET=FAKE")
    env_file.chmod(0o640)
    result = subprocess.run(["bash", str(SCRIPT)], env={**env, "NEWS43_CASE": "success"},
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert env_file.read_bytes() == b"JWT_SECRET=FAKE\nIMAGE_TAG=sha-candidate\n"
    assert env_file.stat().st_mode & 0o777 == 0o640


def test_first_role_disappears_during_second_role_check(sandbox: tuple[Path, dict[str, str]]) -> None:
    env_file, env = sandbox
    result = subprocess.run(["bash", str(SCRIPT)], env={**env, "NEWS43_CASE": "vanished"},
                            capture_output=True, text=True, timeout=5)
    assert result.returncode != 0
    assert env_file.read_text() == "IMAGE_TAG=sha-prior\n# fixture\n"


def test_verifier_rejects_replaced_first_role(sandbox: tuple[Path, dict[str, str]]) -> None:
    _, env = sandbox
    assert verify(env, fixture="replaced").returncode != 0


@pytest.mark.parametrize("fixture", ["pin_parse_error", "pin_wrong", "post_stage_disappears"])
def test_precommit_failure_preserves_existing_bytes(
    sandbox: tuple[Path, dict[str, str]], fixture: str,
) -> None:
    env_file, env = sandbox
    original = env_file.read_bytes()
    result = subprocess.run(["bash", str(SCRIPT)], env={**env, "NEWS43_CASE": fixture},
                            capture_output=True, text=True, timeout=5)
    assert result.returncode != 0
    assert "FAKE_PRIVATE_SENTINEL" not in result.stdout + result.stderr
    assert env_file.read_bytes() == original
    assert not list(env_file.parent.glob(".news-pin-*"))


@pytest.mark.parametrize("failure", [OSError("write failed"), InterruptedError("interrupted")])
def test_pin_replacement_failure_leaves_prior_file(
    sandbox: tuple[Path, dict[str, str]], monkeypatch: pytest.MonkeyPatch, failure: OSError,
) -> None:
    import runpy

    env_file, env = sandbox
    persist = runpy.run_path(str(SCRIPT.parent / "deploy" / "persist-release-pin.py"))["persist_pin"]
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("NEWS43_CASE", "success")
    original = env_file.read_bytes()

    def fail_replace(staged: Path, dest: Path) -> None:
        assert dest == env_file
        assert staged.read_bytes().endswith(b"IMAGE_TAG=sha-candidate\n")
        raise failure

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(type(failure)):
        persist("sha-candidate", env_file.parent, env_file)
    assert env_file.read_bytes() == original
    assert not list(env_file.parent.glob(".news-pin-*"))


PIN_HELPER = SCRIPT.parent / "deploy" / "persist-release-pin.py"


def wait_for_staged_validation(calls: Path, process: subprocess.Popen[str]) -> None:
    ready = calls.with_suffix(".ready")
    deadline = time.monotonic() + 3
    while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert ready.exists() and process.poll() is None


@pytest.mark.parametrize("trial", range(3))
def test_sigterm_during_staged_compose_preserves_pin(
    sandbox: tuple[Path, dict[str, str]], trial: int,
) -> None:
    env_file, env = sandbox
    calls = Path(env["NEWS43_CALLS"])
    original = env_file.read_bytes()
    with subprocess.Popen([sys.executable, str(PIN_HELPER), env["IMAGE_TAG"], env["REPO_DIR"], str(env_file)],
                          env={**env, "NEWS43_CASE": "blocked"}, text=True,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        try:
            wait_for_staged_validation(calls, process)
            process.send_signal(signal.SIGTERM)
            time.sleep(0.1)
        finally:
            calls.with_suffix(".release").touch()
        assert process.wait(timeout=5) != 0, f"trial {trial} returned success"
    assert env_file.read_bytes() == original
    assert not list(env_file.parent.glob(".news-pin-*"))


def test_pin_does_not_update_either_target_when_env_symlink_retargets(
    sandbox: tuple[Path, dict[str, str]],
) -> None:
    original, env = sandbox
    calls = Path(env["NEWS43_CALLS"])
    selected = original.with_name("selected.env")
    selected.symlink_to(original.name)
    other = original.with_name("other.env")
    other.write_text("IMAGE_TAG=sha-other\n")
    original_bytes = original.read_bytes()
    with subprocess.Popen([sys.executable, str(PIN_HELPER), env["IMAGE_TAG"], env["REPO_DIR"], str(selected)],
                          env={**env, "NEWS43_CASE": "blocked"}, text=True) as process:
        try:
            wait_for_staged_validation(calls, process)
            next_link = original.with_name("next-link")
            next_link.symlink_to(other.name)
            next_link.replace(selected)
        finally:
            calls.with_suffix(".release").touch()
        assert process.wait(timeout=5) != 0
    assert selected.resolve() == other
    assert original.read_bytes() == original_bytes
    assert other.read_text() == "IMAGE_TAG=sha-other\n"
    assert not list(original.parent.glob(".news-pin-*"))


@pytest.fixture
def updater_module(monkeypatch: pytest.MonkeyPatch):
    import importlib.util

    updater_source = SCRIPT.parent / "deploy" / "updater" / "host_updater.py"
    spec = importlib.util.spec_from_file_location("news_test_updater", updater_source)
    assert spec is not None and spec.loader is not None
    updater = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, updater)
    spec.loader.exec_module(updater)
    return updater


@pytest.mark.parametrize("fixture", ["env_other", "env_empty", "false_success", "conflicting_override"])
def test_updater_changed_pin_checks_exact_effective_release(
    sandbox: tuple[Path, dict[str, str]], monkeypatch: pytest.MonkeyPatch, fixture: str, updater_module,
) -> None:
    updater = updater_module
    env_file, env = sandbox
    repo = env_file.parent
    (repo / "deploy").mkdir()
    shutil.copyfile(VERIFIER, repo / "deploy" / VERIFIER.name)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("NEWS43_CASE", "success")
    desired = "sha-" + "a" * 40
    proof = repo / "PROOF"
    other = "sha-other" if fixture == "env_other" else ""
    extra = f"REQUESTED_TAG={other}\nVALUE=$(touch {proof})\n"
    env_file.write_text("IMAGE_TAG=sha-prior\n" + extra)
    cfg = updater.AppConfig.from_dict({
        "name": "news", "strategy": "branch-sha", "repo_dir": str(repo), "env_file": str(env_file),
        "images": ["yiwufen/news-mcp", "yiwufen/news-admin"],
        "deploy_cmd": ["bash", str(SCRIPT)] if fixture != "false_success" else ["bash", "-c", "exit 0"],
        "deploy_env": {"IMAGE_TAG": "sha-other" if fixture == "conflicting_override" else "{tag}"},
    })
    monkeypatch.setattr(updater, "git_out", lambda *_: "a" * 40)
    monkeypatch.setattr(updater, "sync_repo_before_deploy", lambda *_: None)
    registry = SimpleNamespace(get_manifest_digest=lambda *_: "sha256:" + "a" * 64)
    result = updater.process_app(cfg, registry, dry_run=False, force=False)
    if fixture in {"false_success", "conflicting_override"}:
        assert result.status == "failed"
        assert env_file.read_text() == "IMAGE_TAG=sha-prior\n" + extra
        assert not proof.exists()
    else:
        assert not proof.exists()
        assert result.status == "updated", result.detail
        assert env_file.read_text().endswith(f"IMAGE_TAG={desired}\n")


def test_pin_updates_stable_symlink_target(sandbox: tuple[Path, dict[str, str]]) -> None:
    original, env = sandbox
    selected_dir = original.parent / "selected"
    selected_dir.mkdir()
    selected = selected_dir / "selected.env"
    selected.symlink_to(original)
    result = subprocess.run(
        [sys.executable, str(PIN_HELPER), env["IMAGE_TAG"], env["REPO_DIR"], str(selected)],
        env={**env, "NEWS43_CASE": "success"}, capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert selected.is_symlink() and selected.resolve() == original
    assert original.read_text().endswith("IMAGE_TAG=sha-candidate\n")


def test_unpinned_manual_deploy_uses_compose_resolution(sandbox: tuple[Path, dict[str, str]]) -> None:
    env_file, env = sandbox
    env.pop("IMAGE_TAG")
    original = env_file.read_bytes()
    result = subprocess.run(["bash", str(SCRIPT)], env={**env, "NEWS43_CASE": "success"},
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert env_file.read_bytes() == original
    assert Path(env["NEWS43_CALLS"]).with_suffix(".tag").read_text() == "sha-prior\n"


def test_deploy_entrypoint_sigterm_stops_pin_writer(sandbox: tuple[Path, dict[str, str]]) -> None:
    env_file, env = sandbox
    calls = Path(env["NEWS43_CALLS"])
    original = env_file.read_bytes()
    with subprocess.Popen(["bash", str(SCRIPT)], env={**env, "NEWS43_CASE": "blocked"},
                          text=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        try:
            wait_for_staged_validation(calls, process)
            process.send_signal(signal.SIGTERM)
            assert process.wait(timeout=5) != 0
        finally:
            calls.with_suffix(".release").touch()
    wait_for_staging_cleanup(env_file.parent)
    assert env_file.read_bytes() == original


def wait_for_staging_cleanup(directory: Path) -> None:
    deadline = time.monotonic() + 3
    while list(directory.glob(".news-pin-*")) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not list(directory.glob(".news-pin-*"))


@pytest.fixture
def changed_pin_updater(sandbox, monkeypatch: pytest.MonkeyPatch, updater_module):
    env_file, env = sandbox
    repo = env_file.parent
    (repo / "deploy").mkdir()
    shutil.copyfile(VERIFIER, repo / "deploy" / VERIFIER.name)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(updater_module, "git_out", lambda *_: "a" * 40)
    monkeypatch.setattr(updater_module, "sync_repo_before_deploy", lambda *_: None)
    registry = SimpleNamespace(get_manifest_digest=lambda *_: "sha256:" + "a" * 64)

    def update(timeout: int = 10, *, dry_run: bool = False):
        app = updater_module.AppConfig.from_dict({
            "name": "news", "strategy": "branch-sha", "repo_dir": str(repo), "env_file": str(env_file),
            "images": ["yiwufen/news-mcp", "yiwufen/news-admin"], "deploy_cmd": ["bash", str(SCRIPT)],
            "deploy_env": {"IMAGE_TAG": "{tag}"}, "deploy_timeout_seconds": timeout,
        })
        return updater_module.process_app(app, registry, dry_run=dry_run, force=False)

    return update


def test_updater_timeout_stops_pin_writer(
    sandbox: tuple[Path, dict[str, str]], monkeypatch: pytest.MonkeyPatch, changed_pin_updater,
) -> None:
    env_file, env = sandbox
    calls = Path(env["NEWS43_CALLS"])
    original = env_file.read_bytes()
    monkeypatch.setenv("NEWS43_CASE", "blocked")
    with concurrent.futures.ThreadPoolExecutor() as pool:
        future = pool.submit(changed_pin_updater, 2)
        try:
            result = future.result(timeout=8)
            assert calls.with_suffix(".ready").exists(), "did not reach staged validation"
            assert result.status == "failed"
        finally:
            calls.with_suffix(".release").touch()
    wait_for_staging_cleanup(env_file.parent)
    assert env_file.read_bytes() == original


@pytest.mark.parametrize("stage", ["pull", "up"])
def test_updater_does_not_log_raw_compose_diagnostics(
    sandbox: tuple[Path, dict[str, str]], stage: str, monkeypatch: pytest.MonkeyPatch,
    changed_pin_updater, capfd: pytest.CaptureFixture[str],
) -> None:
    env_file, _ = sandbox
    original = env_file.read_bytes()
    monkeypatch.setenv("NEWS43_CASE", stage)
    assert changed_pin_updater().status == "failed"
    output = capfd.readouterr()
    assert "FAKE_PRIVATE_SENTINEL" not in output.out + output.err
    expected_stage = "image pull" if stage == "pull" else "recreation"
    assert expected_stage in output.err
    assert env_file.read_bytes() == original


def offline_compose(env_file: Path, env: dict[str, str], case: str) -> None:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker Compose CLI unavailable")
    env.update(NEWS43_REAL_DOCKER=docker, DOCKER_HOST=f"unix://{env_file.parent}/no-daemon.sock",
               NEWS43_CASE=case)
    if subprocess.run([docker, "compose", "version"], env=env, capture_output=True).returncode:
        pytest.skip("Docker Compose CLI unavailable")
    shutil.copyfile(SCRIPT.parent / "docker-compose.yml", env_file.with_name("docker-compose.yml"))


@pytest.mark.parametrize("dollars", ["", "$", "$$"])
@pytest.mark.parametrize("file_declares,shell_case", [
    (True, "absent"), (True, "blank"), (True, "conflicting"), (True, "equivalent"), (False, "shell-only"),
])
def test_actual_compose_admin_credential_precedence(
    sandbox: tuple[Path, dict[str, str]], file_declares: bool, shell_case: str, dollars: str,
) -> None:
    env_file, env = sandbox
    calls = Path(env["NEWS43_CALLS"])
    offline_compose(env_file, env, "success")
    for name in ("ADMIN_TOKEN", "JWT_SECRET"):
        file_value, shell_value = f"synthetic-{name}-file{dollars}", f"synthetic-{name}-shell"
        if file_declares:
            with env_file.open("a") as out:
                out.write(f"{name}='{file_value}' # synthetic fixture\n")
        if shell_case != "absent":
            env[name] = {"blank": "", "equivalent": file_value,
                         "conflicting": file_value + "$" if dollars else shell_value}.get(shell_case, shell_value)
        env[f"NEWS43_EXPECT_{name}"] = (file_value if file_declares else shell_value).replace("$", "$$")
    result = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=8)
    assert "synthetic-" not in result.stdout + result.stderr
    if file_declares and shell_case in {"blank", "conflicting"}:
        assert result.returncode != 0
        assert "credential" in result.stderr.lower()
        assert " up " not in calls.read_text()
    else:
        assert result.returncode == 0, result.stderr
        assert calls.with_suffix(".credentials").exists()


def test_actual_compose_parser_error_is_safe_in_pull_path(sandbox: tuple[Path, dict[str, str]]) -> None:
    env_file, env = sandbox
    offline_compose(env_file, env, "real_parser_error")
    env_file.write_text("ADMIN_TOKEN=${NEWS43_UNSET:?FAKE_PRIVATE_SENTINEL}\n")
    result = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=8)
    assert result.returncode != 0
    assert "image pull" in result.stderr
    assert "FAKE_PRIVATE_SENTINEL" not in result.stdout + result.stderr
    assert " up " not in Path(env["NEWS43_CALLS"]).read_text()


@pytest.mark.parametrize("state,expected", [("success", "up_to_date"), ("stale", "failed")])
def test_same_pin_dry_run_verifies_without_deploying(
    sandbox: tuple[Path, dict[str, str]], monkeypatch: pytest.MonkeyPatch,
    changed_pin_updater, state: str, expected: str,
) -> None:
    env_file, env = sandbox
    original = ("IMAGE_TAG=sha-" + "a" * 40 + "\n").encode()
    env_file.write_bytes(original)
    monkeypatch.setenv("NEWS43_CASE", state)
    assert changed_pin_updater(dry_run=True).status == expected
    assert env_file.read_bytes() == original
    calls = Path(env["NEWS43_CALLS"]).read_text().splitlines()
    assert calls
    assert all(any(action in line for action in (" config ", " ps ", "image inspect", "container inspect"))
               for line in calls)
    assert not list(env_file.parent.glob(".news-pin-*"))


def test_direct_updater_sigterm_stops_pin_writer(sandbox: tuple[Path, dict[str, str]]) -> None:
    env_file, env = sandbox
    calls = Path(env["NEWS43_CALLS"])
    original = env_file.read_bytes()
    runner = """
from pathlib import Path
from types import SimpleNamespace
import runpy
import sys
updater = runpy.run_path(sys.argv[1])
app = SimpleNamespace(repo_dir=Path(sys.argv[3]), deploy_timeout_seconds=30)
raise SystemExit(updater["run_news_deploy"](["bash", sys.argv[2]], app, {}))
"""
    with subprocess.Popen(
        [sys.executable, "-c", runner, str(SCRIPT.parent / "deploy/updater/host_updater.py"),
         str(SCRIPT), str(env_file.parent)],
        env={**env, "NEWS43_CASE": "blocked"}, text=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ) as supervisor:
        try:
            wait_for_staged_validation(calls, supervisor)
            supervisor.send_signal(signal.SIGTERM)
            assert supervisor.wait(timeout=8) != 0
        finally:
            calls.with_suffix(".release").touch()
    wait_for_staging_cleanup(env_file.parent)
    assert env_file.read_bytes() == original
