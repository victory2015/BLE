"""Convert between user-entered text and the raw bytes sent to / read from GATT."""

from __future__ import annotations

import base64
import binascii

ENCODINGS = ("hex", "utf8", "base64")


def encode(value: str, encoding: str) -> bytes:
    """Turn a string typed in the web UI into bytes for a GATT write."""
    if encoding == "hex":
        cleaned = value.strip().lower()
        if cleaned.startswith("0x"):
            cleaned = cleaned[2:]
        cleaned = "".join(ch for ch in cleaned if ch not in " :-,\t\n")
        if len(cleaned) % 2:
            raise ValueError("Hex value must have an even number of digits")
        try:
            return bytes.fromhex(cleaned)
        except ValueError as exc:
            raise ValueError(f"Invalid hex value: {value!r}") from exc
    if encoding == "utf8":
        return value.encode("utf-8")
    if encoding == "base64":
        try:
            return base64.b64decode(value, validate=True)
        except binascii.Error as exc:
            raise ValueError(f"Invalid base64 value: {value!r}") from exc
    raise ValueError(f"Unknown encoding {encoding!r}; use one of {', '.join(ENCODINGS)}")


def describe(data: bytes) -> dict:
    """Render bytes read from a characteristic in every useful form."""
    try:
        text = data.decode("utf-8")
        if not text.isprintable():
            text = None
    except UnicodeDecodeError:
        text = None
    return {
        "hex": data.hex(" "),
        "utf8": text,
        "base64": base64.b64encode(data).decode("ascii"),
        "bytes": list(data),
        "length": len(data),
        "uint_le": int.from_bytes(data, "little") if 0 < len(data) <= 8 else None,
    }
