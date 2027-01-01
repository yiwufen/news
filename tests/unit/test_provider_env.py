import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from src.retrieval.embedding import OpenAICompatEmbedding
from src.retrieval.reranker import SiliconFlowReranker, try_create_reranker


@pytest.mark.parametrize("factory,role,legacy", [
    (OpenAICompatEmbedding, "EMBEDDING", "OPENAI_EMBEDDING"),
    (SiliconFlowReranker, "RERANK", "SILICONFLOW"),
])
@pytest.mark.parametrize("new,old", [
    ("new", None), (None, "old"), ("same", "same"), ("new", "old"),
    (" ", "old"), ("new", ""), (None, None), ("", ""),
])
def test_provider_resolution(monkeypatch, caplog, factory, role, legacy, new, old):
    monkeypatch.delenv("KNOWLEDGE_RERANK_DISABLED", raising=False)
    for key in ("RERANK_API_KEY", "EMBEDDING_API_KEY", "SILICONFLOW_API_KEY",
                "OPENAI_EMBEDDING_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(key, "other-role")
    for prefix, value in [(role, new), (legacy, old)]:
        for suffix in ("API_KEY", "BASE_URL", "MODEL"):
            name = f"{prefix}_{suffix}"
            if name == "SILICONFLOW_MODEL":
                name = "SILICONFLOW_RERANK_MODEL"
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, f"sentinel-{value}" if value.strip() else value)
    selected = (new or "").strip() or old
    if not selected:
        with pytest.raises(ValueError):
            factory()
        if role == "RERANK":
            assert try_create_reranker() is None
        return
    provider = factory() if role == "EMBEDDING" else try_create_reranker()
    assert provider is not None
    assert provider._api_key == provider._model == provider._base_url == f"sentinel-{selected}"
    assert ("conflict" in caplog.text.lower()) == (new == "new" and old == "old")
    assert "sentinel-" not in caplog.text


@pytest.mark.parametrize("custom", [True, False])
def test_compose_uses_one_selected_file(tmp_path, custom):
    if not shutil.which("docker") or subprocess.run(
            ["docker", "compose", "version"], capture_output=True).returncode:
        pytest.skip("Docker Compose not installed")
    compose = Path("docker-compose.yml").resolve()
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "KNOWLEDGE_DIR": str(tmp_path),
           "ADMIN_TOKEN": "", "JWT_SECRET": ""}
    for filename, tag in [(".env", "default"), ("staging.env", "selected")]:
        (tmp_path / filename).write_text(
            f"ADMIN_TOKEN=fake-{tag}\nJWT_SECRET=fake-{tag}\nEMBEDDING_API_KEY=fake-{tag}\nIMAGE_TAG={tag}\n")
    chosen = tmp_path / ("staging.env" if custom else ".env")
    if custom:
        env["ENV_FILE"] = str(chosen)
    args = ["docker", "compose", "-f", str(compose), "--env-file", str(chosen), "config", "--format", "json"]
    data = json.loads(subprocess.check_output(args, cwd=tmp_path, env=env))["services"]
    expected = "selected" if custom else "default"
    for service in ("mcp", "admin"):
        assert data[service]["image"].endswith(":" + expected)
        for key in ("ADMIN_TOKEN", "JWT_SECRET", "EMBEDDING_API_KEY"):
            assert data[service]["environment"][key] == "fake-" + expected


@pytest.mark.parametrize("current,legacy", [
    ("new", None), (None, "old"), ("same", "same"), ("new", "old"),
    (" ", "old"), ("new", ""), (None, None),
])
def test_offline_llm_settings(monkeypatch, tmp_path, caplog, current, legacy):
    from src.llm.config import LLMConfig

    monkeypatch.chdir(tmp_path)
    for prefix, value in [("OFFLINE_LLM", current), ("ANTHROPIC", legacy)]:
        for suffix in ("API_KEY", "BASE_URL" if prefix == "OFFLINE_LLM" else "API_BASE_URL"):
            name = f"{prefix}_{suffix}"
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, "sentinel-" + value if value.strip() else value)
    monkeypatch.setenv("OFFLINE_LLM_MODEL", "offline")
    monkeypatch.setenv("ANTHROPIC_MODEL", "default")
    monkeypatch.setenv("EMBEDDING_API_KEY", "wrong")
    config = LLMConfig()
    selected = (current or "").strip() or legacy
    assert config.api_key == ("sentinel-" + selected if selected else "")
    assert config.base_url == ("sentinel-" + selected if selected else None)
    assert config.get_offline_model() == "offline"
    assert ("conflict" in caplog.text.lower()) == (current == "new" and legacy == "old")
    assert "sentinel-" not in caplog.text


@pytest.mark.parametrize("role,old,old_url", [
    ("EMBEDDING", "OPENAI_EMBEDDING", "OPENAI_EMBEDDING_BASE_URL"),
    ("RERANK", "SILICONFLOW", "SILICONFLOW_BASE_URL"),
    ("OFFLINE_LLM", "ANTHROPIC", "ANTHROPIC_API_BASE_URL"),
])
@pytest.mark.parametrize("migration", ["url_only", "key_only", "complete", "equivalent", "model_only"])
def test_role_request_destination(monkeypatch, tmp_path, caplog, role, old, old_url, migration):
    import httpx
    from src.llm import client
    from src.llm.config import LLMConfig

    monkeypatch.chdir(tmp_path)
    legacy = "https://legacy.invalid/v1"
    selected = "https://selected.invalid/v1"
    monkeypatch.setenv(old + "_API_KEY", "fake-legacy")
    monkeypatch.setenv(old_url, legacy)
    monkeypatch.setenv(role + "_MODEL", "  fake-model  ")
    monkeypatch.setenv(role + "_API_KEY", "fake-current" if migration in ("complete", "key_only") else " ")
    url = selected if migration in ("complete", "url_only") else legacy + "/" if migration == "equivalent" else " "
    monkeypatch.setenv(role + "_BASE_URL", url)
    seen = []

    def transport(request):
        seen.append(request)
        return httpx.Response(200, json={"id": "mock", "type": "message", "role": "assistant",
                                         "content": [], "model": "fake-model", "usage": {},
                                         "data": [{"index": 0, "embedding": [1]}], "results": []})

    with httpx.Client(transport=httpx.MockTransport(transport)) as mock:
        monkeypatch.setattr(httpx, "post", mock.post)
        monkeypatch.setattr(client, "get_llm_config", LLMConfig)
        sdk = client.Anthropic
        monkeypatch.setattr(client, "Anthropic", lambda **kw: sdk(http_client=mock, **kw))

        def invoke():
            if role == "EMBEDDING":
                OpenAICompatEmbedding().embed(["test"])
            elif role == "RERANK":
                SiliconFlowReranker().rerank("test", ["test"])
            else:
                llm, model = client.create_offline_llm_client()
                llm.messages.create(model=model, messages=[], max_tokens=1)

        if migration in ("url_only", "key_only"):
            with pytest.raises(ValueError) as error:
                invoke()
            assert not seen
            assert "fake-" not in str(error.value) + caplog.text
            assert ".invalid" not in str(error.value) + caplog.text
        else:
            invoke()
            assert len(seen) == 1
            request = seen[0]
            assert request.url.host == ("selected.invalid" if migration == "complete" else "legacy.invalid")
            key = "fake-current" if migration == "complete" else "fake-legacy"
            if role == "OFFLINE_LLM":
                assert request.headers["x-api-key"] == key
            else:
                assert request.headers["authorization"] == "Bearer " + key
            assert json.loads(request.content)["model"] == "fake-model"


def test_whitespace_llm_overrides_and_rerank_redaction(monkeypatch, tmp_path, caplog):
    import httpx
    from src.llm.config import LLMConfig

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OFFLINE_LLM_MODEL", "  ")
    monkeypatch.setenv("ANTHROPIC_MODEL", " legacy-model ")
    monkeypatch.setenv("OFFLINE_LLM_MAX_TOKENS", "  ")
    monkeypatch.setenv("ANTHROPIC_MAX_TOKENS", "128")
    config = LLMConfig()
    assert config.get_offline_model() == "legacy-model" and config.get_offline_max_tokens() == 128
    monkeypatch.setenv("RERANK_API_KEY", "fake-key")
    monkeypatch.setenv("RERANK_BASE_URL", "https://invalid.example/private-sentinel")
    monkeypatch.setattr("src.retrieval.reranker.time.sleep", lambda _: None)
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(401, text="private-sentinel"))) as mock:
        monkeypatch.setattr(httpx, "post", mock.post)
        with pytest.raises(RuntimeError):
            SiliconFlowReranker().rerank("test", ["test"])
    assert "auth_401" in caplog.text and "private-sentinel" not in caplog.text


@pytest.mark.parametrize("shell,file_value", [
    ("fake-shell", "fake-file"), ("fake-shell", ""), ("", "fake-file"), (None, "fake-file"),
])
def test_admin_shell_precedence(tmp_path, shell, file_value):
    if not shutil.which("docker") or subprocess.run(
            ["docker", "compose", "version"], capture_output=True).returncode:
        pytest.skip("Docker Compose not installed")
    env_file = tmp_path / "staging.env"
    env_file.write_text(f"ADMIN_TOKEN={file_value}\nJWT_SECRET={file_value}\nIMAGE_TAG=synthetic\n")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "ENV_FILE": str(env_file)}
    if shell is not None:
        env.update(ADMIN_TOKEN=shell, JWT_SECRET=shell)
    args = ["docker", "compose", "--env-file", str(env_file), "config", "--format", "json"]
    services = json.loads(subprocess.check_output(args, env=env))["services"]
    for key in ("ADMIN_TOKEN", "JWT_SECRET"):
        assert services["admin"]["environment"][key] == (shell or file_value)
        assert services["mcp"]["environment"].get(key, "") == file_value


@pytest.mark.parametrize("explicit", [True, False])
def test_launchers_select_one_mount_and_image(tmp_path, explicit):
    if not shutil.which("docker") or subprocess.run(
            ["docker", "compose", "version"], capture_output=True).returncode:
        pytest.skip("Docker Compose not installed")
    folder = tmp_path / "configuration"
    folder.mkdir()
    chosen = folder / "staging.env"
    expected = tmp_path / "store" if explicit else folder
    (folder / ".env").write_text("IMAGE_TAG=wrong\n")
    chosen.write_text("IMAGE_TAG=synthetic\nADMIN_TOKEN=fake-file\nJWT_SECRET=fake-file\n"
                      + (f"KNOWLEDGE_DIR={expected}\n" if explicit else ""))
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "ENV_FILE": str(chosen),
           "ADMIN_TOKEN": "   ", "JWT_SECRET": "fake-shell"}
    for unit in ("mcp", "ingestion", "fetch"):
        assert "ExecStart=/bin/bash deploy/compose.sh " in Path(f"deploy/knowledge-{unit}.service").read_text()
    args = ["bash", "deploy/compose.sh", "config", "--format", "json"]
    data = json.loads(subprocess.check_output(args, env=env))["services"]
    for name in ("mcp", "admin"):
        service = data[name]
        assert service["image"].endswith(":synthetic")
        assert service["volumes"][0]["source"] == str(expected / "data")
        assert service["environment"]["ADMIN_TOKEN"] == "fake-file"
        assert service["environment"]["JWT_SECRET"] == ("fake-shell" if name == "admin" else "fake-file")


@pytest.mark.parametrize("kind", ["EMBEDDING", "RERANK", "OFFLINE_LLM"])
def test_changed_endpoint_inheriting_model_warns(monkeypatch, tmp_path, caplog, kind):
    from src.llm.config import LLMConfig

    monkeypatch.chdir(tmp_path)
    old, model, source, factory = {
        "EMBEDDING": ("OPENAI_EMBEDDING", "MODEL", "BASE_URL", OpenAICompatEmbedding),
        "RERANK": ("SILICONFLOW", "RERANK_MODEL", "BASE_URL", SiliconFlowReranker),
        "OFFLINE_LLM": ("ANTHROPIC", "MODEL", "API_BASE_URL", LLMConfig),
    }[kind]
    monkeypatch.setenv(old + "_" + source, "https://fake-old.invalid")
    monkeypatch.setenv(old + "_" + model, "fake-model")
    monkeypatch.setenv(kind + "_MODEL", "   ")
    monkeypatch.setenv(kind + "_BASE_URL", "https://fake-new.invalid")
    monkeypatch.setenv(kind + "_API_KEY", "fake-key")
    factory()
    assert kind + "_MODEL" in caplog.text and "fake-" not in caplog.text


def test_incomplete_embedding_or_ambiguous_optional_reranker(monkeypatch, caplog):
    monkeypatch.setenv("EMBEDDING_API_KEY", "fake-key")
    monkeypatch.setenv("EMBEDDING_BASE_URL", " ")
    monkeypatch.delenv("OPENAI_EMBEDDING_BASE_URL", raising=False)
    with pytest.raises(ValueError, match="EMBEDDING_BASE_URL"):
        OpenAICompatEmbedding()
    monkeypatch.delenv("KNOWLEDGE_RERANK_DISABLED", raising=False)
    monkeypatch.setenv("RERANK_API_KEY", "fake-new")
    monkeypatch.setenv("SILICONFLOW_API_KEY", "fake-old")
    monkeypatch.setenv("SILICONFLOW_BASE_URL", "https://fake-old.invalid")
    monkeypatch.delenv("RERANK_BASE_URL", raising=False)
    assert try_create_reranker() is None
    assert "RERANK_BASE_URL" in caplog.text and "fake-" not in caplog.text


@pytest.mark.parametrize("conflict", ["KNOWLEDGE_DIR", "DATA_DIR", "file_data"])
def test_mount_conflicts_fail_before_deploy_or_compose(tmp_path, conflict):
    chosen = tmp_path / "staging.env"
    chosen.write_text(f"KNOWLEDGE_DIR={tmp_path}/store\nADMIN_TOKEN=fake-secret\n"
                      + ("DATA_DIR=/bad\n" if conflict == "file_data" else ""))
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "ENV_FILE": str(chosen),
           "REPO_DIR": str(Path.cwd())}
    if conflict != "file_data":
        env[conflict] = "/other"
    prefix = Path("deploy.sh").read_text().split("# --- 1. Pull latest code ---")[0]
    for command in (["bash", "-c", prefix], ["bash", "deploy/compose.sh", "config", "--quiet"]):
        result = subprocess.run(command, env=env, capture_output=True, text=True)
        assert result.returncode != 0 and "DIR" in result.stderr
        assert "fake-secret" not in result.stderr + result.stdout
