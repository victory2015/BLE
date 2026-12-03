"""
BLE web server: scan, pair, and read/write GATT characteristics from a browser.

    python3 -m ble_web.server                  # real Bluetooth (auto-detects the OS stack)
    python3 -m ble_web.server --backend mock   # simulated devices, no hardware needed

Then open http://127.0.0.1:8080/

REST API (JSON)
---------------
GET  /api/system                                   host Bluetooth system + pairing capabilities
GET  /api/devices                                  known devices
POST /api/scan                     {"timeout": 5}  scan and return devices
POST /api/devices/{addr}/connect
POST /api/devices/{addr}/disconnect
POST /api/devices/{addr}/pair
POST /api/devices/{addr}/unpair
GET  /api/devices/{addr}/services                  GATT services and characteristics
GET  /api/devices/{addr}/chars/{handle}            read a characteristic
POST /api/devices/{addr}/chars/{handle}            write {"value": "01ff", "encoding": "hex",
                                                          "response": true}
POST /api/devices/{addr}/chars/{handle}/notify     {"enable": true}
GET  /ws                                           WebSocket stream of notify/connect events
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import secrets
from pathlib import Path
from typing import Optional

from aiohttp import WSMsgType, web

from . import codec
from .backend import Backend, BleakBackend, DeviceError, MockBackend
from .platforms import SYSTEMS, PairingNotSupported, detect_system, system_info

log = logging.getLogger("ble_web")

STATIC_DIR = Path(__file__).parent / "static"
BACKEND_KEY = web.AppKey("backend", Backend)
SOCKETS_KEY = web.AppKey("sockets", set)
TOKEN_KEY = web.AppKey("token", str)


# ---------------------------------------------------------------------------
# Middleware
# ---------------------------------------------------------------------------

@web.middleware
async def error_middleware(request: web.Request, handler):
    try:
        return await handler(request)
    except DeviceError as exc:
        return web.json_response({"error": str(exc)}, status=exc.status)
    except PairingNotSupported as exc:
        return web.json_response({"error": str(exc)}, status=501)
    except (ValueError, json.JSONDecodeError) as exc:
        return web.json_response({"error": str(exc)}, status=400)


@web.middleware
async def auth_middleware(request: web.Request, handler):
    token = request.app[TOKEN_KEY]
    if token and (request.path.startswith("/api") or request.path == "/ws"):
        supplied = request.headers.get("X-Auth-Token") or request.query.get("token", "")
        if not secrets.compare_digest(supplied, token):
            return web.json_response({"error": "Missing or invalid token"}, status=401)
    return await handler(request)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _backend(request: web.Request) -> Backend:
    return request.app[BACKEND_KEY]


def _address(request: web.Request) -> str:
    return request.match_info["address"]


def _handle(request: web.Request) -> int:
    try:
        return int(request.match_info["handle"], 0)
    except ValueError as exc:
        raise ValueError("Characteristic handle must be an integer") from exc


async def _json_body(request: web.Request) -> dict:
    if not request.can_read_body:
        return {}
    body = await request.json()
    if not isinstance(body, dict):
        raise ValueError("Request body must be a JSON object")
    return body


def _make_event_sink(app: web.Application):
    loop = asyncio.get_running_loop()

    async def broadcast(event: dict) -> None:
        raw = event.get("data")
        if isinstance(raw, (bytes, bytearray)):
            event = {k: v for k, v in event.items() if k != "data"}
            event["value"] = codec.describe(bytes(raw))
        message = json.dumps(event)
        for ws in list(app[SOCKETS_KEY]):
            try:
                await ws.send_str(message)
            except ConnectionError:
                app[SOCKETS_KEY].discard(ws)

    def sink(event: dict) -> None:
        # bleak may call back from another thread (WinRT); hop onto our loop.
        loop.call_soon_threadsafe(lambda: asyncio.ensure_future(broadcast(event)))

    return sink


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------

async def get_system(request: web.Request) -> web.Response:
    backend = _backend(request)
    info = system_info(backend.system)
    info["backend"] = type(backend).__name__
    info["supported_systems"] = [s.to_dict() for s in SYSTEMS.values()]
    return web.json_response(info)


async def get_devices(request: web.Request) -> web.Response:
    return web.json_response(_backend(request).devices())


async def post_scan(request: web.Request) -> web.Response:
    body = await _json_body(request)
    timeout = float(body.get("timeout", 5.0))
    if not 0.5 <= timeout <= 60:
        raise ValueError("timeout must be between 0.5 and 60 seconds")
    return web.json_response(await _backend(request).scan(timeout))


async def post_connect(request: web.Request) -> web.Response:
    return web.json_response(await _backend(request).connect(_address(request)))


async def post_disconnect(request: web.Request) -> web.Response:
    return web.json_response(await _backend(request).disconnect(_address(request)))


async def post_pair(request: web.Request) -> web.Response:
    backend = _backend(request)
    result = await backend.pair(_address(request))
    return web.json_response({**result.to_dict(), "system": backend.system.key})


async def post_unpair(request: web.Request) -> web.Response:
    await _backend(request).unpair(_address(request))
    return web.json_response({"paired": False})


async def get_services(request: web.Request) -> web.Response:
    return web.json_response(await _backend(request).services(_address(request)))


async def get_char(request: web.Request) -> web.Response:
    data = await _backend(request).read(_address(request), _handle(request))
    return web.json_response({"handle": _handle(request), "value": codec.describe(data)})


async def post_char(request: web.Request) -> web.Response:
    body = await _json_body(request)
    if "value" not in body:
        raise ValueError("Missing 'value'")
    encoding = body.get("encoding", "hex")
    data = codec.encode(str(body["value"]), encoding)
    response = body.get("response")
    if response is not None and not isinstance(response, bool):
        raise ValueError("'response' must be true, false or null")
    await _backend(request).write(_address(request), _handle(request), data, response)
    return web.json_response({"handle": _handle(request), "written": codec.describe(data)})


async def post_notify(request: web.Request) -> web.Response:
    body = await _json_body(request)
    enable = bool(body.get("enable", True))
    backend = _backend(request)
    if enable:
        await backend.start_notify(_address(request), _handle(request))
    else:
        await backend.stop_notify(_address(request), _handle(request))
    return web.json_response({"handle": _handle(request), "notifying": enable})


async def websocket(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    request.app[SOCKETS_KEY].add(ws)
    try:
        async for msg in ws:
            if msg.type == WSMsgType.ERROR:
                break
    finally:
        request.app[SOCKETS_KEY].discard(ws)
    return ws


async def index(_request: web.Request) -> web.FileResponse:
    return web.FileResponse(STATIC_DIR / "index.html")


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

def create_app(backend: Backend, token: Optional[str] = None) -> web.Application:
    app = web.Application(middlewares=[auth_middleware, error_middleware])
    app[BACKEND_KEY] = backend
    app[SOCKETS_KEY] = set()
    app[TOKEN_KEY] = token or ""

    async def on_startup(app: web.Application) -> None:
        backend.set_event_sink(_make_event_sink(app))

    async def on_shutdown(app: web.Application) -> None:
        for ws in list(app[SOCKETS_KEY]):
            await ws.close()
        await backend.close()

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)

    dev = "/api/devices/{address}"
    app.add_routes([
        web.get("/", index),
        web.get("/api/system", get_system),
        web.get("/api/devices", get_devices),
        web.post("/api/scan", post_scan),
        web.post(dev + "/connect", post_connect),
        web.post(dev + "/disconnect", post_disconnect),
        web.post(dev + "/pair", post_pair),
        web.post(dev + "/unpair", post_unpair),
        web.get(dev + "/services", get_services),
        web.get(dev + "/chars/{handle}", get_char),
        web.post(dev + "/chars/{handle}", post_char),
        web.post(dev + "/chars/{handle}/notify", post_notify),
        web.get("/ws", websocket),
        web.static("/static", STATIC_DIR),
    ])
    return app


def make_backend(kind: str, mock_system: Optional[str] = None) -> Backend:
    if kind == "mock":
        return MockBackend(SYSTEMS[mock_system] if mock_system else None)
    if kind in ("auto", "bleak"):
        return BleakBackend(detect_system())
    raise ValueError(f"Unknown backend {kind!r}")


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="BLE pairing and read/write web server")
    parser.add_argument("--host", default="127.0.0.1",
                        help="Address to bind (default 127.0.0.1, local only)")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--backend", choices=["auto", "bleak", "mock"], default="auto",
                        help="'auto'/'bleak' use real Bluetooth; 'mock' simulates devices")
    parser.add_argument("--mock-system", choices=sorted(SYSTEMS),
                        help="With --backend mock, imitate this system's pairing rules")
    parser.add_argument("--token", default=None,
                        help="Require this token (X-Auth-Token header or ?token=) for the API")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.host not in ("127.0.0.1", "localhost", "::1") and not args.token:
        log.warning("Binding to %s without --token lets anyone on the network "
                    "control nearby Bluetooth devices.", args.host)

    backend = make_backend(args.backend, args.mock_system)
    log.info("Bluetooth system: %s (%s), backend %s",
             backend.system.name, backend.system.stack, type(backend).__name__)
    web.run_app(create_app(backend, args.token), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
