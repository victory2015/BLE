"""
Host Bluetooth system detection and per-system pairing strategies.

Each operating system exposes Bluetooth through a different stack, and each
stack handles pairing differently:

  ============  ===============  =====================================================
  System        Stack            Pairing behaviour
  ============  ===============  =====================================================
  Linux         BlueZ (D-Bus)    Explicit ``Pair`` call; bond kept by bluetoothd.
  Windows       WinRT            Explicit pairing ceremony (Just Works / confirm only).
  macOS / iOS   CoreBluetooth    No pairing API. The OS pairs on its own the first
                                 time an encrypted characteristic is accessed.
  Android       python-for-      Explicit ``createBond``.
                android (p4a)
  Mock          in-memory        Simulated, for development and tests.
  ============  ===============  =====================================================

A :class:`PairingStrategy` hides those differences behind one ``pair`` /
``unpair`` interface so the web server never needs to know which system it is
running on.
"""

from __future__ import annotations

import platform
import sys
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:  # pragma: no cover
    from bleak import BleakClient


# ---------------------------------------------------------------------------
# System descriptions
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BluetoothSystem:
    key: str                 # bluez | winrt | corebluetooth | android | mock
    name: str                # human readable
    stack: str               # Bluetooth stack name
    explicit_pairing: bool   # does the stack expose a pair() call?
    can_unpair: bool         # does the stack expose an unpair() call?
    pairing_note: str        # shown in the web UI

    def to_dict(self) -> dict:
        return asdict(self)


SYSTEMS: dict[str, BluetoothSystem] = {
    "bluez": BluetoothSystem(
        key="bluez",
        name="Linux",
        stack="BlueZ (D-Bus)",
        explicit_pairing=True,
        can_unpair=True,
        pairing_note=(
            "Pairs through bluetoothd. Just Works pairing succeeds directly; "
            "passkey pairing needs a registered agent (e.g. bluetoothctl agent on)."
        ),
    ),
    "winrt": BluetoothSystem(
        key="winrt",
        name="Windows",
        stack="WinRT",
        explicit_pairing=True,
        can_unpair=True,
        pairing_note="Uses the WinRT pairing ceremony (confirm-only / Just Works).",
    ),
    "corebluetooth": BluetoothSystem(
        key="corebluetooth",
        name="macOS / iOS",
        stack="CoreBluetooth",
        explicit_pairing=False,
        can_unpair=False,
        pairing_note=(
            "CoreBluetooth has no pairing API. Pairing is triggered by reading an "
            "encrypted characteristic; the OS then shows its own pairing dialog. "
            "Remove a bond in System Settings > Bluetooth."
        ),
    ),
    "android": BluetoothSystem(
        key="android",
        name="Android",
        stack="python-for-android",
        explicit_pairing=True,
        can_unpair=False,
        pairing_note="Pairs with createBond(); unpair from Android Bluetooth settings.",
    ),
    "mock": BluetoothSystem(
        key="mock",
        name="Simulator",
        stack="In-memory mock",
        explicit_pairing=True,
        can_unpair=True,
        pairing_note="Simulated devices, for development without Bluetooth hardware.",
    ),
}


def detect_system(sys_platform: Optional[str] = None,
                  os_name: Optional[str] = None) -> BluetoothSystem:
    """Return the Bluetooth system for the host (or for the given platform names)."""
    sys_platform = sys_platform if sys_platform is not None else sys.platform
    os_name = os_name if os_name is not None else platform.system()

    if sys_platform == "android":
        return SYSTEMS["android"]
    if os_name == "Linux":
        return SYSTEMS["bluez"]
    if os_name == "Windows":
        return SYSTEMS["winrt"]
    if os_name == "Darwin" or sys_platform == "ios":
        return SYSTEMS["corebluetooth"]
    raise RuntimeError(f"Unsupported Bluetooth platform: {os_name} / {sys_platform}")


# ---------------------------------------------------------------------------
# Pairing strategies
# ---------------------------------------------------------------------------

class PairingNotSupported(Exception):
    """The host Bluetooth system cannot perform the requested pairing action."""


@dataclass
class PairResult:
    paired: bool
    method: str     # explicit | implicit | already
    detail: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


class PairingStrategy:
    system: BluetoothSystem

    async def pair(self, client: "BleakClient") -> PairResult:  # pragma: no cover
        raise NotImplementedError

    async def unpair(self, client: "BleakClient") -> None:
        if not self.system.can_unpair:
            raise PairingNotSupported(
                f"{self.system.name} ({self.system.stack}) cannot remove bonds "
                "programmatically. " + self.system.pairing_note
            )
        await client.unpair()


class ExplicitPairing(PairingStrategy):
    """BlueZ, WinRT and Android: the stack exposes a pair() call."""

    def __init__(self, system: BluetoothSystem):
        self.system = system

    async def pair(self, client: "BleakClient") -> PairResult:
        await client.pair()
        return PairResult(paired=True, method="explicit",
                          detail=f"Paired via {self.system.stack}")


class ImplicitPairing(PairingStrategy):
    """
    CoreBluetooth: there is no pair() call. Reading a characteristic that
    requires encryption makes the OS start pairing on its own, so we read every
    readable characteristic until one succeeds after the OS prompt.
    """

    def __init__(self, system: BluetoothSystem):
        self.system = system

    async def pair(self, client: "BleakClient") -> PairResult:
        triggered = 0
        for service in client.services:
            for char in service.characteristics:
                if "read" not in char.properties:
                    continue
                try:
                    await client.read_gatt_char(char)
                    triggered += 1
                except Exception:  # encrypted reads fail until the user accepts
                    continue
        return PairResult(
            paired=triggered > 0,
            method="implicit",
            detail=(
                f"Read {triggered} characteristic(s). If the device needs "
                "encryption, macOS shows its pairing dialog now."
            ),
        )


def strategy_for(system: BluetoothSystem) -> PairingStrategy:
    if system.explicit_pairing:
        return ExplicitPairing(system)
    return ImplicitPairing(system)


def system_info(system: BluetoothSystem) -> dict[str, Any]:
    info = system.to_dict()
    info["python"] = sys.version.split()[0]
    info["os"] = f"{platform.system()} {platform.release()}"
    return info
