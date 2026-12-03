"""Reviewed epdiy.cn protocol for the observed v1.10-gr5513 firmware.

Authoritative sequence: local successful epdiy.cn Golden Trace, sanitized fixture
sender/fixtures/epdiy_success.sanitized.json. RLE implementation originally adapted
from AgentMing/zkc42v-ai-usage. No automatic protocol fallback.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from sender.rle_codec import decode, encode_chunks

SERVICE_UUID = "62750001-d828-918d-fb46-b6c11c675aec"
DATA_UUID = "62750002-d828-918d-fb46-b6c11c675aec"
VERSION_UUID = "62750003-d828-918d-fb46-b6c11c675aec"
FIRMWARE = "v1.10-gr5513"
PROTOCOL_ID = "epdiy-gr5513-golden-v1"
INIT = b"\x01"  # Seller upload path: initialize the stored model; never change it.
SET_SLOT = b"\x31\x00\x00"
DISPLAY_SLOT = b"\x31\x01\x00"  # Seller's post-upload/select-for-display slot-0 command.
REFRESH = b"\x05"
DRIVERS = {0x02: "4.2 BWR SSD1619", 0x03: "4.2 BWR UC8176", 0x16: "4.2 BWR SSD1683"}


class ProtocolError(ValueError):
    pass


def validate_gatt(services, version):
    if version != FIRMWARE:
        raise ProtocolError("Firmware differs from the read-only probe; do not try another protocol automatically")
    return data_characteristic(services)


def data_characteristic(services):
    service = services.get_service(SERVICE_UUID)
    if service is None:
        raise ProtocolError("Expected EPD service is absent")
    data = [item for item in service.characteristics if item.uuid.lower() == DATA_UUID]
    if len(data) != 1 or not {"write", "write-without-response", "notify"}.issubset(data[0].properties):
        raise ProtocolError("Expected unique Write/Write-Without-Response/Notify data characteristic is absent")
    return data[0]


def image_packets(plane, *, red, value_limit, rle_supported):
    if rle_supported is not True or not 20 <= value_limit <= 244:
        raise ProtocolError("Unverified image packet limits/capabilities")
    # Golden Trace uses a 244-byte value: command+flag+242 RLE bytes.
    for index, chunk in enumerate(encode_chunks(plane, limit=value_limit - 2)):
        flag = 4 | (1 if red else 0) | (2 if index == 0 else 0)
        yield bytes((0x30, flag)) + chunk


def image_response_modes(packet_count):
    """Golden Trace: ten no-response writes, then one response; reset per plane."""
    for index in range(packet_count):
        yield (index + 1) % 11 == 0


def rle_decode(data, maximum=256):
    try:
        return decode(data, maximum=maximum)
    except ValueError as exc:
        raise ProtocolError("Malformed or oversized notification RLE") from exc


@dataclass
class SessionState:
    driver_id: int | None = None
    value_limit: int | None = None
    rle_supported: bool | None = None
    sid: str | None = field(default=None, repr=False)
    error: str | None = None
    notification_count: int = 0
    unknown_notifications: int = 0
    slot_count: int | None = None
    slot_used_mask: str | None = None
    selected_slot: int | None = None
    slot_notification_shape: list[str] | None = None
    clock_supported: bool | None = None
    slot_update_count: int = 0
    mtu_update_count: int = 0
    sid_update_count: int = 0
    battery_voltage_mv: int | None = None
    battery_collected_at: str | None = None
    battery_device_time: str | None = None
    battery_status: str = "unavailable"
    _pending: bytearray | None = field(default=None, repr=False)
    _length: int = 0
    _configuration: bool = False
    _rle: bool = False

    def feed(self, data):
        try:
            self._feed(bytes(data))
        except (ValueError, IndexError) as exc:
            self.error = str(exc) if isinstance(exc, ProtocolError) else "Malformed notification"

    def _feed(self, data):
        index = self.notification_count
        self.notification_count += 1
        if self._pending is not None:
            self._pending.extend(data)
            if len(self._pending) > self._length:
                raise ProtocolError("Configuration chunk exceeded its announced size")
            if len(self._pending) == self._length:
                assembled = bytes(self._pending)
                self._pending = None
                if self._rle:
                    assembled = rle_decode(assembled)
                self._message(assembled, self._configuration)
            return
        if data.startswith(b"chunk="):
            header = re.fullmatch(rb"chunk=\d+ len=(\d+)(?: rle=([01]))?", data.rstrip(b"\0\r\n"))
            if not header or not 1 <= int(header[1]) <= 512:
                raise ProtocolError("Unrecognized configuration chunk header")
            self._pending, self._length = bytearray(), int(header[1])
            self._configuration, self._rle = index == 0, header[2] == b"1"
            return
        self._message(data, index == 0)

    def _message(self, data, configuration):
        if configuration:
            if not 8 <= len(data) <= 256:
                raise ProtocolError("Initial configuration size is incompatible")
            self.driver_id = data[7]
            return
        text = data.decode("utf-8", errors="replace").strip("\0\r\n")
        if text.startswith("mtu="):
            fields = text.split()
            if not re.fullmatch(r"mtu=\d+", fields[0]):
                raise ProtocolError("Unrecognized device payload limit")
            value = int(fields[0][4:])
            if not 20 <= value <= 512:
                raise ProtocolError("Device payload limit is outside reviewed bounds")
            self.value_limit = value
            self.rle_supported = "rle=1" in fields[1:]
            self.mtu_update_count += 1
        elif text.startswith("sid="):
            sid = text[4:]
            if not re.fullmatch(r"[0-9a-fA-F]{64}", sid):
                raise ProtocolError("Unrecognized device authorization identifier format")
            self.sid = sid
            self.sid_update_count += 1
        elif text.startswith("UNREGISTERED!"):
            raise ProtocolError("Device requires seller activation; no activation or bypass is attempted")
        elif text.startswith("err="):
            raise ProtocolError("Device reported busy or a protocol error; no command retry is safe")
        elif text.startswith("slots="):
            fields = text[6:].split()
            # Retain format diagnostics even if rejected, without recording raw
            # notifications or any authorization identifier.
            self.slot_notification_shape = [
                "hex" if re.fullmatch(r"0[xX][0-9a-fA-F]+", token) else
                "decimal" if re.fullmatch(r"\d+", token) else
                "signed_decimal" if re.fullmatch(r"[+-]\d+", token) else
                f"unrecognized_length_{len(token)}" for token in fields[:4]]
            if not 1 <= len(fields) <= 3 or not re.fullmatch(r"\d{1,3}", fields[0]):
                raise ProtocolError("Malformed slot count/field layout")
            count = int(fields[0])
            if not 0 <= count <= 256:
                raise ProtocolError("Slot count exceeds the one-byte slot address space")
            mask = None
            if len(fields) >= 2:
                # Seller parseSlotMask uses BigInt: decimal or explicit 0x hex.
                token = fields[1]
                if len(token) > 80 or not re.fullmatch(r"(?:\d+|0[xX][0-9a-fA-F]+)", token):
                    raise ProtocolError("Unrecognized slot mask format")
                value = int(token, 16 if token.lower().startswith("0x") else 10)
                if value.bit_length() > count:
                    raise ProtocolError("Slot mask exceeds reported slot count")
                mask = str(value)
            selected = None
            if len(fields) == 3:
                if not re.fullmatch(r"[+-]?\d{1,3}", fields[2]):
                    raise ProtocolError("Unrecognized selected slot format")
                selected = int(fields[2])
            # The seller UI explicitly treats negative selection as unselected.
            # -1 does not mean slot 0 is unavailable; SET_SLOT chooses it later.
            if selected is not None and selected != -1 and not 0 <= selected < count:
                raise ProtocolError("Selected slot is outside the reported slot range")
            self.slot_count, self.slot_used_mask, self.selected_slot = count, mask, selected
            self.slot_update_count += 1
        elif text.startswith("clock_enable="):
            if text not in ("clock_enable=0", "clock_enable=1"):
                raise ProtocolError("Malformed clock capability")
            self.clock_supported = text.endswith("1")
        elif text.startswith("t="):
            # Telemetry only: a malformed battery value must not disrupt BLE flow.
            values = dict(re.findall(r"(?:^|\s)(t|bat)=([^\s]+)", text))
            if "bat" in values:
                raw = values["bat"]
                voltage = int(raw) if re.fullmatch(r"\d{1,4}", raw) else None
                self.battery_voltage_mv = voltage if voltage is not None and 1000 <= voltage <= 6000 else None
                self.battery_status = "ok" if self.battery_voltage_mv is not None else "invalid_data"
                self.battery_collected_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
                self.battery_device_time = None
                try:
                    if re.fullmatch(r"\d{1,12}", values.get("t", "")):
                        self.battery_device_time = datetime.fromtimestamp(int(values["t"]), timezone.utc).isoformat()
                except (ValueError, OverflowError, OSError):
                    pass
        elif not text.startswith(("a0_fix=", "nrf_dfu=")):
            self.unknown_notifications += 1

    def battery_observation(self):
        return {"voltage_mv": self.battery_voltage_mv, "collected_at": self.battery_collected_at,
                "device_time": self.battery_device_time, "status": self.battery_status,
                "source": "ble_notification"}

    def check(self):
        if self.error:
            raise ProtocolError(self.error)

    @property
    def ready(self):
        return (self.driver_id is not None and self.value_limit is not None
                and self.sid is not None and self.slot_count is not None)

    def validate_display(self, expected_driver="16"):
        self.check()
        if self.driver_id not in DRIVERS:
            raise ProtocolError("Reported driver is not a reviewed 400x300 BWR driver; transfer stopped")
        if expected_driver is not None and self.driver_id != int(expected_driver, 16):
            raise ProtocolError("Display driver differs from the configured target")

    def validate_transfer(self, expected_driver="16"):
        self.validate_display(expected_driver)
        if self.rle_supported is not True:
            raise ProtocolError("Device has not confirmed rle=1; raw fallback is forbidden")
        if self.slot_count is None or self.slot_count < 1:
            raise ProtocolError("Device has not confirmed a usable image slot 0")

    def capabilities(self):
        """Safe typed observations, never raw notifications, SID, pins or tokens."""
        return {"driver_id": f"{self.driver_id:02x}" if self.driver_id is not None else None,
                "gatt_value_limit": self.value_limit, "rle_supported": self.rle_supported,
                "slot_count": self.slot_count, "slot_used_mask": self.slot_used_mask,
                "selected_slot": self.selected_slot, "clock_supported": self.clock_supported,
                "slot_notification_shape": self.slot_notification_shape,
                "authorization_identifier_received": self.sid is not None,
                "active_display_mode": None, "slideshow_enabled": None}


def authorize_with_seller(sid, timeout=8):
    """Exactly the seller's public /ecc/check flow; fail closed, no trust override."""
    if not re.fullmatch(r"[0-9a-fA-F]{64}", sid):
        raise ProtocolError("Missing valid authorization identifier")
    request = Request("https://epdiy.cn/ecc/check", data=urlencode({"hash": sid}).encode("ascii"),
                      headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "EinkDashboardBLE/1.0"},
                      method="POST")
    try:
        with urlopen(request, timeout=timeout) as response:
            # Do not accept a login page, JSON fallback, or an unverified redirect.
            return (response.status == 200 and response.geturl() == "https://epdiy.cn/ecc/check"
                    and response.read(256).decode("utf-8").strip().upper() == "OK")
    except Exception:
        return False
