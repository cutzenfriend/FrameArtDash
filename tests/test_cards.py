import re
from datetime import datetime

import pytest
from aiohttp.test_utils import TestServer
from fake_ha import DEMO_LAYOUT, NOW, FakeHA
from fake_ha_server import TOKEN, build as build_fake_ha

from frameartdash.cards.data import collect, visible
from frameartdash.cards.html import RENDERERS, build_page
from frameartdash.cards.i18n import Locale
from frameartdash.cards.schema import CARD_TYPES, TYPES
from frameartdash.cards.store import LayoutError, LayoutStore, normalize
from frameartdash.ha import HAClient, HAError


def test_every_type_has_a_renderer():
    assert set(TYPES) == set(RENDERERS)
    assert len(CARD_TYPES) >= 19


def test_normalize_clamps_and_fills_defaults():
    layout = normalize(
        {"cards": [{"type": "value", "x": 95, "y": -4, "w": 30, "h": 500, "options": {"entity": "sensor.x"}}]}
    )
    card = layout["cards"][0]
    assert card["w"] == 30 and card["h"] == 100
    assert card["x"] == 70 and card["y"] == 0  # pulled back onto the canvas
    assert card["options"]["entity"] == "sensor.x"
    assert card["options"]["style"] == "inherit"
    assert layout["style"]["card_style"] == "glass"


def test_normalize_rejects_unknown_types_and_duplicates():
    with pytest.raises(LayoutError):
        normalize({"cards": [{"type": "nope"}]})
    with pytest.raises(LayoutError):
        normalize({"cards": [{"id": "a", "type": "clock"}, {"id": "a", "type": "date"}]})


def test_layout_store_roundtrip(tmp_path):
    store = LayoutStore(tmp_path / "cards.json")
    assert store.load()["cards"] == []
    saved = store.save(DEMO_LAYOUT)
    assert store.load() == saved
    (tmp_path / "cards.json").write_text("{broken")
    assert store.load()["cards"] == []


def test_visibility_conditions():
    states = {"media_player.x": {"state": "playing"}}
    card = {"options": {"show_if_entity": "media_player.x", "show_if_state": "playing,paused"}}
    assert visible(card, states)
    card["options"]["show_if_state"] = "!playing"
    assert not visible(card, states)


def test_locale_formatting():
    de, en = Locale("de"), Locale("en")
    assert de.number(1234.5, 1) == "1.234,5"
    assert en.number(1234.5, 1) == "1,234.5"
    assert de.quantity(3796.8, "W") == ("3,8", "kW")
    assert de.quantity(874.2, "W") == ("874", "W")
    assert de.number(12.73) == "12,7"


async def test_demo_layout_renders_without_errors():
    layout = normalize(DEMO_LAYOUT)
    async with FakeHA() as ha:
        data = await collect(ha, layout, "Europe/Berlin", "de", now=NOW)
    assert not data.errors
    html = build_page(layout, data, "linear-gradient(#000,#111)", inline_assets=False)
    assert html.count('class="card ') == len(layout["cards"])
    assert "alert-circle" not in html and "Error" not in html
    assert "16:16" in html or "15:16" in html  # clock in local time (Berlin)
    for text in (
        "Bewölkt",
        "Elternabend Kindergarten",
        "Kaffeebohnen",
        "Clair de Lune",
        "Einspeisung",
        "Zuhause",
    ):
        assert text in html, text
    assert not re.search(r"\{sensor\.", html)  # placeholders replaced


async def test_missing_entity_and_failing_fetch_only_affect_their_card():
    layout = normalize(
        {
            "cards": [
                {"id": "a", "type": "value", "options": {"entity": "sensor.does_not_exist"}},
                {"id": "b", "type": "weather", "options": {"entity": "weather.home"}},
                {"id": "c", "type": "clock"},
            ]
        }
    )

    class Broken(FakeHA):
        async def service(self, *args):
            raise HAError("boom")

    async with Broken() as ha:
        data = await collect(ha, layout, "Europe/Berlin", "en", now=NOW)
    assert data.errors == {"b": "boom"}
    html = build_page(layout, data, "#000", inline_assets=False)
    assert "sensor.does_not_exist" in html and "boom" in html


async def test_ha_client_against_fake_server():
    async with TestServer(build_fake_ha()) as server:
        base = str(server.make_url("")).rstrip("/")
        async with HAClient(base, TOKEN) as ha:
            states = await ha.states()
            assert states["sensor.pv_power"]["state"] == "3796.8"
            history = await ha.history(["sensor.pv_power"], 24)
            assert len(history["sensor.pv_power"]) > 10
            assert isinstance(history["sensor.pv_power"][0][0], datetime)
            forecast = await ha.service(
                "weather", "get_forecasts", {"entity_id": "weather.home", "type": "daily"}
            )
            assert forecast["weather.home"]["forecast"]
            assert (await ha.image("/api/camera_proxy/camera.einfahrt")).startswith("data:image/jpeg")
        with pytest.raises(HAError, match="401"):
            async with HAClient(base, "wrong") as ha:
                await ha.states()


def test_person_ids_all_exclude_and_only_home():
    from frameartdash.cards.data import person_ids

    def person(state, *trackers):
        return {"state": state, "attributes": {"device_trackers": list(trackers)}}

    states = {
        "person.alex": person("home", "device_tracker.a"),
        "person.sam": person("not_home", "device_tracker.s"),
        "person.kiosk": person("home", "device_tracker.k"),
        "person.nodevice": person("home"),
        "person.stale": person("home", "device_tracker.gone"),
        "device_tracker.a": {"state": "home"},
        "device_tracker.s": {"state": "not_home"},
        "device_tracker.k": {"state": "home"},
        "device_tracker.guest_phone": {"state": "home"},
        "light.x": {"state": "on"},
    }
    o = {"entities": ["device_tracker.guest_phone"], "all_persons": True, "exclude": ["person.kiosk"]}
    # No tracker → never shown, even when picked or all_persons is on.
    assert person_ids(o, states) == [
        "device_tracker.guest_phone",
        "person.alex",
        "person.sam",
        "person.stale",
    ]
    o["only_home"] = True
    # Home means one of the trackers reports home, not just the person state.
    assert person_ids(o, states) == ["device_tracker.guest_phone", "person.alex"]
    assert person_ids({"entities": ["person.nodevice"], "only_home": True}, states) == []
    # Both options off: the picked entities exactly as before.
    assert person_ids({"entities": ["person.nodevice", "person.sam"]}, states) == [
        "person.nodevice",
        "person.sam",
    ]


async def test_token_only_goes_to_the_ha_origin():
    """Pictures hosted elsewhere must be fetched without the Home Assistant token."""
    from aiohttp import web

    seen: dict[str, list] = {"ha": [], "other": []}
    jpeg = (await _tiny_jpeg())

    async def other_img(request):
        seen["other"].append(request.headers.get("Authorization"))
        return web.Response(body=jpeg, content_type="image/jpeg")

    async def ha_img(request):
        seen["ha"].append(request.headers.get("Authorization"))
        return web.Response(body=jpeg, content_type="image/jpeg")

    other_app = web.Application()
    other_app.router.add_get("/pic.jpg", other_img)
    async with TestServer(other_app) as other:
        other_url = str(other.make_url("/pic.jpg"))

        async def ha_redirect(request):
            seen["ha"].append(request.headers.get("Authorization"))
            raise web.HTTPFound(other_url)

        ha_app = web.Application()
        ha_app.router.add_get("/api/camera_proxy/cam", ha_img)
        ha_app.router.add_get("/api/redirect", ha_redirect)
        async with TestServer(ha_app) as ha_server:
            base = str(ha_server.make_url("")).rstrip("/")
            async with HAClient(base, TOKEN) as ha:
                # same origin: token is sent
                assert (await ha.image("/api/camera_proxy/cam")).startswith("data:image/jpeg")
                assert seen["ha"][-1] == f"Bearer {TOKEN}"
                # absolute URL on another origin: no token
                assert (await ha.image(other_url)).startswith("data:image/jpeg")
                assert seen["other"][-1] is None
                # HA origin redirecting to another origin: token must not follow
                assert (await ha.image("/api/redirect")).startswith("data:image/jpeg")
                assert seen["ha"][-1] == f"Bearer {TOKEN}"
                assert seen["other"][-1] is None
                # same host, different port is a different origin
                assert ha._auth_for(other_url) == {}
                # non-http schemes are never fetched
                assert await ha.image("file:///etc/passwd") is None
                assert await ha.image("ftp://example.com/x.jpg") is None
    assert TOKEN not in [h for hs in seen.values() for h in hs if h]


async def _tiny_jpeg() -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (2, 2), (200, 30, 30)).save(buf, "JPEG")
    return buf.getvalue()


def _weather_html(options, extra_states=None):
    from frameartdash.cards.data import CardData
    from frameartdash.cards.html import card_weather

    states = {
        "weather.home": {
            "entity_id": "weather.home",
            "state": "partlycloudy",
            "attributes": {
                "temperature": 46.0,
                "temperature_unit": "°F",
                "humidity": 73,
                "wind_speed": 10.0,
                "wind_speed_unit": "mph",
            },
        },
        **(extra_states or {}),
    }
    data = CardData(now=NOW, locale=Locale("en"), states=states)
    return card_weather({}, {"entity": "weather.home", "forecast_days": 0, **options}, data)


def _sensor(eid, state, unit):
    return {eid: {"entity_id": eid, "state": state, "attributes": {"unit_of_measurement": unit}}}


def test_weather_card_defaults_to_the_weather_entity():
    html = _weather_html({})
    assert "46.0" in html and "73 %" in html and "10 mph" in html


def test_weather_card_uses_override_sensors_with_their_own_units():
    states = {
        **_sensor("sensor.station_temp", "31.604", "°F"),
        **_sensor("sensor.station_humidity", "91.39", "%"),
        **_sensor("sensor.station_wind", "3.1", "mph"),
    }
    html = _weather_html(
        {
            "temp_entity": "sensor.station_temp",
            "humidity_entity": "sensor.station_humidity",
            "wind_entity": "sensor.station_wind",
        },
        states,
    )
    assert "31.6" in html and "46.0" not in html
    assert "91 %" in html and "73" not in html
    assert "3 mph" in html and "10 mph" not in html
    assert "Partly cloudy" in html  # condition still comes from the weather entity


def test_weather_card_override_without_a_number_shows_a_dash_not_the_forecast_value():
    html = _weather_html(
        {"temp_entity": "sensor.station_temp"}, _sensor("sensor.station_temp", "unavailable", "°F")
    )
    assert "46.0" not in html
    assert "–" in html
    missing = _weather_html({"temp_entity": "sensor.not_there"})
    assert "46.0" not in missing


def test_weather_card_overrides_are_independent():
    html = _weather_html({"temp_entity": "sensor.station_temp"}, _sensor("sensor.station_temp", "20", "°C"))
    assert "20.0" in html and "°C" in html
    assert "73 %" in html and "10 mph" in html  # humidity and wind untouched
