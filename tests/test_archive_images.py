import base64
import io
import json

from brain import archive_images as ai
from brain.scrub import scrub

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


def test_scrub():
    s = scrub("token: ghp_" + "a" * 30 + " and password=hunter2xyz and Bearer abcdefghijklmnop1234 "
              "and https://alex:supersecret@host/x and /srv/docker/brain/config/archive/img/ab/some-long-file-name.png")
    assert "ghp_" not in s and "hunter2xyz" not in s and "abcdefghijklmnop1234" not in s and "supersecret" not in s
    assert "/srv/docker/brain/config/archive/img/ab/some-long-file-name.png" in s      # paths survive


def _session(tmp_path):
    root = tmp_path / "projects" / "C--Users-x-Documents-homelab"
    root.mkdir(parents=True)
    img = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(PNG).decode()}}
    lines = [
        {"type": "user", "uuid": "u1", "sessionId": "s1", "timestamp": "t1", "cwd": "c", "message": {"content": [img]}},
        {"type": "user", "uuid": "u2", "sessionId": "s1", "timestamp": "t2", "cwd": "c",
         "message": {"content": [{"type": "tool_result", "content": [img]}]}},
        {"type": "assistant", "uuid": "u3", "message": {"content": "no images here"}},
    ]
    (root / "s1.jsonl").write_text("\n".join(json.dumps(l) for l in lines))
    return tmp_path / "projects"


def test_extract_receive_describe(tmp_path, monkeypatch):
    root = _session(tmp_path)
    buf = io.BytesIO()
    sent, refs = ai.build_tar(root, set(), buf)
    assert (sent, refs) == (1, 2)                                      # one image, deduped; two references
    buf.seek(0)
    data = tmp_path / "data"
    assert "received 1 new images, 2 refs" in ai.receive(buf, data)
    # a second run knows the image → sends no bytes, only refs
    known = {r[0] for r in ai.db(data).execute("SELECT sha FROM images")}
    assert ai.build_tar(root, known, io.BytesIO()) == (0, 2)
    monkeypatch.setattr(ai, "ollama_describe", lambda url, model, raw: "Settings page; key sk-ant-" + "x" * 30)
    assert ai.describe(data, "http://x", "m", log=lambda s: None) == 1
    text = ai.db(data).execute("SELECT text FROM image_descriptions").fetchone()[0]
    assert text.startswith("Settings page") and "sk-ant-" not in text
    assert ai.describe(data, "http://x", "m", log=lambda s: None) == 0  # idempotent


def test_receive_rejects_bad_names(tmp_path):
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w|") as tar:
        for name in ("img/../../evil.png", "img/notasha.png"):
            ti = tarfile.TarInfo(name); ti.size = 3; tar.addfile(ti, io.BytesIO(b"abc"))
    buf.seek(0)
    assert "received 0 new images" in ai.receive(buf, tmp_path / "d")
    assert not (tmp_path / "evil.png").exists()


def test_scrub_quoted_after_secret_word():
    """L-0193: short tokens quoted in prose after a secret word (any length)."""
    s = scrub("the Gotify token `AKabcdefghijkXY` and Forgejo PAT: `glxyz123` and key is 'shortkey99' and see `T-0034`")
    assert "AKabcdefghijkXY" not in s and "glxyz123" not in s and "shortkey99" not in s       # mixed case / letters+digits
    assert s.count("[redacted]") == 3 and "`T-0034`" in s                       # a record id with no secret word survives
    names = "the key `/root/.ssh/id_rsa`, token `GOTIFY_TOKEN`, key `backup-stamp`, key file `id_ed25519.pub`, token `--raw`"
    assert scrub(names) == names                                                 # paths, ENV names, words, flags stay readable
    assert scrub("Forgejo PAT `[hex]`") == "Forgejo PAT `[hex]`"                  # placeholders aren't re-redacted
