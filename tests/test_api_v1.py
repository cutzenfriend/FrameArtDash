"""Keys, the /api/v1 routes, and the protection of stored secrets."""

import asyncio
import io
from datetime import datetime, timedelta

import pytest
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from frameartdash import web as web_mod
from frameartdash.auth import Auth
from frameartdash.backgrounds import Backgrounds, next_change, rotation_period, slot_at
from frameartdash.config import ConfigError, SettingsStore
from frameartdash.keys import KeyStore
from frameartdash.service import Service
from frameartdash.web import build_app


def _picture(color=(10, 120, 200), size=(800, 450), fmt="JPEG") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, fmt)
    return buf.getvalue()


@pytest.fixture
async def client(tmp_path):
    store = SettingsStore({"DATA_DIR": str(tmp_path)})
    rendered = []

    async def card_renderer(settings, layout):
        rendered.append((settings, layout))
        return _picture(size=(1920, 1080), fmt="PNG")

    service = Service(store.load(), card_renderer=card_renderer)
    shown = []

    async def show_now(settings):
        shown.append(settings)
        service.settings = settings

    service.show_now = show_now
    app = build_app(service, store, Auth(tmp_path, "s3cret"), run_loop=False)
    async with TestClient(TestServer(app)) as c:
        c.store, c.service, c.rendered, c.shown = store, service, rendered, shown
        c.keys, c.tmp = app[web_mod.KEYS], tmp_path
        yield c


def bearer(client, scope: str) -> dict:
    _, token = client.keys.create(f"test {scope}", scope)
    return {"Authorization": f"Bearer {token}"}


async def upload(client, headers, name="sea.jpg", **fields) -> dict:
    form = FormData()
    form.add_field("file", _picture(), filename=name, content_type="image/jpeg")
    for key, value in fields.items():
        form.add_field(key, value)
    resp = await client.post("/api/v1/art", data=form, headers=headers)
    assert resp.status == 201, await resp.text()
    return await resp.json()


async def login(client):
    resp = await client.post("/login", data={"password": "s3cret"}, allow_redirects=False)
    assert resp.status == 302


# -- keys ---------------------------------------------------------------------------


def test_key_store_keeps_only_a_hash_and_revokes(tmp_path):
    keys = KeyStore(tmp_path / "keys.json")
    entry, token = keys.create("phone", "art")
    stored = (tmp_path / "keys.json").read_text()
    assert token not in stored and "hash" not in entry
    assert (tmp_path / "keys.json").stat().st_mode & 0o777 == 0o600
    assert KeyStore(tmp_path / "keys.json").check(token)["name"] == "phone"  # survives a restart
    assert keys.check(token + "x") is None and keys.check(None) is None
    assert keys.delete(entry["id"]) and not keys.delete(entry["id"])
    assert keys.check(token) is None
    for bad in (("", "art"), ("x", "admin")):
        with pytest.raises(ValueError):
            keys.create(*bad)


async def test_v1_needs_a_key_or_session(client, monkeypatch):
    async def no_wait(_):
        pass

    monkeypatch.setattr(web_mod.asyncio, "sleep", no_wait)
    assert (await client.get("/api/v1/art")).status == 401
    assert (await client.get("/api/v1/art", headers={"Authorization": "Bearer fad_nope"})).status == 401
    headers = bearer(client, "art")
    token = headers["Authorization"].split()[1]
    assert (await client.get(f"/api/v1/art?key={token}")).status == 401  # never from the URL
    resp = await client.get("/api/v1/info", headers=headers)
    assert (await resp.json())["key"] == {"name": "test art", "scope": "art"}
    client.keys.delete(client.keys.list()[0]["id"])
    assert (await client.get("/api/v1/art", headers=headers)).status == 401


@pytest.mark.parametrize("scope", ["agent", "art"])
async def test_keys_never_reach_the_web_ui_routes(client, scope):
    headers = bearer(client, scope)
    for method, path in [
        ("GET", "/api/settings"),
        ("PUT", "/api/settings"),
        ("GET", "/api/api-key"),
        ("GET", "/api/keys"),
        ("POST", "/api/keys"),
        ("GET", "/api/logs"),
        ("POST", "/api/pair"),
        ("GET", "/api/backgrounds"),
        ("GET", "/api/v1/../settings"),
        ("GET", "/api/v1/%2e%2e/settings"),
    ]:
        resp = await client.request(method, path, headers=headers, json={})
        assert resp.status in (401, 404), (method, path, resp.status)


async def test_art_key_is_limited_to_paintings(client):
    headers = bearer(client, "art")
    for method, path in [
        ("GET", "/api/v1/cards"),
        ("PUT", "/api/v1/cards"),
        ("GET", "/api/v1/entities"),
        ("POST", "/api/v1/preview"),
        ("POST", "/api/v1/refresh"),
        ("GET", "/api/v1/status"),
    ]:
        assert (await client.request(method, path, headers=headers, json={})).status == 403, path


async def test_agent_key_reads_cards_and_status_but_cannot_delete(client):
    headers = bearer(client, "agent")
    assert (await client.get("/api/v1/cards", headers=headers)).status == 200
    assert (await client.get("/api/v1/cards/schema", headers=headers)).status == 200
    status = await (await client.get("/api/v1/status", headers=headers)).json()
    assert "version" in status and "api_key_hint" not in status
    art = await upload(client, headers)
    assert (await client.delete(f"/api/v1/art/{art['id']}", headers=headers)).status == 403
    bad = await client.put("/api/v1/cards", headers=headers, json=[1])
    assert bad.status == 400


async def test_keys_are_managed_from_the_web_session(client):
    await login(client)
    resp = await client.post("/api/keys", json={"name": "phone", "scope": "art"})
    body = await resp.json()
    assert resp.status == 201 and resp.headers["Cache-Control"] == "no-store"
    listed = await (await client.get("/api/keys")).text()
    assert body["key"] not in listed and body["id"] in listed
    assert (await client.post("/api/keys", json={"name": "x", "scope": "root"})).status == 400
    assert (await client.delete(f"/api/keys/{body['id']}")).status == 200
    assert (await client.delete(f"/api/keys/{body['id']}")).status == 404


# -- paintings ----------------------------------------------------------------------


async def test_upload_edit_list_and_delete(client):
    headers = bearer(client, "art")
    art = await upload(client, headers, "My_Sea.png", title="Sunrise", artist="Monet")
    assert art["id"] == "my_sea.jpg" and art["title"] == "Sunrise" and art["artist"] == "Monet"
    assert (art["width"], art["height"]) == (800, 450) and art["in_rotation"] is True
    for kind in ("image", "thumb"):
        resp = await client.get(art[kind], headers=headers)
        assert resp.status == 200 and resp.content_type == "image/jpeg"
    resp = await client.patch(
        f"/api/v1/art/{art['id']}", headers=headers, json={"title": "Dawn", "in_rotation": False}
    )
    assert (await resp.json())["title"] == "Dawn"
    for bad in ({"in_rotation": "no"}, {"path": "/etc"}):
        assert (await client.patch(f"/api/v1/art/{art['id']}", headers=headers, json=bad)).status == 400
    listed = await (await client.get("/api/v1/art", headers=headers)).json()
    assert [p["id"] for p in listed["paintings"]] == ["my_sea.jpg"]
    assert listed["rotation"]["enabled"] is False
    assert (await client.delete(f"/api/v1/art/{art['id']}", headers=headers)).status == 200
    assert (await client.get(art["image"], headers=headers)).status == 404
    assert (await client.get("/api/v1/art/..%2Fsettings.json", headers=headers)).status == 404


async def test_upload_rejects_non_pictures_and_oversize(client, monkeypatch):
    headers = bearer(client, "art")
    form = FormData()
    form.add_field("file", b"not a picture", filename="x.jpg")
    assert (await client.post("/api/v1/art", data=form, headers=headers)).status == 400
    assert (await client.post("/api/v1/art", json={}, headers=headers)).status == 400
    monkeypatch.setattr("frameartdash.api_v1.MAX_UPLOAD", 100)
    form = FormData()
    form.add_field("file", _picture(), filename="x.jpg")
    assert (await client.post("/api/v1/art", data=form, headers=headers)).status == 413


async def test_rotation_and_show_now(client):
    headers = bearer(client, "art")
    assert (
        await client.put("/api/v1/rotation", headers=headers, json={"every": 4, "unit": "h"})
    ).status == 409
    a = await upload(client, headers, "a.jpg")
    b = await upload(client, headers, "b.jpg")
    c = await upload(client, headers, "c.jpg")
    for bad in ({"every": 0, "unit": "h"}, {"every": 1.5, "unit": "h"}, {"every": 1, "unit": "w"}, {}):
        assert (await client.put("/api/v1/rotation", headers=headers, json=bad)).status == 400

    resp = await client.put("/api/v1/rotation", headers=headers, json={"every": 4, "unit": "h"})
    rotation = await resp.json()
    assert rotation["enabled"] and (rotation["every"], rotation["unit"]) == (4, "h")
    assert client.store.load().style == "image"
    # What is stored must still be readable by 0.5.0, which only knows off, cycle and daily.
    assert client.store.stored()["BG_ROTATE"] == "cycle"
    assert client.store.stored()["BG_ROTATE_EVERY"] == "4h"
    assert client.store.load().bg_rotate == "4h"

    await client.patch(f"/api/v1/art/{b['id']}", headers=headers, json={"in_rotation": False})
    assert (await client.post(f"/api/v1/art/{c['id']}/show", headers=headers)).status == 202
    await asyncio.sleep(0)
    assert client.shown and client.shown[-1].current_bg_image().endswith(c["id"])
    listed = await (await client.get("/api/v1/art", headers=headers)).json()
    assert listed["current"] == c["id"]
    assert listed["rotation"]["next"] == a["id"]  # continues from the shown one

    # An unticked painting can still be shown, then rotation goes back to the ticked ones.
    await client.post(f"/api/v1/art/{b['id']}/show", headers=headers)
    listed = await (await client.get("/api/v1/art", headers=headers)).json()
    assert listed["current"] == b["id"] and listed["rotation"]["next"] in (a["id"], c["id"])

    # The selected painting can be deleted while others can take its place.
    assert (await client.delete(f"/api/v1/art/{b['id']}", headers=headers)).status == 200
    await client.put("/api/v1/rotation", headers=headers, json={"enabled": False})
    selected = client.store.effective()["BG_IMAGE"]
    assert (await client.delete(f"/api/v1/art/{selected}", headers=headers)).status == 409


def test_rotation_uses_only_ticked_paintings_and_follows_the_clock(tmp_path):
    library = Backgrounds(tmp_path)
    for name in ("a", "b", "c"):
        library.add(f"{name}.jpg", _picture(size=(16, 9)))
    library.update("b.jpg", in_rotation=False)
    period = rotation_period("4h", 10)
    start = datetime(2026, 12, 12, 9, 0).astimezone()
    picks = [library.pick(period, start + timedelta(hours=4 * i)) for i in range(4)]
    assert "b.jpg" not in picks and picks[0] != picks[1] and picks[0] == picks[2]
    change = next_change(period, start)
    assert start < change <= start + timedelta(hours=4) and change.hour % 4 == 0
    assert slot_at(period, change) == slot_at(period, start) + 1
    library.update("a.jpg", in_rotation=False)
    library.update("c.jpg", in_rotation=False)
    assert library.pick(period, start) is None
    assert rotation_period("off", 10) is None and rotation_period("cycle", 10) == 600
    for bad in ("0h", "4w", "h", "1.5h"):
        with pytest.raises(ValueError):
            rotation_period(bad, 10)


def test_a_reused_filename_starts_clean(tmp_path):
    library = Backgrounds(tmp_path)
    name = library.add("a.jpg", _picture(size=(16, 9)), title="Old")
    library.update(name, in_rotation=False)
    library.delete(name)
    again = library.add("a.jpg", _picture(size=(16, 9)))
    assert again == name and library.info(again) == {"title": "a", "artist": "", "in_rotation": True}


# -- draft preview ------------------------------------------------------------------


async def test_draft_preview_saves_and_uploads_nothing(client):
    headers = bearer(client, "agent")
    assert (await client.post("/api/v1/preview", headers=headers)).status == 409  # not configured
    await login(client)
    values = {"LAYOUT": "cards", "HA_URL": "http://ha.local:8123", "HA_TOKEN": "t"}
    assert (await client.put("/api/settings", json={"values": values})).status == 200
    client.session.cookie_jar.clear()

    art = await upload(client, headers)
    before = sorted(p.name for p in client.tmp.rglob("*") if p.is_file())
    layout = {"cards": [{"type": "text", "options": {"text": "draft"}}]}
    resp = await client.post(
        "/api/v1/preview?width=640", headers=headers, json={"layout": layout, "art": art["id"]}
    )
    assert resp.status == 200, await resp.text()
    assert Image.open(io.BytesIO(await resp.read())).size == (640, 360)
    settings, used = client.rendered[-1]
    assert used["cards"][0]["options"]["text"] == "draft"
    assert settings.current_bg_image().endswith(art["id"])
    assert sorted(p.name for p in client.tmp.rglob("*") if p.is_file()) == before
    for bad, code in (({"layout": {"cards": [{"type": "nope"}]}}, 400), ({"art": "no.jpg"}, 404)):
        assert (await client.post("/api/v1/preview", headers=headers, json=bad)).status == code


def test_colors_cannot_smuggle_css():
    from frameartdash.cards.store import normalize

    layout = normalize({"style": {"accent": "red;}body{background:url(http://x/)"}})
    assert layout["style"]["accent"] == "#e3c27a"
    assert normalize({"style": {"accent": "#ABCDEF"}})["style"]["accent"] == "#ABCDEF"


# -- stored secrets -----------------------------------------------------------------


def test_stored_secrets_do_not_follow_a_new_address(tmp_path):
    store = SettingsStore({"DATA_DIR": str(tmp_path)})
    store.update({"HA_URL": "http://ha.local:8123", "HA_TOKEN": "abc"})
    store.update({"HA_URL": "http://HA.local:8123/lovelace"})  # same place
    with pytest.raises(ConfigError, match="enter the .* again"):
        store.update({"HA_URL": "http://evil.example:8123"})
    store.update({"HA_URL": ""})  # clearing the address sends nothing ...
    with pytest.raises(ConfigError):
        store.update({"HA_URL": "http://evil.example"})  # ... and cannot be used as a detour
    with pytest.raises(ConfigError):
        store.update({"TARGET_URL": "http://evil.example/x"})  # the URL HA_URL is derived from
    store.update({"HA_URL": "http://new.local:8123", "HA_TOKEN": "def"})
    assert store.load().ha_url == "http://new.local:8123"
    store.update({"HA_URL": "http://other.local:8123", "HA_TOKEN": ""})  # "clear" is fine

    store.update({"TARGET_URL": "http://dash.local/a", "BASIC_AUTH": "u:p"})
    with pytest.raises(ConfigError, match="Basic auth"):
        store.update({"TARGET_URL": "http://evil.example/a"})
    assert "evil" not in store.path.read_text()


async def test_changing_the_set_keeps_the_painting_on_the_wall(client):
    headers = bearer(client, "art")
    ids = [(await upload(client, headers, f"{n}.jpg"))["id"] for n in "bcd"]
    await client.put("/api/v1/rotation", headers=headers, json={"every": 1, "unit": "d"})

    async def current():
        return (await (await client.get("/api/v1/art", headers=headers)).json())["current"]

    shown = await current()
    other = next(i for i in ids if i != shown)
    await client.patch(f"/api/v1/art/{other}", headers=headers, json={"in_rotation": False})
    assert await current() == shown
    await upload(client, headers, "a.jpg")  # sorts first, which would shift every position
    assert await current() == shown
    await client.delete(f"/api/v1/art/{other}", headers=headers)
    assert await current() == shown
