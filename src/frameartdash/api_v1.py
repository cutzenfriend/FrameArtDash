"""The versioned API for agents and apps.

Every route here names the key scopes that may call it; the web session may call all of them.
Nothing under ``/api/v1`` can read or change connection settings, secrets or keys.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from datetime import datetime
from pathlib import Path

from aiohttp import web
from PIL import Image

from frameartdash import __version__, compose
from frameartdash.backgrounds import ROTATION_UNITS, BackgroundError, next_change, rotation_period
from frameartdash.cards.store import LayoutError, normalize
from frameartdash.config import ConfigError
from frameartdash.webcommon import BACKGROUNDS, SERVICE, STORE, json_error, no_store, spawn

log = logging.getLogger(__name__)

MAX_UPLOAD = 30 * 1024 * 1024
STATUS_FIELDS = (
    "version",
    "configured",
    "busy",
    "layout",
    "interval_min",
    "last_result",
    "last_success",
    "next_run",
    "current_id",
    "last_upload",
    "preview",
    "dry_run",
)


def scoped(handler, *scopes: str):
    """Let API keys with one of ``scopes`` call ``handler`` (see the auth middleware)."""

    async def wrapper(request: web.Request) -> web.StreamResponse:
        return await handler(request)

    wrapper.fad_scopes = frozenset(scopes)
    return wrapper


async def _body(request: web.Request) -> dict:
    if not request.can_read_body:
        return {}
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text='{"error": "invalid JSON"}', content_type="application/json") from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text='{"error": "expected a JSON object"}', content_type="application/json")
    return body


async def info(request: web.Request) -> web.Response:
    key = request.get("key")
    return web.json_response(
        {"version": __version__, "key": key and {"name": key["name"], "scope": key["scope"]}}
    )


# -- paintings ---------------------------------------------------------------------------


def _current(request: web.Request) -> str | None:
    settings = request.app[SERVICE].settings
    if settings.style != "image" or not settings.current_bg_image():
        return None
    return Path(settings.current_bg_image()).name


def _keep_current(request: web.Request, shown: str | None) -> None:
    """After the set of paintings changed, keep ``shown`` up until the next change."""
    settings = request.app[SERVICE].settings
    period = rotation_period(settings.bg_rotate, settings.interval_min)
    if period and shown and request.app[BACKGROUNDS].path(shown):
        request.app[BACKGROUNDS].set_anchor(shown, period, datetime.now().astimezone())


def _painting(request: web.Request, name: str, current: str | None) -> dict:
    library = request.app[BACKGROUNDS]
    path = library.path(name)
    try:
        with Image.open(path) as img:
            width, height = img.size
    except OSError:
        width = height = 0
    base = f"/api/v1/art/{name}"
    return {
        "id": name,
        **library.info(name),
        "current": name == current,
        "width": width,
        "height": height,
        "bytes": path.stat().st_size,
        "image": f"{base}/image",
        "thumb": f"{base}/thumb",
    }


def _rotation(request: web.Request) -> dict:
    settings = request.app[SERVICE].settings
    value = settings.bg_rotate
    period = rotation_period(value, settings.interval_min)
    if period is None:
        return {"enabled": False, "every": None, "unit": None, "next_change": None, "next": None}
    unit = next(u for u in ("d", "h", "m") if period % ROTATION_UNITS[u] == 0)
    change = next_change(period, datetime.now().astimezone())
    return {
        "enabled": settings.style == "image",
        "every": period // ROTATION_UNITS[unit],
        "unit": unit,
        "next_change": change.isoformat(timespec="seconds"),
        "next": request.app[BACKGROUNDS].pick(period, change),
    }


async def list_art(request: web.Request) -> web.Response:
    current = _current(request)
    return web.json_response(
        {
            "paintings": [_painting(request, n, current) for n in request.app[BACKGROUNDS].list()],
            "current": current,
            "rotation": _rotation(request),
        }
    )


def _known(request: web.Request) -> str:
    name = request.match_info["id"]
    if request.app[BACKGROUNDS].path(name) is None:
        raise web.HTTPNotFound(text='{"error": "no such painting"}', content_type="application/json")
    return name


async def get_art(request: web.Request) -> web.Response:
    return web.json_response(_painting(request, _known(request), _current(request)))


async def art_file(request: web.Request) -> web.FileResponse:
    name = _known(request)
    thumb = request.match_info["kind"] == "thumb"
    path = request.app[BACKGROUNDS].path(name, thumb=thumb)
    return web.FileResponse(path, headers={"Cache-Control": "no-cache"})


async def _read_part(part, limit: int) -> bytes:
    data = bytearray()
    while chunk := await part.read_chunk():
        data += chunk
        if len(data) > limit:
            raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=len(data))
    return bytes(data)


async def upload_art(request: web.Request) -> web.Response:
    """Multipart form: ``file`` (the picture) and optionally ``title`` and ``artist``."""
    if not request.content_type.startswith("multipart/"):
        return json_error("send multipart/form-data with a 'file' field")
    reader = await request.multipart()
    filename, data, text = "", None, {"title": "", "artist": ""}
    while part := await reader.next():
        if part.name == "file":
            filename, data = part.filename or "painting", await _read_part(part, MAX_UPLOAD)
        elif part.name in text:
            text[part.name] = (await _read_part(part, 1000)).decode("utf-8", "replace")
    if data is None:
        return json_error("expected a 'file' field")
    shown = _current(request)
    try:
        name = await asyncio.to_thread(request.app[BACKGROUNDS].add, filename, data, **text)
    except BackgroundError as e:
        return json_error(str(e))
    _keep_current(request, shown)
    log.info("Painting added: %s", name)
    return web.json_response(_painting(request, name, _current(request)), status=201)


async def update_art(request: web.Request) -> web.Response:
    name = _known(request)
    body = await _body(request)
    unknown = set(body) - {"title", "artist", "in_rotation"}
    if unknown:
        return json_error(f"unknown field {sorted(unknown)[0]!r}")
    if "in_rotation" in body and not isinstance(body["in_rotation"], bool):
        return json_error("in_rotation must be true or false")
    shown = _current(request)
    request.app[BACKGROUNDS].update(name, **body)
    if "in_rotation" in body:
        _keep_current(request, shown)
    return web.json_response(_painting(request, name, _current(request)))


def _save(request: web.Request, changes: dict[str, str]):
    """Change only the listed look settings; callers never pass connection settings or secrets."""
    return request.app[STORE].update(changes)


async def delete_art(request: web.Request) -> web.Response:
    name = _known(request)
    library = request.app[BACKGROUNDS]
    service = request.app[SERVICE]
    selected = request.app[STORE].effective().get("BG_IMAGE", "")
    if selected and Path(selected).name == name:
        others = [n for n in library.list() if n != name]
        if not (others and rotation_period(service.settings.bg_rotate, service.settings.interval_min)):
            return json_error("This painting is in use. Show another one first.", 409)
        try:
            service.settings = _save(request, {"BG_IMAGE": others[0]})
        except ConfigError as e:
            return json_error(str(e))
    shown = _current(request)
    library.delete(name)
    _keep_current(request, shown)
    log.info("Painting deleted: %s", name)
    return web.json_response({"status": "deleted"})


async def show_art(request: web.Request) -> web.Response:
    """Put a painting on the Frame now; rotation (if on) continues from it."""
    name = _known(request)
    try:
        settings = _save(request, {"BG_IMAGE": name, "STYLE": "image"})
    except ConfigError as e:
        return json_error(str(e))
    period = rotation_period(settings.bg_rotate, settings.interval_min)
    if period:
        request.app[BACKGROUNDS].set_anchor(name, period, datetime.now().astimezone())
    spawn(request.app[SERVICE].show_now(settings))
    return web.json_response({"status": "accepted"}, status=202)


async def set_rotation(request: web.Request) -> web.Response:
    """``{"enabled": false}`` or ``{"every": 4, "unit": "h"}`` (units: m, h, d)."""
    body = await _body(request)
    if body.get("enabled") is False:
        changes = {"BG_ROTATE": "off", "BG_ROTATE_EVERY": ""}
    else:
        every, unit = body.get("every"), body.get("unit")
        if type(every) is not int or not 1 <= every <= 9999 or unit not in ROTATION_UNITS:
            return json_error("every must be a whole number from 1 to 9999 and unit one of m, h, d")
        if not request.app[BACKGROUNDS].list():
            return json_error("upload a painting first", 409)
        changes = {"BG_ROTATE": "cycle", "BG_ROTATE_EVERY": f"{every}{unit}"}
        if request.app[SERVICE].settings.style != "image":
            changes |= {"STYLE": "image", "BG_IMAGE": request.app[BACKGROUNDS].list()[0]}
    try:
        settings = _save(request, changes)
    except ConfigError as e:
        return json_error(str(e))
    request.app[SERVICE].apply_settings(settings)
    return web.json_response(_rotation(request))


# -- draft preview ------------------------------------------------------------------------


async def draft_preview(request: web.Request) -> web.Response:
    """Render a picture and return it. Nothing is saved and the TV is not contacted.

    Optional body: ``{"layout": {...}, "art": "<painting id>"}``. Query: ``width`` (320-3840).
    """
    body = await _body(request)
    service = request.app[SERVICE]
    settings = service.settings
    if not settings.configured:
        return json_error(f"not configured: {settings.not_configured_reason}", 409)
    try:
        width = min(max(int(request.query.get("width", 1920)), 320), 3840)
    except ValueError:
        return json_error("width must be a number")

    layout = body.get("layout")
    if layout is not None:
        if settings.layout != "cards":
            return json_error("layout only applies when the content is cards")
        try:
            layout = normalize(layout)
        except LayoutError as e:
            return json_error(str(e))
        except (ValueError, TypeError, AttributeError, KeyError):
            return json_error("layout does not match the card schema")
    if art := body.get("art"):
        path = request.app[BACKGROUNDS].path(str(art))
        if path is None:
            return json_error("no such painting", 404)
        settings = dataclasses.replace(settings, style="image", bg_image=str(path), bg_rotate="off")

    try:
        image = await service.render_draft(settings, layout)
    except Exception as e:  # noqa: BLE001 - the detail belongs in the log, not the response
        log.warning("Draft preview failed: %s", e)
        return json_error("Rendering failed. See the log for the reason.", 502)
    if image.width > width:
        image = image.resize((width, round(image.height * width / image.width)), Image.Resampling.LANCZOS)
    jpeg = await asyncio.to_thread(compose.to_jpeg, image.convert("RGB"), 85)
    return no_store(web.Response(body=jpeg, content_type="image/jpeg"))


def add_routes(router: web.UrlDispatcher, shared: dict) -> None:
    """``shared`` holds handlers the web UI already uses, keyed by name."""
    both, agent = ("agent", "art"), ("agent",)
    routes = [
        ("GET", "/info", info, both),
        ("GET", "/status", shared["status"], agent),
        ("GET", "/art", list_art, both),
        ("POST", "/art", upload_art, both),
        ("GET", "/art/{id}", get_art, both),
        ("GET", "/art/{id}/{kind:image|thumb}", art_file, both),
        ("PATCH", "/art/{id}", update_art, both),
        ("DELETE", "/art/{id}", delete_art, ("art",)),
        ("POST", "/art/{id}/show", show_art, both),
        ("PUT", "/rotation", set_rotation, both),
        ("GET", "/cards", shared["get_cards"], agent),
        ("PUT", "/cards", shared["put_cards"], agent),
        ("GET", "/cards/schema", shared["cards_schema"], agent),
        ("GET", "/entities", shared["ha_entities"], agent),
        ("POST", "/preview", draft_preview, agent),
        ("POST", "/refresh", shared["refresh"], agent),
    ]
    for method, path, handler, scopes in routes:
        router.add_route(method, "/api/v1" + path, scoped(handler, *scopes))
