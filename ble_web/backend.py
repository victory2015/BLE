"""
Bluetooth backends used by the web server.

* :class:`BleakBackend` talks to real hardware through `bleak`, which wraps
  BlueZ (Linux), WinRT (Windows), CoreBluetooth (macOS) and Android.
* :class:`MockBackend` simulates a few devices so the server and UI can be
  developed and tested without a Bluetooth adapter.

Characteristics are addressed by their GATT *handle* (an int), because the
same UUID may appear in more than one service.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Callable, Optional

from .platforms import (
    SYSTEMS,
    BluetoothSystem,
    PairingNotSupported,
    PairResult,
    detect_system,
    strategy_for,
)

log = logging.getLogger(__name__)

EventSink = Callable[[dict], None]


class DeviceError(Exception):
    """A request about a device failed (unknown device, not connected, ...)."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass
class DeviceInfo:
    address: str
    name: Optional[str]
    rssi: Optional[int] = None
    connected: bool = False
    paired: bool = False
    service_uuids: list[str] = field(default_factory=list)
    manufacturer_ids: list[int] = field(default_factory=list)
    last_seen: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {
            "address": self.address,
            "name": self.name,
            "rssi": self.rssi,
            "connected": self.connected,
            "paired": self.paired,
            "service_uuids": self.service_uuids,
            "manufacturer_ids": self.manufacturer_ids,
            "last_seen": self.last_seen,
        }


class Backend(ABC):
    system: BluetoothSystem

    def __init__(self) -> None:
        self._sink: EventSink = lambda event: None
        self._devices: dict[str, DeviceInfo] = {}

    def set_event_sink(self, sink: EventSink) -> None:
        self._sink = sink

    def emit(self, event: dict) -> None:
        self._sink(event)

    # -- device registry ---------------------------------------------------

    def devices(self) -> list[dict]:
        return [d.to_dict() for d in sorted(
            self._devices.values(),
            key=lambda d: (not d.connected, -(d.rssi or -200)),
        )]

    def device(self, address: str) -> DeviceInfo:
        key = self._key(address)
        if key not in self._devices:
            raise DeviceError(f"Unknown device {address}; scan first", status=404)
        return self._devices[key]

    @staticmethod
    def _key(address: str) -> str:
        return address.upper()

    # -- operations ----------------------------------------------------------

    @abstractmethod
    async def scan(self, timeout: float) -> list[dict]: ...

    @abstractmethod
    async def connect(self, address: str) -> dict: ...

    @abstractmethod
    async def disconnect(self, address: str) -> dict: ...

    @abstractmethod
    async def pair(self, address: str) -> PairResult: ...

    @abstractmethod
    async def unpair(self, address: str) -> None: ...

    @abstractmethod
    async def services(self, address: str) -> list[dict]: ...

    @abstractmethod
    async def read(self, address: str, handle: int) -> bytes: ...

    @abstractmethod
    async def write(self, address: str, handle: int, data: bytes,
                    response: Optional[bool]) -> None: ...

    @abstractmethod
    async def start_notify(self, address: str, handle: int) -> None: ...

    @abstractmethod
    async def stop_notify(self, address: str, handle: int) -> None: ...

    async def close(self) -> None:
        for info in list(self._devices.values()):
            if info.connected:
                try:
                    await self.disconnect(info.address)
                except Exception:  # pragma: no cover - best effort on shutdown
                    pass


# ===========================================================================
# Real hardware via bleak
# ===========================================================================

class BleakBackend(Backend):
    def __init__(self, system: Optional[BluetoothSystem] = None):
        super().__init__()
        self.system = system or detect_system()
        self._strategy = strategy_for(self.system)
        self._ble_devices: dict = {}   # key -> bleak BLEDevice
        self._clients: dict = {}       # key -> BleakClient
        self._lock = asyncio.Lock()

    def _client(self, address: str):
        client = self._clients.get(self._key(address))
        if client is None or not client.is_connected:
            raise DeviceError(f"{address} is not connected", status=409)
        return client

    def _char(self, client, handle: int):
        char = client.services.get_characteristic(handle)
        if char is None:
            raise DeviceError(f"No characteristic with handle {handle}", status=404)
        return char

    async def scan(self, timeout: float) -> list[dict]:
        from bleak import BleakScanner

        async with self._lock:
            try:
                found = await BleakScanner.discover(timeout=timeout, return_adv=True)
            except Exception as exc:
                raise DeviceError(f"Scan failed ({self.system.stack}): {exc}",
                                  status=503) from exc
        for device, adv in found.values():
            key = self._key(device.address)
            self._ble_devices[key] = device
            info = self._devices.get(key) or DeviceInfo(device.address, None)
            info.name = adv.local_name or device.name or info.name
            info.rssi = adv.rssi
            info.service_uuids = list(adv.service_uuids)
            info.manufacturer_ids = list(adv.manufacturer_data)
            info.last_seen = time.time()
            self._devices[key] = info
        return self.devices()

    async def connect(self, address: str) -> dict:
        from bleak import BleakClient

        info = self.device(address)
        key = self._key(address)
        existing = self._clients.get(key)
        if existing is not None and existing.is_connected:
            return info.to_dict()

        def on_disconnect(_client) -> None:
            info.connected = False
            self.emit({"type": "disconnected", "address": info.address})

        target = self._ble_devices.get(key, info.address)
        client = BleakClient(target, disconnected_callback=on_disconnect)
        try:
            await client.connect()
        except Exception as exc:
            raise DeviceError(f"Connect failed: {exc}", status=502) from exc
        self._clients[key] = client
        info.connected = True
        self.emit({"type": "connected", "address": info.address})
        return info.to_dict()

    async def disconnect(self, address: str) -> dict:
        info = self.device(address)
        client = self._clients.pop(self._key(address), None)
        if client is not None:
            await client.disconnect()
        info.connected = False
        return info.to_dict()

    async def pair(self, address: str) -> PairResult:
        info = self.device(address)
        client = self._client(address)
        try:
            result = await self._strategy.pair(client)
        except PairingNotSupported:
            raise
        except Exception as exc:
            raise DeviceError(f"Pairing failed: {exc}", status=502) from exc
        info.paired = result.paired
        return result

    async def unpair(self, address: str) -> None:
        info = self.device(address)
        client = self._client(address)
        try:
            await self._strategy.unpair(client)
        except PairingNotSupported:
            raise
        except Exception as exc:
            raise DeviceError(f"Unpair failed: {exc}", status=502) from exc
        info.paired = False

    async def services(self, address: str) -> list[dict]:
        client = self._client(address)
        return [
            {
                "uuid": svc.uuid,
                "handle": svc.handle,
                "description": svc.description,
                "characteristics": [
                    {
                        "uuid": ch.uuid,
                        "handle": ch.handle,
                        "description": ch.description,
                        "properties": list(ch.properties),
                    }
                    for ch in svc.characteristics
                ],
            }
            for svc in client.services
        ]

    async def read(self, address: str, handle: int) -> bytes:
        client = self._client(address)
        try:
            return bytes(await client.read_gatt_char(self._char(client, handle)))
        except DeviceError:
            raise
        except Exception as exc:
            raise DeviceError(f"Read failed: {exc}", status=502) from exc

    async def write(self, address: str, handle: int, data: bytes,
                    response: Optional[bool]) -> None:
        client = self._client(address)
        try:
            await client.write_gatt_char(self._char(client, handle), data, response=response)
        except DeviceError:
            raise
        except Exception as exc:
            raise DeviceError(f"Write failed: {exc}", status=502) from exc

    async def start_notify(self, address: str, handle: int) -> None:
        client = self._client(address)
        char = self._char(client, handle)
        dev = self.device(address)

        def callback(_char, data: bytearray) -> None:
            self.emit({"type": "notify", "address": dev.address,
                       "handle": handle, "uuid": char.uuid, "data": bytes(data)})

        try:
            await client.start_notify(char, callback)
        except Exception as exc:
            raise DeviceError(f"Subscribe failed: {exc}", status=502) from exc

    async def stop_notify(self, address: str, handle: int) -> None:
        client = self._client(address)
        await client.stop_notify(self._char(client, handle))


# ===========================================================================
# Simulated devices
# ===========================================================================

@dataclass
class MockChar:
    uuid: str
    handle: int
    description: str
    properties: list[str]
    value: bytes = b""
    secure: bool = False                       # reading requires pairing
    generator: Optional[Callable[[], bytes]] = None


@dataclass
class MockService:
    uuid: str
    handle: int
    description: str
    chars: list[MockChar]


def _u16(short: int) -> str:
    return f"0000{short:04x}-0000-1000-8000-00805f9b34fb"


def _heart_rate() -> bytes:
    return bytes([0x00, random.randint(60, 100)])


def _default_mock_devices() -> list[tuple[DeviceInfo, list[MockService]]]:
    return [
        (
            DeviceInfo("AA:BB:CC:00:00:01", "Mock Heart Rate", rssi=-48,
                       service_uuids=[_u16(0x180D)], manufacturer_ids=[0x0059]),
            [
                MockService(_u16(0x180D), 10, "Heart Rate", [
                    MockChar(_u16(0x2A37), 11, "Heart Rate Measurement", ["notify"],
                             generator=_heart_rate),
                    MockChar(_u16(0x2A38), 14, "Body Sensor Location", ["read"], b"\x01"),
                ]),
                MockService(_u16(0x180F), 20, "Battery Service", [
                    MockChar(_u16(0x2A19), 21, "Battery Level", ["read", "notify"], b"\x5a"),
                ]),
            ],
        ),
        (
            DeviceInfo("AA:BB:CC:00:00:02", "Mock LED Controller", rssi=-63,
                       manufacturer_ids=[0x004C]),
            [
                MockService(_u16(0x180A), 1, "Device Information", [
                    MockChar(_u16(0x2A29), 2, "Manufacturer Name String", ["read"],
                             b"BLE Web Demo"),
                ]),
                MockService("6e400001-b5a3-f393-e0a9-e50e24dcca9e", 30, "LED Control", [
                    MockChar("6e400002-b5a3-f393-e0a9-e50e24dcca9e", 31, "LED Color (RGB)",
                             ["read", "write", "write-without-response"], b"\x00\x00\x00"),
                    MockChar("6e400003-b5a3-f393-e0a9-e50e24dcca9e", 33, "Text Message",
                             ["read", "write"], b"hello"),
                ]),
            ],
        ),
        (
            DeviceInfo("AA:BB:CC:00:00:03", "Mock Secure Lock", rssi=-75),
            [
                MockService("0000fff0-0000-1000-8000-00805f9b34fb", 40, "Secure Lock", [
                    MockChar("0000fff1-0000-1000-8000-00805f9b34fb", 41, "Lock State",
                             ["read", "write"], b"\x01", secure=True),
                ]),
            ],
        ),
    ]


class MockBackend(Backend):
    """In-memory devices. ``secure`` characteristics need pairing before access."""

    def __init__(self, system: Optional[BluetoothSystem] = None,
                 notify_interval: float = 1.0):
        super().__init__()
        self.system = system or SYSTEMS["mock"]
        self._strategy_explicit = self.system.explicit_pairing
        self._gatt: dict[str, list[MockService]] = {}
        self._notify_tasks: dict[tuple[str, int], asyncio.Task] = {}
        self._interval = notify_interval
        for info, services in _default_mock_devices():
            self._gatt[self._key(info.address)] = services

    def _connected(self, address: str) -> DeviceInfo:
        info = self.device(address)
        if not info.connected:
            raise DeviceError(f"{address} is not connected", status=409)
        return info

    def _char(self, address: str, handle: int) -> MockChar:
        for svc in self._gatt[self._key(address)]:
            for ch in svc.chars:
                if ch.handle == handle:
                    return ch
        raise DeviceError(f"No characteristic with handle {handle}", status=404)

    async def scan(self, timeout: float) -> list[dict]:
        await asyncio.sleep(min(timeout, 0.2))
        for info, _ in _default_mock_devices():
            key = self._key(info.address)
            existing = self._devices.get(key)
            if existing is None:
                self._devices[key] = info
            else:
                existing.rssi = info.rssi + random.randint(-4, 4)
                existing.last_seen = time.time()
        return self.devices()

    async def connect(self, address: str) -> dict:
        info = self.device(address)
        info.connected = True
        self.emit({"type": "connected", "address": info.address})
        return info.to_dict()

    async def disconnect(self, address: str) -> dict:
        info = self.device(address)
        for key in [k for k in self._notify_tasks if k[0] == self._key(address)]:
            self._notify_tasks.pop(key).cancel()
        info.connected = False
        self.emit({"type": "disconnected", "address": info.address})
        return info.to_dict()

    async def pair(self, address: str) -> PairResult:
        info = self._connected(address)
        if info.paired:
            return PairResult(paired=True, method="already", detail="Already bonded")
        info.paired = True
        method = "explicit" if self._strategy_explicit else "implicit"
        return PairResult(paired=True, method=method,
                          detail=f"Simulated pairing ({self.system.stack})")

    async def unpair(self, address: str) -> None:
        info = self._connected(address)
        if not self.system.can_unpair:
            raise PairingNotSupported(self.system.pairing_note)
        info.paired = False

    async def services(self, address: str) -> list[dict]:
        self._connected(address)
        return [
            {
                "uuid": svc.uuid,
                "handle": svc.handle,
                "description": svc.description,
                "characteristics": [
                    {"uuid": ch.uuid, "handle": ch.handle,
                     "description": ch.description, "properties": ch.properties}
                    for ch in svc.chars
                ],
            }
            for svc in self._gatt[self._key(address)]
        ]

    def _check_secure(self, info: DeviceInfo, ch: MockChar) -> None:
        if ch.secure and not info.paired:
            raise DeviceError("Insufficient authentication: pair with the device first",
                              status=403)

    async def read(self, address: str, handle: int) -> bytes:
        info = self._connected(address)
        ch = self._char(address, handle)
        if "read" not in ch.properties:
            raise DeviceError(f"Characteristic {ch.uuid} is not readable", status=405)
        self._check_secure(info, ch)
        return ch.generator() if ch.generator else ch.value

    async def write(self, address: str, handle: int, data: bytes,
                    response: Optional[bool]) -> None:
        info = self._connected(address)
        ch = self._char(address, handle)
        allowed = {"write", "write-without-response"} & set(ch.properties)
        if not allowed:
            raise DeviceError(f"Characteristic {ch.uuid} is not writable", status=405)
        if response is False and "write-without-response" not in allowed:
            raise DeviceError("Characteristic does not support write without response",
                              status=405)
        self._check_secure(info, ch)
        ch.value = data

    async def start_notify(self, address: str, handle: int) -> None:
        info = self._connected(address)
        ch = self._char(address, handle)
        if not {"notify", "indicate"} & set(ch.properties):
            raise DeviceError(f"Characteristic {ch.uuid} does not notify", status=405)
        key = (self._key(address), handle)
        if key in self._notify_tasks:
            return

        async def pump() -> None:
            while True:
                await asyncio.sleep(self._interval)
                data = ch.generator() if ch.generator else ch.value
                self.emit({"type": "notify", "address": info.address,
                           "handle": handle, "uuid": ch.uuid, "data": data})

        self._notify_tasks[key] = asyncio.create_task(pump())

    async def stop_notify(self, address: str, handle: int) -> None:
        self._connected(address)
        task = self._notify_tasks.pop((self._key(address), handle), None)
        if task:
            task.cancel()

    async def close(self) -> None:
        for task in self._notify_tasks.values():
            task.cancel()
        self._notify_tasks.clear()
        await super().close()
