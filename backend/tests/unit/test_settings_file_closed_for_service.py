"""The service account cannot open the settings file; systemd hands over its values."""
import importlib.util
import os

import pytest

from app.core import config, dotenv_compat, voice_config


@pytest.fixture
def closed_file(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("CLOSED_FILE_PROBE=from-file\n", encoding="utf-8")
    real_open, real_access = open, os.access

    def refused(file, *args, **kwargs):
        if str(file).endswith(".env"):
            raise PermissionError(13, "Permission denied", str(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", refused)
    monkeypatch.setattr("io.open", refused)
    monkeypatch.setattr(os, "access", lambda p, mode, **kw: not str(p).endswith(".env") and real_access(p, mode, **kw))
    monkeypatch.delenv("CLOSED_FILE_PROBE", raising=False)
    return path


@pytest.mark.parametrize("package", ["python-dotenv", "fallback"])
def test_a_closed_settings_file_is_not_an_error(closed_file, monkeypatch, package):
    if package == "fallback":
        monkeypatch.setattr(dotenv_compat, "_load_dotenv", None)
    assert dotenv_compat.load_dotenv(dotenv_path=closed_file) is False
    assert "CLOSED_FILE_PROBE" not in os.environ


def _private_copy(module):
    """The module's code run again under another name; the shared one is untouched."""
    spec = importlib.util.spec_from_file_location(module.__name__ + "_closed_file_copy", module.__file__)
    copy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(copy)
    return copy


def test_settings_use_the_environment_when_the_file_is_closed(closed_file, monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("API_PREFIX", "/from-environment")
    settings = _private_copy(config).Settings
    assert settings.model_config["env_file"] is None
    assert settings().api_prefix == "/from-environment"
    assert _private_copy(voice_config).VoicePipelineConfig.model_config["env_file"] is None


def test_a_readable_file_is_still_read(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("OPEN_FILE_PROBE=from-file\n", encoding="utf-8")
    monkeypatch.setenv("OPEN_FILE_PROBE", "")
    monkeypatch.delenv("OPEN_FILE_PROBE")
    assert dotenv_compat.env_file_if_readable(path) == str(path)
    assert dotenv_compat.load_dotenv(dotenv_path=path) is True
    assert os.environ["OPEN_FILE_PROBE"] == "from-file"
