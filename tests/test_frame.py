"""The Frame wrapper: transfer-socket address handling."""

import pytest
from samsungframetv.async_art import SamsungTVAsyncArt

from frameartdash.frame import _FrameArt


@pytest.mark.parametrize("named", ["0.0.0.0", "::", "127.0.0.1", "localhost", "", None])
async def test_unusable_transfer_address_falls_back_to_the_tv_host(monkeypatch, named):
    seen = {}

    async def fake_open(self, conn_info, secured=None):
        seen["conn_info"] = conn_info
        return "connection"

    monkeypatch.setattr(SamsungTVAsyncArt, "_open_d2d_connection", fake_open)
    tv = object.__new__(_FrameArt)
    tv.host = "192.0.2.10"
    assert await tv._open_d2d_connection({"ip": named, "port": 5000}) == "connection"
    assert seen["conn_info"] == {"ip": "192.0.2.10", "port": 5000}


async def test_real_transfer_address_is_left_alone(monkeypatch):
    seen = {}

    async def fake_open(self, conn_info, secured=None):
        seen["conn_info"] = conn_info
        return "connection"

    monkeypatch.setattr(SamsungTVAsyncArt, "_open_d2d_connection", fake_open)
    tv = object.__new__(_FrameArt)
    tv.host = "192.0.2.10"
    await tv._open_d2d_connection({"ip": "192.0.2.99", "port": 5000})
    assert seen["conn_info"] == {"ip": "192.0.2.99", "port": 5000}
