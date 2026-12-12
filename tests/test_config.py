from datetime import time

import pytest

from frameartdash.config import ConfigError, Settings, SettingsStore, in_window, parse_active_hours

BASE = {"TARGET_URL": "http://ha.local:8123/frame-dash/0"}


def test_defaults():
    s = Settings.from_env(BASE)
    assert s.viewport == (1920, 1080)
    assert s.output_size == (3840, 2160)
    assert s.style == "blur"
    assert s.interval_min == 10
    assert s.ha_url == "http://ha.local:8123"
    assert not s.ha_mode
    assert s.wait_selector == ""


def test_unconfigured_is_valid():
    s = Settings.from_env({})
    assert not s.configured
    assert s.ha_url == ""


def test_relative_background_resolves_into_data_dir():
    s = Settings.from_env({**BASE, "DATA_DIR": "/srv/fad", "STYLE": "image", "BG_IMAGE": "sea.jpg"})
    assert s.bg_image == "/srv/fad/backgrounds/sea.jpg"


def test_settings_store_precedence_and_validation(tmp_path):
    env = {"DATA_DIR": str(tmp_path), "TARGET_URL": "http://env", "INTERVAL_MIN": "5"}
    store = SettingsStore(env)
    assert store.load().interval_min == 5
    s = store.update({"INTERVAL_MIN": "15", "HA_TOKEN": "secret"})
    assert s.interval_min == 15 and s.target_url == "http://env" and s.ha_token == "secret"
    assert store.load().interval_min == 15
    with pytest.raises(ConfigError):
        store.update({"STYLE": "neon"})
    assert store.load().style == "blur"  # invalid update was not written
    store.update({"INTERVAL_MIN": None})
    assert store.load().interval_min == 5
    with pytest.raises(ConfigError):
        store.update({"NOPE": "1"})


def test_ha_mode_sets_wait_selector():
    s = Settings.from_env({**BASE, "HA_TOKEN": "abc"})
    assert s.ha_mode
    assert s.wait_selector == "home-assistant"


@pytest.mark.parametrize(
    "env",
    [
        {**BASE, "STYLE": "neon"},
        {**BASE, "STYLE": "image"},
        {**BASE, "VIEWPORT": "big"},
        {**BASE, "INTERVAL_MIN": "0"},
        {**BASE, "HIDE_CHROME": "maybe"},
        {**BASE, "EXTRA_HEADERS": "[1]"},
        {**BASE, "BASIC_AUTH": "nopassword"},
        {"TARGET_URL": "file:///etc/passwd"},
    ],
)
def test_invalid(env):
    with pytest.raises(ConfigError):
        Settings.from_env(env)


def test_parse_extras():
    s = Settings.from_env({**BASE, "BASIC_AUTH": "u:p:w", "EXTRA_HEADERS": '{"X-A": 1}'})
    assert s.basic_auth == ("u", "p:w")
    assert s.extra_headers == {"X-A": "1"}


def test_active_hours():
    assert parse_active_hours("") is None
    assert parse_active_hours("always") is None
    window = parse_active_hours("06-23")
    assert in_window(window, time(6, 0))
    assert in_window(window, time(22, 59))
    assert not in_window(window, time(23, 0))
    assert not in_window(window, time(5, 59))


def test_active_hours_wrapping_and_minutes():
    window = parse_active_hours("22:30-06")
    assert in_window(window, time(23, 0))
    assert in_window(window, time(2, 0))
    assert not in_window(window, time(12, 0))
    assert in_window(parse_active_hours("06-24"), time(23, 59))


def _bg_settings(tmp_path, names, **env):
    from PIL import Image

    bgs = tmp_path / "backgrounds"
    bgs.mkdir()
    for name in names:
        Image.new("RGB", (4, 4), (10, 20, 30)).save(bgs / name, "JPEG")
        Image.new("RGB", (2, 2)).save(bgs / name.replace(".jpg", ".thumb.jpg"), "JPEG")
    return Settings.from_env(
        {**BASE, "DATA_DIR": str(tmp_path), "STYLE": "image", "BG_IMAGE": names[0], **env}
    )


def test_bg_rotate_validates():
    with pytest.raises(ConfigError, match="BG_ROTATE"):
        Settings.from_env({**BASE, "BG_ROTATE": "sometimes"})
    assert Settings.from_env(BASE).bg_rotate == "off"


def test_bg_rotate_off_keeps_the_selected_image(tmp_path):
    s = _bg_settings(tmp_path, ["a.jpg", "b.jpg", "c.jpg"], BG_ROTATE="off")
    assert s.current_bg_image() == str(tmp_path / "backgrounds" / "a.jpg")


def test_bg_rotate_daily_changes_per_day_and_visits_every_image(tmp_path):
    from datetime import datetime, timedelta

    s = _bg_settings(tmp_path, ["a.jpg", "b.jpg", "c.jpg"], BG_ROTATE="daily")
    day = datetime(2026, 12, 12, 9, 0)
    picks = [s.current_bg_image(day + timedelta(days=i)) for i in range(3)]
    assert len(set(picks)) == 3  # no repeats within one lap
    assert s.current_bg_image(day) == s.current_bg_image(day.replace(hour=22))  # stable all day
    assert all(".thumb." not in p for p in picks)


def test_bg_rotate_cycle_advances_every_interval(tmp_path):
    from datetime import datetime, timedelta

    s = _bg_settings(tmp_path, ["a.jpg", "b.jpg"], BG_ROTATE="cycle", INTERVAL_MIN="10")
    t = datetime(2026, 12, 12, 9, 0, 30)
    now = s.current_bg_image(t)
    assert s.current_bg_image(t + timedelta(minutes=2)) == now  # same run slot
    nxt = s.current_bg_image(t + timedelta(minutes=10))
    assert nxt != now
    assert s.current_bg_image(t + timedelta(minutes=20)) == now  # two images: alternates


def test_bg_rotate_with_one_image_or_other_style_is_a_noop(tmp_path):
    (tmp_path / "one").mkdir()
    one = _bg_settings(tmp_path / "one", ["a.jpg"], BG_ROTATE="daily")
    assert one.current_bg_image() == str(tmp_path / "one" / "backgrounds" / "a.jpg")
    blur = Settings.from_env({**BASE, "BG_ROTATE": "daily"})
    assert blur.current_bg_image() == ""
