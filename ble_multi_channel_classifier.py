#!/usr/bin/env python3
"""
BLE Multi-Channel Receiver and Classifier

Simultaneously receives BLE advertising messages across multiple HCI adapters,
assigning each adapter to a BLE advertising channel (37, 38, 39) and
classifying every packet by channel, event type, and content.

BLE Advertising Channels
------------------------
  Channel 37:  2402 MHz  (between Wi-Fi ch 1 and ch 6)
  Channel 38:  2426 MHz  (between Wi-Fi ch 6 and ch 11)
  Channel 39:  2480 MHz  (above Wi-Fi ch 11)

Usage
-----
  sudo python3 ble_multi_channel_classifier.py
  sudo python3 ble_multi_channel_classifier.py --adapters 0,1,2
  sudo python3 ble_multi_channel_classifier.py --duration 60 --verbose
"""

import argparse
import logging
import os
import queue
import struct
import sys
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import List, Optional

try:
    import bluetooth._bluetooth as bluez
except ImportError:
    print("Error: PyBluez is not installed. Run: pip install PyBluez")
    sys.exit(1)

# ---------------------------------------------------------------------------
# HCI / BLE constants
# ---------------------------------------------------------------------------

LE_META_EVENT = 0x3E
OGF_LE_CTL = 0x08
OCF_LE_SET_SCAN_PARAMETERS = 0x000B
OCF_LE_SET_SCAN_ENABLE = 0x000C
EVT_LE_ADVERTISING_REPORT = 0x02

ADV_IND = 0x00           # Connectable undirected
ADV_DIRECT_IND = 0x01    # Connectable directed
ADV_SCAN_IND = 0x02      # Scannable undirected
ADV_NONCONN_IND = 0x03   # Non-connectable undirected
ADV_SCAN_RSP = 0x04      # Scan response

ADV_TYPE_NAMES = {
    ADV_IND: "ADV_IND",
    ADV_DIRECT_IND: "ADV_DIRECT_IND",
    ADV_SCAN_IND: "ADV_SCAN_IND",
    ADV_NONCONN_IND: "ADV_NONCONN_IND",
    ADV_SCAN_RSP: "SCAN_RSP",
}

AD_TYPE_FLAGS = 0x01
AD_TYPE_INCOMPLETE_UUID16 = 0x02
AD_TYPE_COMPLETE_UUID16 = 0x03
AD_TYPE_SHORT_LOCAL_NAME = 0x08
AD_TYPE_COMPLETE_LOCAL_NAME = 0x09
AD_TYPE_TX_POWER = 0x0A
AD_TYPE_MANUFACTURER = 0xFF

BLE_ADV_CHANNELS = {37: 2402, 38: 2426, 39: 2480}

MANUFACTURER_IDS = {
    0x004C: "Apple",
    0x0006: "Microsoft",
    0x0075: "Samsung",
    0x00E0: "Google",
    0x0059: "Nordic",
    0x0499: "Ruuvi",
    0x0171: "Amazon",
    0x0157: "Garmin",
    0x01D7: "Tile",
}

SERVICE_UUIDS_16 = {
    0x1800: "Generic Access",
    0x1801: "Generic Attribute",
    0x180A: "Device Information",
    0x180D: "Heart Rate",
    0x180F: "Battery",
    0x1812: "HID",
    0xFE95: "Xiaomi",
    0xFEAA: "Eddystone",
    0xFE9F: "Google Nearby",
    0xFD6F: "COVID ExN",
}


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class BLEMessage:
    """A parsed BLE advertising report."""
    adapter_id: int
    channel: int
    timestamp: float
    bdaddr: str
    bdaddr_type: int
    event_type: int
    rssi: int
    raw_data: bytes
    local_name: Optional[str] = None
    manufacturer_id: Optional[int] = None
    manufacturer_data: Optional[bytes] = None
    service_uuids: List[int] = field(default_factory=list)
    tx_power: Optional[int] = None
    flags: Optional[int] = None
    category: str = "Unknown"

    @property
    def event_type_name(self) -> str:
        return ADV_TYPE_NAMES.get(self.event_type, f"0x{self.event_type:02x}")

    @property
    def manufacturer_name(self) -> str:
        if self.manufacturer_id is None:
            return ""
        return MANUFACTURER_IDS.get(self.manufacturer_id, f"0x{self.manufacturer_id:04x}")

    @property
    def channel_freq(self) -> int:
        return BLE_ADV_CHANNELS.get(self.channel, 0)


# ---------------------------------------------------------------------------
# Classifier
# ---------------------------------------------------------------------------

class ChannelClassifier:
    """Classify a BLEMessage into a human-readable category."""

    SERVICE_CATEGORIES = {
        0x180D: "Heart Rate",
        0x1812: "HID",
        0x180F: "Battery",
        0xFE95: "Xiaomi",
        0xFD6F: "COVID ExN",
    }
    TYPE_CATEGORIES = {
        ADV_SCAN_RSP: "Scan Response",
        ADV_IND: "Connectable",
        ADV_NONCONN_IND: "Non-Connectable",
        ADV_SCAN_IND: "Scannable",
        ADV_DIRECT_IND: "Directed",
    }

    def classify(self, msg: BLEMessage) -> str:
        data = msg.manufacturer_data or b""
        if msg.manufacturer_id == 0x004C and data[:2] == b"\x02\x15":
            return "iBeacon"
        if 0xFEAA in msg.service_uuids:
            return "Eddystone"
        if msg.manufacturer_id in MANUFACTURER_IDS:
            return MANUFACTURER_IDS[msg.manufacturer_id]
        for uuid in msg.service_uuids:
            if uuid in self.SERVICE_CATEGORIES:
                return self.SERVICE_CATEGORIES[uuid]
        if msg.local_name:
            return "Named Device"
        return self.TYPE_CATEGORIES.get(msg.event_type, "Other")


# ---------------------------------------------------------------------------
# Per-channel statistics
# ---------------------------------------------------------------------------

class ChannelStats:
    """Thread-safe statistics bucket for one BLE advertising channel."""

    def __init__(self, channel: int):
        self.channel = channel
        self.total = 0
        self.by_category: dict = defaultdict(int)
        self.by_event_type: dict = defaultdict(int)
        self.devices: set = set()
        self._lock = threading.Lock()

    def record(self, msg: BLEMessage) -> None:
        with self._lock:
            self.total += 1
            self.by_category[msg.category] += 1
            self.by_event_type[msg.event_type_name] += 1
            self.devices.add(msg.bdaddr)


# ---------------------------------------------------------------------------
# Per-adapter scanner thread
# ---------------------------------------------------------------------------

class BLEChannelScanner(threading.Thread):
    """
    Opens one HCI adapter, enables LE scanning, and pushes parsed BLEMessage
    objects into a shared queue.

      hci0 -> Channel 37,  hci1 -> Channel 38,  hci2 -> Channel 39,
      hciN -> Channel 37 + (N % 3)
    """

    ADAPTER_CHANNEL_MAP = {0: 37, 1: 38, 2: 39}

    def __init__(self, adapter_id: int, out_queue: queue.Queue,
                 stop_event: threading.Event, active_scan: bool = True):
        super().__init__(name=f"Scanner-hci{adapter_id}", daemon=True)
        self.adapter_id = adapter_id
        self.channel = self.ADAPTER_CHANNEL_MAP.get(adapter_id, 37 + adapter_id % 3)
        self.out_queue = out_queue
        self.stop_event = stop_event
        self.active_scan = active_scan
        self.sock = None
        self.error: Optional[Exception] = None
        self.packets_rx = 0

    def _set_scan_params(self) -> None:
        scan_type = 0x01 if self.active_scan else 0x00
        cmd = struct.pack("<BHHBB", scan_type, 0x0010, 0x0010, 0x00, 0x00)
        bluez.hci_send_cmd(self.sock, OGF_LE_CTL, OCF_LE_SET_SCAN_PARAMETERS, cmd)

    def _scan_enable(self, enable: bool) -> None:
        cmd = struct.pack("<BB", 0x01 if enable else 0x00, 0x00)
        bluez.hci_send_cmd(self.sock, OGF_LE_CTL, OCF_LE_SET_SCAN_ENABLE, cmd)

    def _setup_filter(self) -> None:
        flt = bluez.hci_filter_new()
        bluez.hci_filter_all_events(flt)
        bluez.hci_filter_set_ptype(flt, bluez.HCI_EVENT_PKT)
        self.sock.setsockopt(bluez.SOL_HCI, bluez.HCI_FILTER, flt)

    def run(self) -> None:
        try:
            self.sock = bluez.hci_open_dev(self.adapter_id)
            self._set_scan_params()
            self._scan_enable(True)
            self._setup_filter()
            self.sock.settimeout(1.0)
            logging.info("hci%d scanning -- BLE Channel %d (%d MHz)",
                         self.adapter_id, self.channel, BLE_ADV_CHANNELS[self.channel])
            while not self.stop_event.is_set():
                try:
                    pkt = self.sock.recv(255)
                except OSError:
                    continue
                self.packets_rx += 1
                for msg in self.parse_hci_packet(pkt):
                    self.out_queue.put(msg)
        except Exception as exc:
            self.error = exc
            logging.error("hci%d fatal error: %s", self.adapter_id, exc)
        finally:
            if self.sock:
                try:
                    self._scan_enable(False)
                    self.sock.close()
                except Exception:
                    pass

    def parse_hci_packet(self, pkt: bytes) -> List[BLEMessage]:
        if len(pkt) < 4 or pkt[1] != LE_META_EVENT or pkt[3] != EVT_LE_ADVERTISING_REPORT:
            return []
        return self._parse_adv_report(pkt[4:])

    def _parse_adv_report(self, payload: bytes) -> List[BLEMessage]:
        if not payload:
            return []
        messages: List[BLEMessage] = []
        offset = 1
        for _ in range(payload[0]):
            if offset + 9 > len(payload):
                break
            event_type = payload[offset]
            bdaddr_type = payload[offset + 1]
            bdaddr = ":".join("%02x" % b for b in reversed(payload[offset + 2: offset + 8]))
            data_len = payload[offset + 8]
            offset += 9
            if offset + data_len > len(payload):
                break
            ad_data = payload[offset: offset + data_len]
            offset += data_len
            rssi = struct.unpack("b", payload[offset: offset + 1])[0] if offset < len(payload) else -127
            offset += 1
            msg = BLEMessage(self.adapter_id, self.channel, time.time(), bdaddr,
                             bdaddr_type, event_type, rssi, bytes(ad_data))
            parse_ad_structures(msg, ad_data)
            messages.append(msg)
        return messages


def parse_ad_structures(msg: BLEMessage, data: bytes) -> None:
    """Walk AD structures and populate msg fields."""
    i = 0
    while i < len(data):
        length = data[i]
        i += 1
        if length == 0 or i + length > len(data):
            break
        ad_type, value = data[i], data[i + 1: i + length]
        i += length
        if ad_type == AD_TYPE_FLAGS and value:
            msg.flags = value[0]
        elif ad_type in (AD_TYPE_SHORT_LOCAL_NAME, AD_TYPE_COMPLETE_LOCAL_NAME):
            msg.local_name = bytes(value).decode("utf-8", errors="replace")
        elif ad_type == AD_TYPE_TX_POWER and value:
            msg.tx_power = struct.unpack("b", value[:1])[0]
        elif ad_type in (AD_TYPE_INCOMPLETE_UUID16, AD_TYPE_COMPLETE_UUID16):
            for j in range(0, len(value) - 1, 2):
                msg.service_uuids.append(struct.unpack("<H", value[j: j + 2])[0])
        elif ad_type == AD_TYPE_MANUFACTURER and len(value) >= 2:
            msg.manufacturer_id = struct.unpack("<H", value[:2])[0]
            msg.manufacturer_data = bytes(value[2:])


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------

class BLEMultiChannelClassifier:
    """Runs one scanner per adapter, classifies messages, and keeps per-channel stats."""

    def __init__(self, adapter_ids: List[int], active_scan: bool = True):
        self.adapter_ids = adapter_ids
        self.active_scan = active_scan
        self._queue: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._classifier = ChannelClassifier()
        self.scanners: List[BLEChannelScanner] = []
        self.stats: dict = {}

    def start(self) -> None:
        for aid in self.adapter_ids:
            s = BLEChannelScanner(aid, self._queue, self._stop, self.active_scan)
            self.stats.setdefault(s.channel, ChannelStats(s.channel))
            self.scanners.append(s)
            s.start()

    def stop(self) -> None:
        self._stop.set()
        for s in self.scanners:
            s.join(timeout=3.0)

    def run(self, duration: Optional[float] = None) -> None:
        deadline = time.time() + duration if duration else None
        try:
            while not (deadline and time.time() >= deadline):
                try:
                    msg = self._queue.get(timeout=0.5)
                except queue.Empty:
                    continue
                msg.category = self._classifier.classify(msg)
                self.stats[msg.channel].record(msg)
                self._print_message(msg)
        except KeyboardInterrupt:
            print("\nInterrupted.")

    @staticmethod
    def _print_message(msg: BLEMessage) -> None:
        ts = time.strftime("%H:%M:%S", time.localtime(msg.timestamp))
        name = f' "{msg.local_name}"' if msg.local_name else ""
        mfr = f"  MFR:{msg.manufacturer_name}" if msg.manufacturer_id is not None else ""
        svc = ""
        if msg.service_uuids:
            svc = "  SVC:[" + ", ".join(SERVICE_UUIDS_16.get(u, f"0x{u:04x}")
                                         for u in msg.service_uuids) + "]"
        print(f"[CH{msg.channel}|{msg.channel_freq}MHz] {ts}  {msg.bdaddr}{name}"
              f"  {msg.event_type_name:<15}  {msg.category:<16}  RSSI:{msg.rssi:+4d}dBm{mfr}{svc}")

    def print_summary(self) -> None:
        sep = "=" * 72
        print(f"\n{sep}\n  BLE MULTI-CHANNEL CLASSIFICATION SUMMARY\n{sep}")
        for ch in sorted(self.stats):
            st = self.stats[ch]
            print(f"\n  Channel {ch}  ({BLE_ADV_CHANNELS.get(ch, '?')} MHz)"
                  f"  --  {st.total} packets,  {len(st.devices)} unique devices")
            print("  " + "-" * 52)
            if st.by_category:
                print("  By Category:")
                for cat, cnt in sorted(st.by_category.items(), key=lambda x: -x[1]):
                    print(f"    {cat:<20} {cnt:>6}  {'#' * min(cnt, 30)}")
            if st.by_event_type:
                print("  By Event Type:")
                for etype, cnt in sorted(st.by_event_type.items(), key=lambda x: -x[1]):
                    print(f"    {etype:<20} {cnt:>6}")
        print(f"\n{sep}\n  Scanner Health:")
        for s in self.scanners:
            status = "OK" if s.error is None else f"ERROR: {s.error}"
            print(f"    hci{s.adapter_id} -> CH{s.channel}: {s.packets_rx} raw HCI packets  [{status}]")
        print()


def detect_adapters() -> List[int]:
    found = []
    for i in range(8):
        try:
            bluez.hci_open_dev(i).close()
            found.append(i)
        except Exception:
            pass
    return found


def main() -> None:
    parser = argparse.ArgumentParser(description="BLE Multi-Channel Receiver and Classifier")
    parser.add_argument("--adapters", help="Comma-separated HCI adapter IDs (default: auto-detect)")
    parser.add_argument("--duration", type=float, help="Scan duration in seconds (default: until Ctrl+C)")
    parser.add_argument("--passive", action="store_true", help="Passive scanning (no SCAN_REQ)")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s: %(message)s")
    if os.geteuid() != 0:
        logging.warning("Not running as root -- raw HCI scanning usually needs sudo.")

    if args.adapters:
        adapter_ids = [int(x) for x in args.adapters.split(",")]
    else:
        adapter_ids = detect_adapters()
        if not adapter_ids:
            logging.error("No HCI adapters found.")
            sys.exit(1)

    channels = [BLEChannelScanner.ADAPTER_CHANNEL_MAP.get(i, 37 + i % 3) for i in adapter_ids]
    print(f"\nAdapters {adapter_ids} -> channels {channels}  "
          f"(37=2402 MHz, 38=2426 MHz, 39=2480 MHz)\n")

    manager = BLEMultiChannelClassifier(adapter_ids, active_scan=not args.passive)
    try:
        manager.start()
        manager.run(duration=args.duration)
    finally:
        manager.stop()
        manager.print_summary()


if __name__ == "__main__":
    main()
