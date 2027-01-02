#!/usr/bin/env python3
"""轻量通用主机拉取更新器（零第三方依赖，仅使用 Python 3 标准库）。

面向无公网 SSH 入口的个人主机（如 NAT 后的 WSL2），按声明式配置统一纳管多个
仓库的 pull-only 自动部署：
- semver-tag：跟踪主分支上的最新语义化 tag（如 fin-trace 的 vX.Y.Z），校验 GHCR
  镜像已通过扫描并发布后解析精确 digest，再调用项目自身 deploy.sh。
- branch-sha：跟踪主分支最新 commit（如 news 的 sha-<commit>），校验所有关联镜像
  在 GHCR 就绪后再调用项目自身 deploy.sh。

支持每日 systemd timer 定时巡检，也支持随时手动触发、单应用更新、dry-run 预检与
.deploy-hold 冻结（紧急回滚后防止定时任务次日自动升级回问题版本）。
"""

from __future__ import annotations

import argparse
import base64
import dataclasses
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import suppress
from pathlib import Path
from typing import Any

DIGEST_RE = re.compile(r"^sha256:[a-f0-9]{64}$")
MANIFEST_ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] [updater] {msg}", flush=True)


def warn(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] [updater] WARN: {msg}", file=sys.stderr, flush=True)


@dataclasses.dataclass(frozen=True)
class AppConfig:
    name: str
    strategy: str
    repo_dir: Path
    env_file: Path
    branch: str
    images: tuple[str, ...]
    deploy_cmd: tuple[str, ...]
    enabled: bool = True
    tag_prefix: str = ""
    require_clean_worktree: bool = True
    reset_hard_before_deploy: bool = False
    deploy_env: dict[str, str] = dataclasses.field(default_factory=dict)
    deploy_timeout_seconds: int = 1800
    hold_file: Path | None = None
    env_tag_key: str = "IMAGE_TAG"
    env_ref_key: str = "IMAGE_REFERENCE"

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AppConfig:
        name = str(raw["name"]).strip()
        strategy = str(raw["strategy"]).strip()
        if strategy not in {"semver-tag", "branch-sha"}:
            raise ValueError(f"应用 {name} 的 strategy 无效：{strategy!r}")

        repo_dir = Path(str(raw["repo_dir"])).expanduser()
        env_file = Path(str(raw.get("env_file") or (repo_dir / ".env"))).expanduser()
        branch = str(raw.get("branch") or "main").strip()
        images_raw = raw.get("images")
        if not isinstance(images_raw, list) or not images_raw:
            raise ValueError(f"应用 {name} 必须配置非空 images 列表")
        images = tuple(str(x).strip().lstrip("/") for x in images_raw if str(x).strip())
        if not images:
            raise ValueError(f"应用 {name} 的 images 列表不能为空")

        deploy_cmd_raw = raw.get("deploy_cmd")
        if not isinstance(deploy_cmd_raw, list) or not deploy_cmd_raw:
            raise ValueError(f"应用 {name} 必须配置非空 deploy_cmd 列表")
        deploy_cmd = tuple(str(x) for x in deploy_cmd_raw)

        default_prefix = "v" if strategy == "semver-tag" else "sha-"
        tag_prefix = str(raw.get("tag_prefix", default_prefix))

        raw_hold = raw.get("hold_file")
        if raw_hold is None:
            hold_file: Path | None = repo_dir / ".deploy-hold"
        elif str(raw_hold).strip() == "":
            hold_file = None
        else:
            hold_file = Path(str(raw_hold)).expanduser()

        deploy_env_raw = raw.get("deploy_env") or {}
        if not isinstance(deploy_env_raw, dict):
            raise ValueError(f"应用 {name} 的 deploy_env 必须是对象")
        deploy_env = {str(k): str(v) for k, v in deploy_env_raw.items()}

        return cls(
            name=name,
            strategy=strategy,
            repo_dir=repo_dir,
            env_file=env_file,
            branch=branch,
            images=images,
            deploy_cmd=deploy_cmd,
            enabled=bool(raw.get("enabled", True)),
            tag_prefix=tag_prefix,
            require_clean_worktree=bool(
                raw.get("require_clean_worktree", strategy == "semver-tag")
            ),
            reset_hard_before_deploy=bool(raw.get("reset_hard_before_deploy", False)),
            deploy_env=deploy_env,
            deploy_timeout_seconds=int(raw.get("deploy_timeout_seconds", 1800)),
            hold_file=hold_file,
            env_tag_key=str(raw.get("env_tag_key", "IMAGE_TAG")),
            env_ref_key=str(raw.get("env_ref_key", "IMAGE_REFERENCE")),
        )


@dataclasses.dataclass(frozen=True)
class UpdaterConfig:
    lock_file: Path
    registry: str
    registry_scheme: str
    registry_timeout_seconds: int
    registry_retries: int
    apps: tuple[AppConfig, ...]

    @classmethod
    def from_file(cls, path: Path) -> UpdaterConfig:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("配置文件根节点必须是 JSON 对象")
        apps_raw = data.get("apps")
        if not isinstance(apps_raw, list):
            raise ValueError("配置文件必须包含 apps 数组")
        apps = tuple(AppConfig.from_dict(item) for item in apps_raw)
        return cls(
            lock_file=Path(str(data.get("lock_file", "/tmp/host-auto-updater.lock"))).expanduser(),
            registry=str(data.get("registry", "ghcr.io")).strip().rstrip("/"),
            registry_scheme=str(data.get("registry_scheme", "https")).strip(),
            registry_timeout_seconds=int(data.get("registry_timeout_seconds", 30)),
            registry_retries=max(1, int(data.get("registry_retries", 3))),
            apps=apps,
        )


@dataclasses.dataclass(frozen=True)
class AppResult:
    name: str
    status: str  # updated | up_to_date | skipped | dry_run | failed
    detail: str


class RegistryClient:
    """轻量 OCI/Docker Registry v2 客户端（仅做 manifest HEAD 探测与 digest 解析）。"""

    def __init__(
        self,
        registry: str = "ghcr.io",
        scheme: str = "https",
        timeout: int = 30,
        retries: int = 3,
        docker_config_path: Path | None = None,
    ) -> None:
        self.registry = registry.rstrip("/")
        self.scheme = scheme
        self.timeout = timeout
        self.retries = max(1, retries)
        self.docker_config_path = docker_config_path or (Path.home() / ".docker" / "config.json")
        self._basic_auth = self._load_basic_auth()

    def _load_basic_auth(self) -> str | None:
        token = os.environ.get("GHCR_TOKEN", "").strip()
        if token and self.registry == "ghcr.io":
            user = os.environ.get("GHCR_USER", "token").strip() or "token"
            encoded = base64.b64encode(f"{user}:{token}".encode("utf-8")).decode("ascii")
            return f"Basic {encoded}"

        if not self.docker_config_path.is_file():
            return None
        try:
            cfg = json.loads(self.docker_config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        auths = cfg.get("auths")
        if not isinstance(auths, dict):
            return None
        for key in (self.registry, f"{self.scheme}://{self.registry}"):
            entry = auths.get(key)
            if isinstance(entry, dict) and isinstance(entry.get("auth"), str) and entry["auth"].strip():
                return f"Basic {entry['auth'].strip()}"
        return None

    def _request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        req = urllib.request.Request(url, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                body = resp.read() if method != "HEAD" else b""
                return int(resp.status), resp_headers, body
        except urllib.error.HTTPError as exc:
            resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
            return int(exc.code), resp_headers, b""

    def _fetch_bearer_token(self, challenge: str, image: str) -> str | None:
        if not challenge.lower().startswith("bearer "):
            return None
        params: dict[str, str] = {}
        for match in re.finditer(r'([a-zA-Z0-9_-]+)="([^"]*)"', challenge):
            params[match.group(1)] = match.group(2)
        realm = params.get("realm")
        if not realm:
            return None
        query: dict[str, str] = {}
        if params.get("service"):
            query["service"] = params["service"]
        query["scope"] = params.get("scope") or f"repository:{image}:pull"
        sep = "&" if "?" in realm else "?"
        token_url = f"{realm}{sep}{urllib.parse.urlencode(query)}"
        headers: dict[str, str] = {}
        if self._basic_auth:
            headers["Authorization"] = self._basic_auth
        status, _, body = self._request("GET", token_url, headers=headers)
        if status != 200:
            raise RuntimeError(f"获取 registry token 失败（HTTP {status}）：{token_url}")
        payload = json.loads(body.decode("utf-8"))
        token = payload.get("token") or payload.get("access_token")
        return str(token) if token else None

    def get_manifest_digest(self, image: str, tag: str) -> str | None:
        """返回镜像 manifest 的 sha256 digest；若镜像尚未发布（404）返回 None。"""
        url = f"{self.scheme}://{self.registry}/v2/{image}/manifests/{tag}"
        last_err: Exception | None = None

        for attempt in range(1, self.retries + 1):
            try:
                headers = {"Accept": MANIFEST_ACCEPT}
                status, resp_headers, _ = self._request("HEAD", url, headers=headers)

                if status == 401 and "www-authenticate" in resp_headers:
                    token = self._fetch_bearer_token(resp_headers["www-authenticate"], image)
                    if token:
                        headers["Authorization"] = f"Bearer {token}"
                        status, resp_headers, _ = self._request("HEAD", url, headers=headers)

                if status == 200:
                    digest = resp_headers.get("docker-content-digest", "").strip()
                    if not DIGEST_RE.match(digest):
                        raise RuntimeError(
                            f"registry 返回了无效的 Docker-Content-Digest：{digest!r}（{image}:{tag}）"
                        )
                    return digest
                if status == 404:
                    return None
                raise RuntimeError(f"查询 {image}:{tag} manifest 返回 HTTP {status}")
            except (urllib.error.URLError, TimeoutError, RuntimeError) as exc:
                last_err = exc
                if attempt < self.retries:
                    delay = min(15, 3 * attempt)
                    warn(f"查询 {image}:{tag} 第 {attempt} 次失败（{exc}），{delay}s 后重试")
                    time.sleep(delay)

        assert last_err is not None
        raise last_err


def run_cmd(
    cmd: list[str] | tuple[str, ...],
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: int = 300,
    capture_output: bool = True,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        list(cmd),
        cwd=str(cwd),
        env=merged_env,
        timeout=timeout,
        text=True,
        capture_output=capture_output,
        check=False,
    )


def git_out(repo_dir: Path, *args: str) -> str:
    res = run_cmd(["git", *args], cwd=repo_dir, timeout=180, capture_output=True)
    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip()
        raise RuntimeError(f"git {' '.join(args)} 失败（exit {res.returncode}）：{err}")
    return res.stdout.strip()


def read_env_values(env_file: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_file.is_file():
        return values
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        values[key.strip()] = val.strip().strip('"').strip("'")
    return values


def extract_digest_from_reference(ref: str) -> str | None:
    if "@" not in ref:
        return None
    digest = ref.rsplit("@", 1)[1].strip()
    return digest if DIGEST_RE.match(digest) else None


def parse_semver_tag(tag: str, prefix: str) -> tuple[int, int, int] | None:
    pattern = rf"^{re.escape(prefix)}(\d+)\.(\d+)\.(\d+)$"
    match = re.match(pattern, tag)
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def render_template(template: str, variables: dict[str, str]) -> str:
    rendered = template
    for key, val in variables.items():
        rendered = rendered.replace("{" + key + "}", val)
    return rendered


def sync_repo_before_deploy(app: AppConfig) -> None:
    """在执行项目 deploy.sh 前先同步最新脚本，避免 bash 读取到旧版脚本内容。"""
    if app.reset_hard_before_deploy:
        git_out(app.repo_dir, "checkout", app.branch)
        git_out(app.repo_dir, "reset", "--hard", f"origin/{app.branch}")
        git_out(app.repo_dir, "clean", "-fd")
        return

    current_branch = git_out(app.repo_dir, "rev-parse", "--abbrev-ref", "HEAD")
    if current_branch != app.branch:
        git_out(app.repo_dir, "checkout", app.branch)
    git_out(app.repo_dir, "pull", "--ff-only", "origin", app.branch)


def run_news_deploy(cmd: list[str], app: AppConfig, env: dict[str, str]) -> int:
    """Supervise the News deploy and its pin writer as one cancellation group."""
    terminated = False
    group: int | None = None
    forwarded = False

    def request_termination(_signum: int, _frame: object) -> None:
        nonlocal terminated, forwarded
        terminated = True
        if group is not None and not forwarded:
            forwarded = True
            with suppress(ProcessLookupError):
                os.killpg(group, signal.SIGTERM)

    # Install before spawning so SIGTERM during startup is observed too.
    # Python only permits signal handlers in the main thread (the CLI path).
    previous = None
    if threading.current_thread() is threading.main_thread():
        previous = signal.signal(signal.SIGTERM, request_termination)
    try:
        with subprocess.Popen(cmd, cwd=app.repo_dir, env=os.environ | env, start_new_session=True) as process:
            group = process.pid
            deadline = time.monotonic() + app.deploy_timeout_seconds
            try:
                while not terminated:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(cmd, app.deploy_timeout_seconds)
                    try:
                        code = process.wait(timeout=min(remaining, 0.25))
                    except subprocess.TimeoutExpired:
                        continue
                    if not terminated:
                        return code
                raise SystemExit(128 + signal.SIGTERM)
            except (subprocess.TimeoutExpired, KeyboardInterrupt, SystemExit) as exc:
                if not forwarded:
                    forwarded = True
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                if not isinstance(exc, subprocess.TimeoutExpired):
                    raise
                raise RuntimeError("News deployment timed out. Inspect running roles and the persisted pin.") from None
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)

def invoke_deploy(
    app: AppConfig, variables: dict[str, str], extra_env: dict[str, str] | None = None,
) -> None:
    cmd = [render_template(part, variables) for part in app.deploy_cmd]
    if extra_env is None:
        extra_env = {k: render_template(v, variables) for k, v in app.deploy_env.items()}
    log(f"[{app.name}] 执行部署命令：{' '.join(cmd)}")
    if app.name == "news" and app.strategy == "branch-sha":
        returncode = run_news_deploy(cmd, app, extra_env)
    else:
        returncode = run_cmd(
            cmd,
            cwd=app.repo_dir,
            env=extra_env,
            timeout=app.deploy_timeout_seconds,
            capture_output=False,
        ).returncode
    if returncode != 0:
        raise RuntimeError(f"部署命令退出码 {returncode}")


def update_semver_tag_app(
    app: AppConfig,
    registry: RegistryClient,
    dry_run: bool,
    force: bool,
) -> AppResult:
    if app.require_clean_worktree:
        dirty = git_out(app.repo_dir, "status", "--porcelain", "--untracked-files=no")
        if dirty:
            return AppResult(app.name, "failed", f"git 工作区不干净，已拒绝更新：\n{dirty}")

    git_out(app.repo_dir, "fetch", "--tags", "--force", "origin")
    git_out(app.repo_dir, "fetch", "origin", app.branch)

    merged_tags_raw = git_out(app.repo_dir, "tag", "--merged", f"origin/{app.branch}")
    candidates: list[tuple[tuple[int, int, int], str]] = []
    for line in merged_tags_raw.splitlines():
        tag = line.strip()
        parsed = parse_semver_tag(tag, app.tag_prefix)
        if parsed is not None:
            candidates.append((parsed, tag))

    if not candidates:
        return AppResult(app.name, "skipped", f"origin/{app.branch} 上未找到匹配 {app.tag_prefix}X.Y.Z 的 tag")

    candidates.sort(key=lambda item: item[0], reverse=True)

    env_vals = read_env_values(app.env_file)
    current_tag = env_vals.get(app.env_tag_key, "")
    current_semver = parse_semver_tag(current_tag, app.tag_prefix)
    current_digest = extract_digest_from_reference(env_vals.get(app.env_ref_key, ""))

    selected_tag: str | None = None
    selected_digest: str | None = None
    unpublished: list[str] = []

    for semver, tag in candidates:
        # 默认不自动降级（人工回滚后如需保持，请创建 .deploy-hold）
        if not force and current_semver is not None and semver < current_semver:
            break

        digests: list[str] = []
        missing = False
        for image in app.images:
            digest = registry.get_manifest_digest(image, tag)
            if digest is None:
                missing = True
                break
            digests.append(digest)

        if missing:
            unpublished.append(tag)
            log(f"[{app.name}] 跳过尚未发布到镜像仓库的 tag：{tag}（CI 可能仍在构建或被安全扫描阻断）")
            continue

        selected_tag = tag
        selected_digest = digests[0]
        break

    if selected_tag is None or selected_digest is None:
        if unpublished:
            return AppResult(
                app.name,
                "skipped",
                f"最新 tag 镜像尚未就绪（已跳过：{', '.join(unpublished)}），当前保持 {current_tag or '<none>'}",
            )
        return AppResult(app.name, "up_to_date", f"已是最新版本 {current_tag}")

    if (
        not force
        and current_tag == selected_tag
        and (current_digest is None or current_digest == selected_digest)
    ):
        return AppResult(app.name, "up_to_date", f"已是最新版本 {selected_tag}（{selected_digest[:19]}...）")

    if dry_run:
        return AppResult(
            app.name,
            "dry_run",
            f"将从 {current_tag or '<none>'} 升级到 {selected_tag}（{selected_digest}）",
        )

    sync_repo_before_deploy(app)
    invoke_deploy(
        app,
        {
            "tag": selected_tag,
            "digest": selected_digest,
            "branch": app.branch,
        },
    )
    return AppResult(app.name, "updated", f"{current_tag or '<none>'} -> {selected_tag}（{selected_digest[:19]}...）")


def news_release_env(app: AppConfig, variables: dict[str, str]) -> dict[str, str]:
    """Keep the checked release, repo and selected env file consistent with deploy."""
    env = {key: render_template(value, variables) for key, value in app.deploy_env.items()}
    repo = app.repo_dir.absolute()
    selected = app.env_file.absolute()
    for key, expected in (("REPO_DIR", repo), ("ENV_FILE", selected)):
        if key in env and repo / env[key] != expected:
            raise ValueError(f"News deployment {key} conflicts with updater configuration.")
        env[key] = str(expected)
    tag = variables["tag"]
    if "IMAGE_TAG" in env and env["IMAGE_TAG"] != tag:
        raise ValueError("News deployment IMAGE_TAG conflicts with the requested release.")
    env["IMAGE_TAG"] = tag
    env["NEWS_DEPLOY_ENV_DIR"] = str(selected.parent)
    return env


def verify_news_release(app: AppConfig, env: dict[str, str]) -> bool:
    result = run_cmd(
        ["bash", "deploy/verify-release.sh", "--persisted", env["IMAGE_TAG"], env["REPO_DIR"], env["ENV_FILE"]],
        cwd=app.repo_dir, env=env, timeout=90,
    )
    return result.returncode == 0


def update_branch_sha_app(
    app: AppConfig,
    registry: RegistryClient,
    dry_run: bool,
    force: bool,
) -> AppResult:
    if app.require_clean_worktree and not app.reset_hard_before_deploy:
        dirty = git_out(app.repo_dir, "status", "--porcelain", "--untracked-files=no")
        if dirty:
            return AppResult(app.name, "failed", f"git 工作区不干净，已拒绝更新：\n{dirty}")

    git_out(app.repo_dir, "fetch", "origin", app.branch)
    target_sha = git_out(app.repo_dir, "rev-parse", f"origin/{app.branch}")
    target_tag = f"{app.tag_prefix}{target_sha}"

    env_vals = read_env_values(app.env_file)
    current_tag = env_vals.get(app.env_tag_key, "")

    if not force and current_tag == target_tag:
        if app.name == "news":
            env = news_release_env(app, {"tag": target_tag, "sha": target_sha, "branch": app.branch})
            if not verify_news_release(app, env):
                return AppResult(app.name, "failed", "News Admin/MCP readiness or persisted pin verification failed.")
            return AppResult(app.name, "up_to_date", f"Verified running Admin and MCP at {target_tag}")
        return AppResult(app.name, "up_to_date", f"已是最新提交 {target_tag[:16]}")

    digests: dict[str, str] = {}
    missing_images: list[str] = []
    for image in app.images:
        digest = registry.get_manifest_digest(image, target_tag)
        if digest is None:
            missing_images.append(f"{image}:{target_tag}")
        else:
            digests[image] = digest

    if missing_images:
        return AppResult(
            app.name,
            "skipped",
            f"目标提交镜像尚未就绪（缺少 {', '.join(missing_images)}），当前保持 {current_tag or '<none>'}",
        )

    primary_digest = digests[app.images[0]]
    if dry_run:
        return AppResult(
            app.name,
            "dry_run",
            f"将从 {current_tag or '<none>'} 更新到 {target_tag}（{primary_digest}）",
        )

    variables = {"tag": target_tag, "sha": target_sha, "digest": primary_digest, "branch": app.branch}
    env = news_release_env(app, variables) if app.name == "news" else None
    sync_repo_before_deploy(app)
    invoke_deploy(app, variables, env)
    if env is not None and not verify_news_release(app, env):
        return AppResult(app.name, "failed", "News deploy exited successfully, but the requested pin or running roles could not be verified.")
    return AppResult(app.name, "updated", f"{current_tag or '<none>'} -> {target_tag[:16]}")


def process_app(
    app: AppConfig,
    registry: RegistryClient,
    dry_run: bool,
    force: bool,
) -> AppResult:
    if not app.enabled:
        return AppResult(app.name, "skipped", "配置已禁用（enabled=false）")
    if app.hold_file is not None and app.hold_file.exists():
        return AppResult(app.name, "skipped", f"检测到冻结标记 {app.hold_file}，跳过自动更新")
    if not app.repo_dir.is_dir():
        return AppResult(app.name, "failed", f"仓库目录不存在：{app.repo_dir}")

    try:
        if app.strategy == "semver-tag":
            return update_semver_tag_app(app, registry, dry_run=dry_run, force=force)
        return update_branch_sha_app(app, registry, dry_run=dry_run, force=force)
    except Exception as exc:
        return AppResult(app.name, "failed", str(exc))


def run_updater(
    config: UpdaterConfig,
    only_apps: set[str] | None = None,
    dry_run: bool = False,
    force: bool = False,
) -> list[AppResult]:
    config.lock_file.parent.mkdir(parents=True, exist_ok=True)
    with config.lock_file.open("a+", encoding="utf-8") as lock_fh:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log(f"已有另一个更新实例持有锁 {config.lock_file}，本次跳过")
            return []

        registry = RegistryClient(
            registry=config.registry,
            scheme=config.registry_scheme,
            timeout=config.registry_timeout_seconds,
            retries=config.registry_retries,
        )

        selected = [
            app for app in config.apps if only_apps is None or app.name in only_apps
        ]
        if only_apps:
            known = {app.name for app in config.apps}
            unknown = sorted(only_apps - known)
            if unknown:
                raise ValueError(f"配置中未找到指定应用：{', '.join(unknown)}")

        results: list[AppResult] = []
        for app in selected:
            log(f"--- 检查应用：{app.name}（strategy={app.strategy}）---")
            result = process_app(app, registry, dry_run=dry_run, force=force)
            log(f"[{result.name}] {result.status}: {result.detail}")
            results.append(result)
        return results


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="轻量通用主机拉取更新器（支持 semver-tag 与 branch-sha 策略）",
    )
    parser.add_argument(
        "--config",
        required=True,
        help="应用清单 JSON 文件路径（参考 apps.example.json）",
    )
    parser.add_argument(
        "--app",
        action="append",
        dest="apps",
        help="只检查/更新指定名称的应用（可重复传入）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只检查是否有新版本，不拉取镜像也不重启服务",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="即使当前版本与目标一致也强制重新部署",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config = UpdaterConfig.from_file(Path(args.config).expanduser())
    only_apps = set(args.apps) if args.apps else None
    results = run_updater(config, only_apps=only_apps, dry_run=args.dry_run, force=args.force)

    failed = [r for r in results if r.status == "failed"]
    log(
        "巡检汇总："
        + ", ".join(f"{r.name}={r.status}" for r in results)
        if results
        else "巡检汇总：无执行项"
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
