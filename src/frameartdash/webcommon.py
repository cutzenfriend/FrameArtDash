"""Pieces shared by the web UI routes and the ``/api/v1`` routes."""

from __future__ import annotations

import asyncio

from aiohttp import web

from frameartdash.auth import Auth
from frameartdash.backgrounds import Backgrounds
from frameartdash.config import SettingsStore
from frameartdash.keys import KeyStore
from frameartdash.service import Service

SERVICE = web.AppKey("service", Service)
STORE = web.AppKey("store", SettingsStore)
AUTH = web.AppKey("auth", Auth)
KEYS = web.AppKey("keys", KeyStore)
BACKGROUNDS = web.AppKey("backgrounds", Backgrounds)
WEBSTATE = web.AppKey("webstate", dict)
LOOP = web.AppKey("loop", asyncio.Task)

# Keeps references to fire-and-forget tasks so they are not garbage collected.
_background: set[asyncio.Task] = set()


def spawn(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


def json_error(message: str, status: int = 400) -> web.Response:
    return web.json_response({"error": message}, status=status)


def no_store(response: web.Response) -> web.Response:
    response.headers["Cache-Control"] = "no-store"
    return response
