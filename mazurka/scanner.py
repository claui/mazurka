#!/usr/bin/env python3

# pylint: disable=magic-value-comparison, missing-class-docstring, missing-function-docstring

"""Raw-USB capture driver for the CZUR ET24 Pro (04fc:6333) on Linux.

Adapted from SilverGreen93/czur-scan-helper (czur/device.py + PROTOCOL.md),
which reverse-engineered the same Sunplus UVC bridge on the CZUR Aura Pro
(04fc:1101). The ET24 Pro shares the identical vendor protocol:

  * XU1 (unit 1, GUID 63610682-...) is a command mailbox framed 7a .. a7.
    CS 0x0A (selector 10) <- 7a 10 a9 00 a7  is the SCAN TRIGGER.
  * The foot pedal / hand button / base Scan button are hardware triggers wired
    to the scanner firmware. They produce NO USB event, NO HID, NO XU register
    change. Pressing one makes the firmware autonomously capture and emit
    STI-flagged still frames on the isochronous video pipe (EP 0x82).
  * Therefore pedal support = stream video and watch for unsolicited STI frames
    (UVC payload header byte 1, bit 0x20).

Requires python-libusb1 (usb1). Needs access to /dev/bus/usb/BBB/DDD
(udev rule or root). While running, uvcvideo is detached and /dev/video*
disappears; it is restored on close.

This module is the device driver only; the command line surface lives in
:mod:`mazurka.cli` and the capture session in :mod:`mazurka.api`.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Generator
import contextlib
from contextlib import closing
import io
import struct
import sys
import time
from typing import Any

from PIL import Image
import usb1  # type: ignore

VID, PID = 0x04FC, 0x6333
IFACE_VC, IFACE_VS = 0, 1
ALT_STREAMING = 1
EP_VIDEO = 0x82
XU1 = 0x0100  # wIndex: entity 1, interface 0

SET_CUR, GET_CUR = 0x01, 0x81
RT_SET, RT_GET = 0x21, 0xA1

CS_TRIGGER = 0x0A
CS_SERIAL = 0x0E
CS_FIRMWARE = 0x1D
CS_MODEL = 0x1F
CS_UNK_1E = 0x1E
CS_UNK_14 = 0x14
CS_UNK_0F = 0x0F
CS_VS_PROBE, CS_VS_COMMIT, CS_VS_STILL_PROBE = 0x01, 0x02, 0x03

CMD_TRIGGER = bytes([0x7A, 0x10, 0xA9, 0x00, 0xA7])
CMD_1E_A8 = bytes([0x7A, 0x10, 0xA8, 0xA7])
CMD_14_9E = bytes([0x7A, 0x10, 0x9E, 0x01, 0xA7])
CMD_0F_B9 = bytes([0x7A, 0x30, 0xB9, 0xD0, 0x07, 0xA7])

# Isochronous geometry: endpoint wMaxPacketSize 0x1400 = 1024 x 3 = 3072 B.
ISO_PACKET = 3072
ISO_PACKETS_PER_TRANSFER = 128
ISO_TRANSFERS = 8

FLAG_FID, FLAG_EOF, FLAG_STI, FLAG_ERR = 0x01, 0x02, 0x20, 0x40
MIN_FRAME_BYTES = 5000
# Above this pixel count a still is a full-resolution document frame
# (7424x5568 ~ 41 MP); below it, a preview-resolution laser/deskew frame
# (1536x1152 ~ 1.8 MP).
DOCUMENT_MIN_PIXELS = 8_000_000


def probe_block(
    fmt: int, frame: int, interval: int, frame_size: int, payload: int
) -> bytes:
    """26-byte UVC 1.0 VS_PROBE/COMMIT control block."""
    return struct.pack(
        '<HBB I HHHHH II',
        0,  # bmHint
        fmt,  # bFormatIndex
        frame,  # bFrameIndex
        interval,  # dwFrameInterval (100 ns units)
        0,
        0,
        0,
        0,
        0,  # keyframe/pframe/compquality/compwindow/delay
        frame_size,  # dwMaxVideoFrameSize
        payload,  # dwMaxPayloadTransferSize
    )


def still_block(
    fmt: int, frame: int, frame_size: int, payload: int
) -> bytes:
    """11-byte UVC VS_STILL_PROBE block."""
    return struct.pack('<BBB II', fmt, frame, 0, frame_size, payload)


# Preview: frame index 7 = 1536x1152 @ 20 fps (interval 500000), buf 1769472.
PREVIEW = probe_block(1, 7, 500000, 1769472, 0)
PREVIEW_COMMIT = probe_block(1, 7, 500000, 1769472, ISO_PACKET)
# Still: frame index 1 = 7424x5568, buf 20668416.
STILL = still_block(1, 1, 20668416, ISO_PACKET)


class Frame:
    __slots__ = ('data', 'is_still', 't')

    def __init__(self, data: bytes, is_still: bool, t: float) -> None:
        self.data, self.is_still, self.t = data, is_still, t

    @property
    def size(self) -> tuple[int, int] | None:
        with contextlib.suppress(OSError):
            with Image.open(io.BytesIO(self.data)) as image:
                return image.size
        return None

    @property
    def valid(self) -> bool:
        return (
            self.data[:2] == b'\xff\xd8'
            and self.data[-2:] == b'\xff\xd9'
        )

    @property
    def is_document(self) -> bool:
        """Whether this is a full-resolution document (not deskew) frame."""
        wh = self.size
        return bool(wh and wh[0] * wh[1] > DOCUMENT_MIN_PIXELS)

    def label(self) -> str:
        wh = self.size
        category = 'STILL' if self.is_still else 'preview'
        dim = f'{wh[0]}×{wh[1]}' if wh else 'unknown'
        extra_text = '' if self.valid else ' (INCOMPLETE)'
        return f'{category} {dim} {len(self.data)} B{extra_text}'


@contextlib.contextmanager
def _temporarily_claiming_interface(
    iface: int, handle: usb1.USBDeviceHandle
) -> Generator[None]:
    # pylint: disable-next=no-member  # False positive
    with contextlib.suppress(usb1.USBErrorNotSupported):
        handle.setAutoDetachKernelDriver(True)
    handle.claimInterface(iface)
    try:
        yield
    finally:
        with contextlib.suppress(usb1.USBError):
            handle.releaseInterface(iface)


@contextlib.contextmanager
def open_scanner(
    vid: int = VID,
    pid: int = PID,
) -> Generator[Scanner]:
    with closing(usb1.USBContext()) as ctx:
        if (h := ctx.openByVendorIDAndProductID(vid, pid)) is None:
            raise RuntimeError(f'no {vid:04x}:{pid:04x} found (lsusb?)')
        with (
            closing(h),
            _temporarily_claiming_interface(IFACE_VC, h),
            _temporarily_claiming_interface(IFACE_VS, h),
        ):
            scanner = Scanner(ctx, h)
            try:
                yield scanner
            finally:
                scanner.stop_stream()


class FrameReassembler:
    """Reassemble UVC isochronous payloads into frames.

    A synchronous incremental parser. The libusb callback only enqueues raw
    payload copies (:meth:`enqueue`); the consumer pulls completed frames by
    iterating :meth:`frames` from a safe context (the main thread), so any
    exception propagates normally instead of escaping a ctypes thunk.
    """

    def __init__(self) -> None:
        self._queue: deque[bytes] = deque()
        self._cur = bytearray()
        self._cur_sti = False
        self._saw_err = False
        self.stats = {
            'packets': 0,
            'bytes': 0,
            'sti_packets': 0,
            'errors': 0,
            'frames': 0,
            'stills': 0,
        }

    def enqueue(self, buf: bytes) -> None:
        """Buffer a raw payload copy (the libusb-callback side).

        Does nothing but enqueue; parsing happens in :meth:`frames`, which
        the consumer iterates from a context where raising is safe.
        """
        self._queue.append(buf)

    def frames(self) -> Generator[Frame]:
        """Yield frames completed by the currently enqueued payloads.

        Drains the queue, parsing each payload and yielding any frame that
        an EOF completes. Iterating this is the consumer (bottom) half.
        """
        for chunk in self._queue:
            if (frame := self._feed(chunk)) is not None:
                yield frame
        self._queue.clear()

    def _feed(self, buf: bytes) -> Frame | None:
        hlen, flags = buf[0], buf[1]
        if hlen < 2 or hlen > len(buf):
            return None
        self.stats['packets'] += 1
        self.stats['bytes'] += len(buf) - hlen
        if flags & FLAG_STI:
            self.stats['sti_packets'] += 1
            self._cur_sti = True
        if flags & FLAG_ERR:
            self.stats['errors'] += 1
            self._saw_err = True
        self._cur += buf[hlen:]
        frame = None
        if flags & FLAG_EOF:
            if len(self._cur) >= MIN_FRAME_BYTES and not self._saw_err:
                frame = Frame(
                    bytes(self._cur), self._cur_sti, time.time()
                )
                self.stats['frames'] += 1
                if frame.is_still:
                    self.stats['stills'] += 1
            self._cur = bytearray()
            self._cur_sti = False
            self._saw_err = False
        return frame


class Scanner:
    _pool: list[usb1.USBTransfer]

    def __init__(
        self,
        ctx: usb1.USBContext,
        h: usb1.USBDeviceHandle,
    ) -> None:
        self.ctx = ctx
        self.h = h
        self.streaming = False
        self.log_callback = None
        self._running = False
        self._pool = []
        self._reassembler = FrameReassembler()

    @property
    def stats(self) -> dict[str, int]:
        return self._reassembler.stats

    def frames(self) -> Generator[Frame]:
        """Yield frames reassembled from payloads buffered since last call."""
        return self._reassembler.frames()

    def _log(self, msg: Any) -> None:
        if self.log_callback:
            self.log_callback(msg)
        else:
            print(msg, file=sys.stderr, flush=True)

    def xu_write(self, cs: int, data: bytes) -> None:
        self.h.controlWrite(
            RT_SET, SET_CUR, cs << 8, XU1, data, timeout=2000
        )

    def xu_read(self, cs: int, length: int) -> bytes:
        payload = self.h.controlRead(
            RT_GET, GET_CUR, cs << 8, XU1, length, timeout=2000
        )
        assert isinstance(payload, bytes)
        return payload

    def identity(self) -> dict[str, str]:
        model = self.xu_read(CS_MODEL, 5).decode('ascii', 'replace')
        fw = self.xu_read(CS_FIRMWARE, 29)[3:27].decode(
            'ascii', 'replace'
        )
        serial = self.xu_read(CS_SERIAL, 21)[5:].decode(
            'ascii', 'replace'
        )
        return {'model': model, 'firmware': fw, 'serial': serial}

    def trigger(self) -> None:
        self.xu_write(CS_TRIGGER, CMD_TRIGGER)

    def start_stream(self, settle: float = 1.5) -> None:
        if self.streaming:
            return
        self.h.controlWrite(
            RT_SET,
            SET_CUR,
            CS_VS_PROBE << 8,
            0x0001,
            PREVIEW,
            timeout=2000,
        )
        self.h.controlWrite(
            RT_SET,
            SET_CUR,
            CS_VS_STILL_PROBE << 8,
            0x0001,
            STILL,
            timeout=2000,
        )
        self.h.controlWrite(
            RT_SET,
            SET_CUR,
            CS_VS_COMMIT << 8,
            0x0001,
            PREVIEW_COMMIT,
            timeout=2000,
        )
        self.h.setInterfaceAltSetting(IFACE_VS, ALT_STREAMING)
        self.streaming = True
        self._running = True
        self._pool = []
        for _ in range(ISO_TRANSFERS):
            t = self.h.getTransfer(iso_packets=ISO_PACKETS_PER_TRANSFER)
            t.setIsochronous(
                EP_VIDEO,
                ISO_PACKET * ISO_PACKETS_PER_TRANSFER,
                callback=self._on_transfer,
            )
            t.submit()
            self._pool.append(t)
        # Vendor housekeeping writes right after streaming begins.
        for cs, cmd in (
            (CS_UNK_1E, CMD_1E_A8),
            (CS_UNK_14, CMD_14_9E),
            (CS_UNK_0F, CMD_0F_B9),
        ):
            try:
                self.xu_write(cs, cmd)
            except usb1.USBError as e:
                self._log(
                    f'housekeeping write CS {cs:#x} failed: {e!r}'
                )
        self.pump(settle)
        if self.stats['bytes'] == 0:
            raise RuntimeError(
                'stream is up but no video arrived (negotiation rejected?)'
            )
        self._log(
            f'stream is up: {self.stats["packets"]} packets, '
            f'{self.stats["bytes"] / 1e6:.2f} MB in {settle:.1f} s'
        )

    def stop_stream(self) -> None:
        if not self.streaming:
            return
        self._running = False
        for t in self._pool:
            with contextlib.suppress(usb1.USBError):
                if t.isSubmitted():
                    t.cancel()
        deadline = time.time() + 1.0
        # pylint: disable-next=while-used  # `while` is justified here
        while time.time() < deadline:
            if not any(t.isSubmitted() for t in self._pool):
                break
            try:
                self.ctx.handleEventsTimeout(0.02)
            except usb1.USBError:
                break
        try:
            self.h.setInterfaceAltSetting(IFACE_VS, 0)
        except usb1.USBError as e:
            self._log(f'could not restore alt 0: {e!r}')
        self._pool = []
        self.streaming = False

    def _on_transfer(self, transfer: usb1.USBTransfer) -> None:
        # Buffer-only: copy payloads into the reassembler queue. All parsing
        # and frame delivery happen in pump(), outside the ctypes callback.
        # The copy is required because iterISO buffers are reused on resubmit.
        with contextlib.suppress(usb1.USBError):
            for status, buf in transfer.iterISO():
                # pylint: disable-next=no-member  # False positive
                if status != usb1.TRANSFER_COMPLETED or len(buf) < 2:
                    continue
                self._reassembler.enqueue(bytes(buf))

        if self._running:
            with contextlib.suppress(usb1.USBError):
                transfer.submit()

    def pump(self, seconds: float) -> None:
        deadline = time.time() + seconds
        # pylint: disable-next=while-used  # `while` is justified here
        while time.time() < deadline:
            try:
                self.ctx.handleEventsTimeout(0.02)
            except usb1.USBError:
                break
