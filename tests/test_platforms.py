import pytest

from ble_web import codec
from ble_web.platforms import (
    SYSTEMS,
    ExplicitPairing,
    ImplicitPairing,
    PairingNotSupported,
    detect_system,
    strategy_for,
)


@pytest.mark.parametrize("sys_platform, os_name, expected", [
    ("linux", "Linux", "bluez"),
    ("win32", "Windows", "winrt"),
    ("darwin", "Darwin", "corebluetooth"),
    ("ios", "iOS", "corebluetooth"),
    ("android", "Linux", "android"),
])
def test_detect_system(sys_platform, os_name, expected):
    assert detect_system(sys_platform, os_name).key == expected


def test_detect_unsupported():
    with pytest.raises(RuntimeError):
        detect_system("sunos5", "SunOS")


def test_strategy_choice():
    assert isinstance(strategy_for(SYSTEMS["bluez"]), ExplicitPairing)
    assert isinstance(strategy_for(SYSTEMS["winrt"]), ExplicitPairing)
    assert isinstance(strategy_for(SYSTEMS["corebluetooth"]), ImplicitPairing)


class FakeChar:
    def __init__(self, props, fail=False):
        self.properties = props
        self.fail = fail


class FakeService:
    def __init__(self, chars):
        self.characteristics = chars


class FakeClient:
    def __init__(self, services=()):
        self.services = list(services)
        self.paired = False
        self.unpaired = False
        self.reads = 0

    async def pair(self):
        self.paired = True

    async def unpair(self):
        self.unpaired = True

    async def read_gatt_char(self, char):
        self.reads += 1
        if char.fail:
            raise RuntimeError("Insufficient encryption")
        return b"\x00"


async def test_explicit_pairing_calls_stack():
    client = FakeClient()
    result = await strategy_for(SYSTEMS["bluez"]).pair(client)
    assert client.paired and result.paired and result.method == "explicit"
    await strategy_for(SYSTEMS["bluez"]).unpair(client)
    assert client.unpaired


async def test_implicit_pairing_reads_characteristics():
    client = FakeClient([FakeService([
        FakeChar(["read"]), FakeChar(["write"]), FakeChar(["read"], fail=True)])])
    result = await strategy_for(SYSTEMS["corebluetooth"]).pair(client)
    assert result.method == "implicit" and result.paired
    assert client.reads == 2  # write-only characteristic skipped


async def test_corebluetooth_cannot_unpair():
    with pytest.raises(PairingNotSupported):
        await strategy_for(SYSTEMS["corebluetooth"]).unpair(FakeClient())


@pytest.mark.parametrize("value, encoding, expected", [
    ("01 FF 0a", "hex", b"\x01\xff\x0a"),
    ("0x01ff", "hex", b"\x01\xff"),
    ("aa:bb-cc", "hex", b"\xaa\xbb\xcc"),
    ("hi 你好", "utf8", "hi 你好".encode()),
    ("AQI=", "base64", b"\x01\x02"),
])
def test_codec_encode(value, encoding, expected):
    assert codec.encode(value, encoding) == expected


@pytest.mark.parametrize("value, encoding", [("abc", "hex"), ("zz", "hex"),
                                             ("***", "base64"), ("1", "nope")])
def test_codec_rejects(value, encoding):
    with pytest.raises(ValueError):
        codec.encode(value, encoding)


def test_codec_describe():
    d = codec.describe(b"\x5a")
    assert d["hex"] == "5a" and d["uint_le"] == 90 and d["utf8"] == "Z"
    assert codec.describe(b"\xff\xfe")["utf8"] is None
