"""v0.16.1 — the embedding server inside the brain image (BRAIN_EMBED_URL=builtin)."""
import hashlib
import threading
import time

import pytest

from brain import embed


def test_settings_builtin(monkeypatch):
    monkeypatch.setenv("BRAIN_EMBED_URL", "builtin")
    monkeypatch.delenv("BRAIN_EMBED_MODEL", raising=False)
    assert embed.settings() == (f"http://127.0.0.1:{embed.BUILTIN_PORT}/v1", "qwen3-embedding:0.6b")
    monkeypatch.setenv("BRAIN_EMBED_URL", "http://ollama:11434/v1/")
    monkeypatch.setenv("BRAIN_EMBED_MODEL", "qwen3-embedding:0.6b")
    assert embed.settings() == ("http://ollama:11434/v1", "qwen3-embedding:0.6b")


def test_command_binds_localhost_only(tmp_path):
    cmd = embed.BuiltinServer(tmp_path, threads=3).command()
    assert cmd[cmd.index("--host") + 1] == "127.0.0.1" and cmd[cmd.index("--threads") + 1] == "3"
    assert "--embedding" in cmd and cmd[cmd.index("--pooling") + 1] == "last"


def test_download_checked_against_sha256(tmp_path, monkeypatch):
    src = tmp_path / "model.gguf"
    src.write_bytes(b"GGUF" + b"x" * 5000)
    good = hashlib.sha256(src.read_bytes()).hexdigest()
    monkeypatch.setitem(embed.BUILTIN, "url", src.as_uri())
    monkeypatch.setitem(embed.BUILTIN, "sha256", "0" * 64)
    srv = embed.BuiltinServer(tmp_path / "data")
    with pytest.raises(RuntimeError, match="SHA-256"):
        srv.ensure_model()
    assert not srv.path.exists() and not srv.path.with_suffix(".part").exists()
    monkeypatch.setitem(embed.BUILTIN, "sha256", good)
    srv.ensure_model()
    assert srv.path.read_bytes() == src.read_bytes()


def test_crashing_server_is_retried_and_reported(tmp_path, monkeypatch):
    fake = tmp_path / "llama-server"
    fake.write_text("#!/bin/sh\necho 'error: model is broken' >&2\nexit 3\n")
    fake.chmod(0o755)
    monkeypatch.setattr(embed, "LLAMA_SERVER", fake)
    srv = embed.BuiltinServer(tmp_path)
    srv.path.parent.mkdir(parents=True)
    srv.path.write_bytes(b"GGUF")
    stop = threading.Event()
    t = threading.Thread(target=srv.run, args=(stop,), daemon=True)
    t.start()
    for _ in range(100):
        if srv.status["restarts"]:
            break
        time.sleep(0.05)
    stop.set()
    t.join(5)
    assert srv.status["state"] == "retrying" and "exited (3)" in srv.status["last_error"]
    assert "model is broken" in srv.status["last_error"]
