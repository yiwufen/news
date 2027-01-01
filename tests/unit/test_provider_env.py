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
