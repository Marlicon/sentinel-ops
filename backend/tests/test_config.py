from __future__ import annotations

from app import config


def test_disable_dotenv_uses_only_process_environment(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("SENTINEL_LLM_API_KEY=file-value\n", encoding="utf-8")
    monkeypatch.setattr(config, "ENV_FILE", env_file)
    monkeypatch.setenv("SENTINEL_DISABLE_DOTENV", "1")
    monkeypatch.delenv("SENTINEL_LLM_API_KEY", raising=False)

    assert config._load_settings().llm_api_key == ""

    monkeypatch.setenv("SENTINEL_LLM_API_KEY", "process-value")
    assert config._load_settings().llm_api_key == "process-value"
