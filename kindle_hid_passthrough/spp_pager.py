"""Servidor SPP para controlar KOReader desde BlueTerm."""

import os
import time
import fcntl
import struct

import bumble.rfcomm as _rfcomm
for _attr in ("RFCOMM_DEFAULT_MAX_FRAME_SIZE", "DEFAULT_MAX_FRAME_SIZE"):
    if hasattr(_rfcomm, _attr):
        setattr(_rfcomm, _attr, 512)
_orig_dlc_init = _rfcomm.DLC.__init__
def _patched_dlc_init(self, *args, **kwargs):
    if "rx_max_frame_size" in kwargs:
        kwargs["rx_max_frame_size"] = 512
    if "max_frame_size" in kwargs:
        kwargs["max_frame_size"] = 512
    _orig_dlc_init(self, *args, **kwargs)
    if getattr(self, "rx_max_frame_size", 0) > 512:
        self.rx_max_frame_size = 512
_rfcomm.DLC.__init__ = _patched_dlc_init
from bumble.rfcomm import Server as RfcommServer
from bumble.sdp import (
    DataElement,
    ServiceAttribute,
    SDP_SERVICE_RECORD_HANDLE_ATTRIBUTE_ID,
    SDP_SERVICE_CLASS_ID_LIST_ATTRIBUTE_ID,
    SDP_PROTOCOL_DESCRIPTOR_LIST_ATTRIBUTE_ID,
    SDP_BLUETOOTH_PROFILE_DESCRIPTOR_LIST_ATTRIBUTE_ID,
    SDP_BROWSE_GROUP_LIST_ATTRIBUTE_ID,
    SDP_PUBLIC_BROWSE_ROOT,
)
from bumble.core import UUID, BT_L2CAP_PROTOCOL_ID, BT_RFCOMM_PROTOCOL_ID


EV_SYN = 0
EV_KEY = 1

KEY_PAGEUP = 108
KEY_PAGEDOWN = 103
KEY_ENTER = 28
KEY_SPACE = 57
KEY_BACKSPACE = 14

ASCII_KEYMAP = {
    b"\r": KEY_ENTER,
    b"\n": KEY_ENTER,
    b"\r\n": KEY_ENTER,
    b" ": KEY_SPACE,
    b"\x08": KEY_BACKSPACE,
    b"\x7f": KEY_BACKSPACE,
    b"1": 2, b"2": 3, b"3": 4, b"4": 5, b"5": 6,
    b"6": 7, b"7": 8, b"8": 9, b"9": 10, b"0": 11,
    b"q": 16, b"w": 17, b"e": 18, b"r": 19, b"t": 20,
    b"y": 21, b"u": 22, b"i": 23, b"o": 24, b"p": 25,
    b"a": 30, b"s": 31, b"d": 32, b"f": 33, b"g": 34,
    b"h": 35, b"j": 36, b"k": 37, b"l": 38,
    b"z": 44, b"x": 45, b"c": 46, b"v": 47, b"b": 48,
    b"n": 49, b"m": 50,
}

UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502

SPP_RECORD_HANDLE = 0x00010001


class SppPager:
    def __init__(self):
        self.ufd = None
        self.server = None
        self.channel = None
        self.last_key_time = 0.0
        self.device = None
        self.dlcs = []
        self.record_handle = None

    def _create_keyboard(self):
        fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)

        try:
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
            for k in range(1, 120):
                fcntl.ioctl(fd, UI_SET_KEYBIT, k)

            uidev = struct.pack(
                "80sHHHHi" + "i" * 256,
                b"BlackBerry-9320-SPP",
                0x06, 0x0001, 0x0001, 1, 0,
                *([0] * 256)
            )

            os.write(fd, uidev)
            fcntl.ioctl(fd, UI_DEV_CREATE)
        except Exception:
            os.close(fd)
            raise

        return fd

    def _send_key(self, code):
        if self.ufd is None:
            return

        t = time.time()
        sec = int(t)
        usec = int((t - sec) * 1000000)

        events = (
            (EV_KEY, code, 1),
            (EV_SYN, 0, 0),
            (EV_KEY, code, 0),
            (EV_SYN, 0, 0),
        )

        for event_type, event_code, value in events:
            os.write(
                self.ufd,
                struct.pack(
                    "llHHi",
                    sec, usec,
                    event_type, event_code, value
                )
            )

    def _on_data(self, data):
        if data == b"\x1b[A":
            code = KEY_PAGEDOWN
        elif data == b"\x1b[B":
            code = KEY_PAGEUP
        else:
            code = ASCII_KEYMAP.get(data.lower() if len(data) == 1 else data)
            if code is None:
                return

        now = time.monotonic()

        if now - self.last_key_time < 0.4:
            return

        self.last_key_time = now
        self._send_key(code)

    def _on_dlc(self, dlc):
        import logging
        logger = logging.getLogger("ble_hid")
        logger.warning(
            "[SPP DIAG] Canal RFCOMM abierto: %s", dlc
        )
        if self.ufd is None:
            return
        for old_dlc in list(self.dlcs):
            try:
                old_dlc.sink = None
                if hasattr(old_dlc, "disconnect"):
                    old_dlc.disconnect()
            except Exception:
                pass
        self.dlcs.clear()
        self.dlcs.append(dlc)
        dlc.sink = self._on_data
        logging.getLogger("ble_hid").warning(
          "[SPP DEBUG] DLC registrado: id=%s, ufd=%s, dlcs=%s",
          id(dlc), self.ufd, len(self.dlcs)
        )

    def start(self, device):
        """Registrar SPP en el Device existente de HID Passthrough."""

        if self.device is not None:
            raise RuntimeError("SPP ya iniciado")

        self.ufd = self._create_keyboard()
        self.device = device

        try:
            self.server = RfcommServer(device)
            self.channel = self.server.listen(self._on_dlc)

            records = dict(device.sdp_service_records or {})

            handle = SPP_RECORD_HANDLE
            while handle in records:
                handle += 1
            self.record_handle = handle

            records[handle] = [
                ServiceAttribute(
                    SDP_SERVICE_RECORD_HANDLE_ATTRIBUTE_ID,
                    DataElement.unsigned_integer_32(
                        handle
                    )
                ),
                ServiceAttribute(
                    SDP_SERVICE_CLASS_ID_LIST_ATTRIBUTE_ID,
                    DataElement.sequence([
                        DataElement.uuid(UUID.from_16_bits(0x1101))
                    ])
                ),
                ServiceAttribute(
                    SDP_PROTOCOL_DESCRIPTOR_LIST_ATTRIBUTE_ID,
                    DataElement.sequence([
                        DataElement.sequence([
                            DataElement.uuid(BT_L2CAP_PROTOCOL_ID)
                        ]),
                        DataElement.sequence([
                            DataElement.uuid(BT_RFCOMM_PROTOCOL_ID),
                            DataElement.unsigned_integer_8(
                                self.channel
                            )
                        ])
                    ])
                ),
                ServiceAttribute(
                    SDP_BLUETOOTH_PROFILE_DESCRIPTOR_LIST_ATTRIBUTE_ID,
                    DataElement.sequence([
                        DataElement.sequence([
                            DataElement.uuid(UUID.from_16_bits(0x1101)),
                            DataElement.unsigned_integer_16(0x0102),
                        ])
                    ])
                ),
                ServiceAttribute(
                    SDP_BROWSE_GROUP_LIST_ATTRIBUTE_ID,
                    DataElement.sequence([
                        DataElement.uuid(SDP_PUBLIC_BROWSE_ROOT)
                    ])
                ),
            ]

            device.sdp_service_records = records
            self.device = device

        except Exception:
            self.stop()
            raise

        return self.channel

    async def aclose(self):
        """Cerrar sesiones RFCOMM antes del transporte."""
        import asyncio
        import inspect
        import logging

        logger = logging.getLogger("ble_hid")
        dlcs = list(self.dlcs)

        logger.warning(
            "[SPP DEBUG] aclose iniciado: %s canales RFCOMM",
            len(dlcs)
        )

        self.stop()

        for dlc in dlcs:
            disconnect = getattr(dlc, "disconnect", None)
            if not callable(disconnect):
                continue
            try:
                result = disconnect()
                if inspect.isawaitable(result):
                    await asyncio.wait_for(result, timeout=1.0)
            except Exception as e:
                logger.warning(
                    "[SPP DEBUG] Error cerrando DLC: %s", e
                )

        logger.warning("[SPP DEBUG] aclose finalizado")

    def stop(self):
        """Desactivar SPP antes de cerrar el transporte Bluetooth."""

        # Impedir nuevas pulsaciones durante el cierre.
        self.last_key_time = 0.0
        self.ufd, old_ufd = None, self.ufd
        for dlc in self.dlcs:
            try:
                dlc.sink = None
            except Exception:
                pass
        self.dlcs.clear()

        if self.device is not None:
            records = dict(self.device.sdp_service_records or {})
            if getattr(self, "record_handle", None) is not None:
                records.pop(self.record_handle, None)
            self.device.sdp_service_records = records

        if old_ufd is not None:
            try:
                fcntl.ioctl(old_ufd, UI_DEV_DESTROY)
            finally:
                os.close(old_ufd)

        self.ufd = None
        self.server = None
        self.channel = None
        self.device = None
