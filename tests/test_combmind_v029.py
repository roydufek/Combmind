"""v0.29.0 (D-0415 / D-0417): the Combmind look — name in titles and brand, the Seven Cells logo, an installable app (PWA)
whose manifest and icons load without signing in."""
import json

from starlette.testclient import TestClient

from brain.viewer import build_viewer


def test_manifest_icons_public_and_names(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_VIEWER_AUTH", "builtin")
    app = build_viewer(tmp_path, "Alex")
    with TestClient(app) as c:
        m = c.get("/manifest.webmanifest")
        assert m.status_code == 200 and m.headers["content-type"].startswith("application/manifest+json")
        man = json.loads(m.content)
        assert man["name"] == "Combmind" and man["display"] == "standalone" and man["start_url"] == "/console"
        for icon in man["icons"] + [{"src": "/apple-touch-icon.png"}]:
            r = c.get(icon["src"])
            assert r.status_code == 200 and r.content[:8] == b"\x89PNG\r\n\x1a\n"
        assert {i["purpose"] for i in man["icons"]} == {"any", "maskable"}
        setup = c.get("/setup").text
        assert "<title>Set up Combmind</title>" in setup and 'rel="manifest"' in setup and "apple-touch-icon" in setup
        svg = c.get("/favicon.svg").text
        assert "prefers-color-scheme:dark" in svg and 'aria-label="Combmind"' in svg
