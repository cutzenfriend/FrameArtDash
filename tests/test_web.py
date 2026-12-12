import io
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from frameartdash.auth import Auth
from frameartdash.config import SettingsStore
from frameartdash.service import Service
from frameartdash.web import build_app


@pytest.fixture
async def client(tmp_path):
    store = SettingsStore({"DATA_DIR": str(tmp_path)})
    service = Service(store.load())
    auth = Auth(tmp_path, "s3cret")
    app = build_app(service, store, auth, run_loop=False)
    async with TestClient(TestServer(app)) as c:
        c.auth = auth
        c.store = store
        c.service = service
        yield c


async def login(client):
    resp = await client.post("/login", data={"password": "s3cret"}, allow_redirects=False)
    assert resp.status == 302 and resp.headers["Location"] == "/"


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (800, 450), (10, 120, 200)).save(buf, "JPEG")
    return buf.getvalue()


async def test_requires_login(client):
    resp = await client.get("/", allow_redirects=False)
    assert resp.status == 302 and resp.headers["Location"] == "/login"
    assert (await client.get("/api/status")).status == 401
    resp = await client.post("/login", data={"password": "wrong"}, allow_redirects=False)
    assert resp.headers["Location"] == "/login?error=1"
    assert (await client.get("/healthz")).status in (200, 503)


async def test_settings_roundtrip_hides_secrets(client):
    await login(client)
    resp = await client.put(
        "/api/settings",
        json={
            "values": {
                "TARGET_URL": "http://ha.local:8123/frame-dash/art",
                "HA_TOKEN": "abc",
                "FRAME_HOST": "10.0.0.5",
            }
        },
    )
    assert resp.status == 200, await resp.text()
    data = await (await client.get("/api/settings")).json()
    assert data["values"]["TARGET_URL"] == "http://ha.local:8123/frame-dash/art"
    assert data["values"]["HA_TOKEN"] == ""
    assert data["secrets_set"]["HA_TOKEN"] is True
    assert client.service.settings.frame_host == "10.0.0.5"

    # An empty secret keeps the stored value, clear removes it.
    await client.put("/api/settings", json={"values": {"HA_TOKEN": ""}})
    assert client.store.load().ha_token == "abc"
    await client.put("/api/settings", json={"values": {}, "clear": ["HA_TOKEN"]})
    assert client.store.load().ha_token == ""

    resp = await client.put("/api/settings", json={"values": {"STYLE": "neon"}})
    assert resp.status == 400


async def test_background_upload_select_delete(client):
    await login(client)
    form = {"file": io.BytesIO(_jpeg())}
    resp = await client.post("/api/backgrounds", data=form)
    assert resp.status == 201, await resp.text()
    name = (await resp.json())["name"]
    assert (await client.get(f"/api/backgrounds/{name}?thumb=1")).status == 200

    await client.put("/api/settings", json={"values": {"STYLE": "image", "BG_IMAGE": name}})
    assert client.service.settings.bg_image.endswith(name)
    assert (await client.delete(f"/api/backgrounds/{name}")).status == 409
    await client.put("/api/settings", json={"values": {"STYLE": "blur", "BG_IMAGE": ""}})
    assert (await client.delete(f"/api/backgrounds/{name}")).status == 200

    bad = await client.post("/api/backgrounds", data={"file": io.BytesIO(b"not an image")})
    assert bad.status == 400
    assert (await client.get("/api/backgrounds/../settings.json")).status == 404


async def test_refresh_needs_api_key(client):
    assert (await client.post("/refresh")).status == 401
    resp = await client.post("/refresh", headers={"Authorization": f"Bearer {client.auth.api_key}"})
    assert resp.status == 202


async def test_status_and_history(client):
    await login(client)
    from datetime import datetime

    client.service.history.add(Image.new("RGB", (3840, 2160)), "MY_F0001", datetime(2026, 10, 26, 12, 0))
    status = await (await client.get("/api/status")).json()
    assert status["configured"] is False
    assert status["history"][0]["content_id"] == "MY_F0001"
    assert (await client.get("/api/history/current.jpg")).status == 200
    assert (await client.get("/api/history/" + status["history"][0]["file"])).status == 200
    assert (await client.get("/api/history/state.json")).status == 404
    json.dumps(status)


async def test_preview_endpoint_without_tv(client):
    await login(client)
    assert (await client.get("/api/preview.jpg")).status == 404
    resp = await client.post("/api/preview")
    assert resp.status == 500
    assert "URL" in (await resp.json())["error"]

    png = io.BytesIO()
    Image.new("RGB", (480, 270), (30, 30, 30)).save(png, "PNG")

    async def renderer(_settings):
        return png.getvalue()

    client.service.renderer = renderer
    await client.put("/api/settings", json={"values": {"TARGET_URL": "http://example.test/"}})
    resp = await client.post("/api/preview")
    assert resp.status == 200, await resp.text()
    status = await (await client.get("/api/status")).json()
    assert status["preview"]["size_kb"] > 0
    assert (await client.get("/api/preview.jpg")).content_type == "image/jpeg"
    raw = await client.get("/api/preview.jpg?raw=1")
    assert raw.content_type == "image/png"
    dl = await client.get("/api/preview.jpg?download=1")
    assert "attachment" in dl.headers["Content-Disposition"]


async def test_card_editor_endpoints(client):
    await login(client)
    schema = await (await client.get("/api/cards/schema")).json()
    assert {t["type"] for t in schema["types"]} >= {"clock", "weather", "energy"}
    resp = await client.put(
        "/api/cards", json={"cards": [{"type": "clock", "x": 10, "y": 10, "w": 20, "h": 15}]}
    )
    assert resp.status == 200
    layout = await (await client.get("/api/cards")).json()
    assert layout["cards"][0]["type"] == "clock"
    assert (await client.put("/api/cards", json={"cards": [{"type": "nope"}]})).status == 400
    # Without HA credentials the canvas explains what is missing instead of failing.
    canvas = await client.get("/canvas.html")
    assert canvas.status == 200 and "Home Assistant" in await canvas.text()
    assert (await client.get("/static/mdi.json")).status == 200
    assert (await client.get("/static/../settings.json")).status == 404


async def test_status_shows_only_a_key_hint(client):
    await login(client)
    status = await (await client.get("/api/status")).json()
    key = client.auth.api_key
    assert "api_key" not in status
    assert status["api_key_hint"].endswith(key[-4:])
    assert key not in json.dumps(status)
    assert key[:-4] not in status["api_key_hint"]


async def test_full_key_needs_login_and_is_not_cached(client):
    assert (await client.get("/api/api-key")).status == 401
    await login(client)
    resp = await client.get("/api/api-key")
    assert resp.status == 200
    assert resp.headers["Cache-Control"] == "no-store"
    assert (await resp.json())["api_key"] == client.auth.api_key
    # rotating returns the new key, also uncached, and the old one stops working
    old = client.auth.api_key
    rotated = await client.post("/api/api-key")
    assert rotated.headers["Cache-Control"] == "no-store"
    new = (await rotated.json())["api_key"]
    assert new != old and client.auth.check_api_key(new) and not client.auth.check_api_key(old)


def test_source_url_prefers_the_commit_and_ignores_bad_input(monkeypatch):
    from frameartdash.web import DEFAULT_REPO_URL, source_url

    for var in ("FAD_REPO_URL", "FAD_COMMIT"):
        monkeypatch.delenv(var, raising=False)
    assert source_url() == DEFAULT_REPO_URL

    monkeypatch.setenv("FAD_REPO_URL", "https://github.com/someone/FrameArtDash/")
    assert source_url() == "https://github.com/someone/FrameArtDash"
    monkeypatch.setenv("FAD_COMMIT", "39450e7ab")
    assert source_url() == "https://github.com/someone/FrameArtDash/commit/39450e7ab"

    # not hex: ignored, never put into a link
    monkeypatch.setenv("FAD_COMMIT", "main; <script>")
    assert source_url() == "https://github.com/someone/FrameArtDash"
    # not http(s): falls back to the default repo
    monkeypatch.setenv("FAD_REPO_URL", "javascript:alert(1)")
    monkeypatch.setenv("FAD_COMMIT", "")
    assert source_url() == DEFAULT_REPO_URL


async def test_status_carries_the_source_url(client, monkeypatch):
    monkeypatch.setenv("FAD_REPO_URL", "https://github.com/konetzed/FrameArtDash")
    monkeypatch.setenv("FAD_COMMIT", "e8ebf4e")
    await login(client)
    status = await (await client.get("/api/status")).json()
    assert status["source_url"] == "https://github.com/konetzed/FrameArtDash/commit/e8ebf4e"


def test_generated_password_is_never_logged(tmp_path, caplog):
    import logging

    with caplog.at_level(logging.DEBUG):
        auth = Auth(tmp_path, None)
    assert auth.password not in caplog.text
    assert str(tmp_path / "admin-password.txt") in caplog.text  # tells the user where to look
    assert (tmp_path / "admin-password.txt").read_text().strip() == auth.password


async def test_card_editor_error_page_does_not_echo_the_exception(client, monkeypatch):
    from frameartdash import web as web_mod
    from frameartdash.ha import HAError

    async def boom(*args, **kwargs):
        raise HAError("Home Assistant not reachable: <script>alert(1)</script> http://10.1.2.3:8123")

    monkeypatch.setattr(web_mod.cards_page, "build", boom)
    await login(client)
    await client.put("/api/settings", json={"values": {"HA_URL": "http://ha.local:8123", "HA_TOKEN": "t"}})
    resp = await client.get("/canvas.html")
    body = await resp.text()
    assert resp.status == 200 and "Could not load data from Home Assistant" in body
    assert "<script>" not in body and "10.1.2.3" not in body
