import asyncio
import json

import pytest

from ble_web.backend import MockBackend
from ble_web.platforms import SYSTEMS
from ble_web.server import create_app

HR = "AA:BB:CC:00:00:01"
LED = "AA:BB:CC:00:00:02"
LOCK = "AA:BB:CC:00:00:03"


@pytest.fixture
async def client(aiohttp_client):
    backend = MockBackend(notify_interval=0.05)
    return await aiohttp_client(create_app(backend))


async def connect(client, address):
    await client.post("/api/scan", json={"timeout": 1})
    resp = await client.post(f"/api/devices/{address}/connect")
    assert resp.status == 200
    return await resp.json()


async def test_system_and_scan(client):
    system = await (await client.get("/api/system")).json()
    assert system["key"] == "mock" and system["backend"] == "MockBackend"
    assert {s["key"] for s in system["supported_systems"]} >= {"bluez", "winrt", "corebluetooth"}

    devices = await (await client.post("/api/scan", json={"timeout": 1})).json()
    assert {d["address"] for d in devices} == {HR, LED, LOCK}


async def test_scan_timeout_validation(client):
    assert (await client.post("/api/scan", json={"timeout": 999})).status == 400


async def test_unknown_and_not_connected(client):
    assert (await client.post("/api/devices/11:22:33:44:55:66/connect")).status == 404
    await client.post("/api/scan", json={"timeout": 1})
    assert (await client.get(f"/api/devices/{HR}/services")).status == 409


async def test_services_read_write(client):
    info = await connect(client, LED)
    assert info["connected"]

    services = await (await client.get(f"/api/devices/{LED}/services")).json()
    handles = {c["handle"]: c for s in services for c in s["characteristics"]}
    assert "write-without-response" in handles[31]["properties"]

    resp = await client.post(f"/api/devices/{LED}/chars/31",
                             json={"value": "ff 80 00", "encoding": "hex"})
    assert resp.status == 200
    read = await (await client.get(f"/api/devices/{LED}/chars/31")).json()
    assert read["value"]["hex"] == "ff 80 00"

    await client.post(f"/api/devices/{LED}/chars/33", json={"value": "哈囉", "encoding": "utf8"})
    read = await (await client.get(f"/api/devices/{LED}/chars/33")).json()
    assert read["value"]["utf8"] == "哈囉"


async def test_write_errors(client):
    await connect(client, LED)
    bad_hex = await client.post(f"/api/devices/{LED}/chars/31", json={"value": "xyz"})
    assert bad_hex.status == 400
    read_only = await client.post(f"/api/devices/{LED}/chars/2", json={"value": "00"})
    assert read_only.status == 405
    no_wwr = await client.post(f"/api/devices/{LED}/chars/33",
                               json={"value": "00", "response": False})
    assert no_wwr.status == 405
    missing = await client.get(f"/api/devices/{LED}/chars/999")
    assert missing.status == 404


async def test_pairing_unlocks_secure_characteristic(client):
    await connect(client, LOCK)
    denied = await client.get(f"/api/devices/{LOCK}/chars/41")
    assert denied.status == 403

    pair = await (await client.post(f"/api/devices/{LOCK}/pair")).json()
    assert pair["paired"] and pair["method"] == "explicit"
    assert (await client.get(f"/api/devices/{LOCK}/chars/41")).status == 200

    again = await (await client.post(f"/api/devices/{LOCK}/pair")).json()
    assert again["method"] == "already"

    assert (await client.post(f"/api/devices/{LOCK}/unpair")).status == 200
    assert (await client.get(f"/api/devices/{LOCK}/chars/41")).status == 403


async def test_notifications_over_websocket(client):
    await connect(client, HR)
    ws = await client.ws_connect("/ws")
    resp = await client.post(f"/api/devices/{HR}/chars/11/notify", json={"enable": True})
    assert resp.status == 200

    event = None
    async with asyncio.timeout(2):
        while event is None or event.get("type") != "notify":
            event = json.loads((await ws.receive()).data)
    assert event["address"] == HR and event["handle"] == 11
    assert 60 <= event["value"]["bytes"][1] <= 100

    await client.post(f"/api/devices/{HR}/chars/11/notify", json={"enable": False})
    assert (await client.post(f"/api/devices/{HR}/chars/14/notify",
                              json={"enable": True})).status == 405
    await ws.close()


async def test_corebluetooth_rules(aiohttp_client):
    client = await aiohttp_client(create_app(MockBackend(SYSTEMS["corebluetooth"])))
    await connect(client, LOCK)
    pair = await (await client.post(f"/api/devices/{LOCK}/pair")).json()
    assert pair["method"] == "implicit"
    assert (await client.post(f"/api/devices/{LOCK}/unpair")).status == 501


async def test_token_required(aiohttp_client):
    client = await aiohttp_client(create_app(MockBackend(), token="s3cret"))
    assert (await client.get("/api/system")).status == 401
    assert (await client.get("/api/system", headers={"X-Auth-Token": "s3cret"})).status == 200
    assert (await client.get("/api/system?token=s3cret")).status == 200
    assert (await client.get("/")).status == 200  # page itself is public


async def test_index_served(client):
    resp = await client.get("/")
    assert resp.status == 200 and "BLE" in await resp.text()
