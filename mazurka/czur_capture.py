#!/usr/bin/env python3

# pylint: disable=magic-value-comparison, missing-class-docstring, missing-function-docstring, too-complex, too-many-instance-attributes, too-many-locals, too-many-statements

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

CLI
---

==================  ===========
Subcommand          Description
==================  ===========
identity            print model / firmware / serial
stream [--secs N]   stream preview; save every STI still to outdir;
                    press the pedal / base button to capture
trigger [--secs N]  stream and send a software scan trigger after 3 s
                    (tests the capture path without the pedal)
==================  ===========
"""

from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Callable, Generator, Iterable
import contextlib
from contextlib import closing
import io
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from typing import Any, Literal, override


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
    frame_callback: Callable[[Frame], None] | None = None,
) -> Generator[Scanner]:
    with closing(usb1.USBContext()) as ctx:
        if (h := ctx.openByVendorIDAndProductID(vid, pid)) is None:
            raise RuntimeError(f'no {vid:04x}:{pid:04x} found (lsusb?)')
        with (
            closing(h),
            _temporarily_claiming_interface(IFACE_VC, h),
            _temporarily_claiming_interface(IFACE_VS, h),
        ):
            scanner = Scanner(ctx, h, frame_callback)
            try:
                yield scanner
            finally:
                scanner.stop_stream()


class FrameReassembler:
    """Reassemble UVC isochronous payloads into frames.

    Runs in the pumping thread, never in the libusb callback, so frame
    delivery and any user-callback exception propagate normally instead of
    escaping a ctypes thunk. The callback only enqueues raw payload copies.
    """

    def __init__(
        self, on_frame: Callable[[Frame], None] | None
    ) -> None:
        self._on_frame = on_frame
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
        """Top half of handling an incoming chunk of frame data.

        Does nothing except enqueue the chunk. The :py:meth:`.drain`
        method (the bottom half), which has the actual processing logic,
        can be called from a safer context where raising errors is less
        risky.
        """
        self._queue.append(buf)

    def drain(self) -> None:
        """Bottom half that handles a previously :py:meth:`.enqueue`\\ d chunk.

        Designed to be called from a context where raising errors is
        acceptable, e.g. the main thread.
        """
        for buf in self._queue:
            self._feed(buf)
        self._queue.clear()

    def _feed(self, buf: bytes) -> None:
        hlen, flags = buf[0], buf[1]
        if hlen < 2 or hlen > len(buf):
            return
        self.stats['packets'] += 1
        self.stats['bytes'] += len(buf) - hlen
        if flags & FLAG_STI:
            self.stats['sti_packets'] += 1
            self._cur_sti = True
        if flags & FLAG_ERR:
            self.stats['errors'] += 1
            self._saw_err = True
        self._cur += buf[hlen:]
        if flags & FLAG_EOF:
            if len(self._cur) >= MIN_FRAME_BYTES and not self._saw_err:
                frame = Frame(
                    bytes(self._cur), self._cur_sti, time.time()
                )
                self.stats['frames'] += 1
                if frame.is_still:
                    self.stats['stills'] += 1
                if self._on_frame:
                    self._on_frame(frame)
            self._cur = bytearray()
            self._cur_sti = False
            self._saw_err = False


class Scanner:
    _pool: list[usb1.USBTransfer]

    def __init__(
        self,
        ctx: usb1.USBContext,
        h: usb1.USBDeviceHandle,
        frame_callback: Callable[[Frame], None] | None,
    ) -> None:
        self.ctx = ctx
        self.h = h
        self.streaming = False
        self.log_callback = None
        self._running = False
        self._pool = []
        self._reassembler = FrameReassembler(frame_callback)

    @property
    def stats(self) -> dict[str, int]:
        return self._reassembler.stats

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
            self._reassembler.drain()


class ImvPreview(
    contextlib.AbstractContextManager[Callable[[str, bytes], None]]
):
    """Spawn imv window(s) on temp JPEGs, updated by atomic overwrite.

    imv auto-reloads a file when it is replaced, so no preview machinery lives
    here: just rewrite the temp JPEG with the latest frame's JPEG bytes.
    """

    def __init__(self, which: Iterable[str]) -> None:
        self.dir = tempfile.mkdtemp(prefix='czur-imv-')
        self.paths: dict[str, str | None] = {
            name: None for name in which
        }
        self.procs: list[subprocess.Popen[bytes]] = []

    @override
    def __enter__(self) -> Callable[[str, bytes], None]:
        for i, name in enumerate(self.paths):
            path = os.path.join(self.dir, name + '.jpg')
            Image.new('RGB', (1280, 720), (24, 24, 24)).save(
                path, 'JPEG'
            )
            self.paths[name] = path
            if i:
                # Stagger launches: near-simultaneous imv-wayland starts race
                # on HiDPI buffer/scale negotiation; the loser dies with a
                # "Buffer size ... not divisible by scale" Wayland protocol
                # error and never maps a window (process stays alive).
                time.sleep(0.3)
            try:
                self.procs.append(
                    subprocess.Popen(
                        ['imv', path],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                )
            except OSError as e:
                print(
                    f'warning: could not spawn imv ({e!r}); preview disabled',
                    flush=True,
                )

        return self.update

    def update(self, name: str, data: bytes) -> None:
        if not (path := self.paths.get(name)):
            return
        tmp = path + '.tmp'
        with open(tmp, 'wb') as f:
            f.write(data)
        os.replace(tmp, path)

    @override
    def __exit__(self, *_: Any) -> Literal[False]:
        for pr in self.procs:
            try:
                pr.terminate()
            except OSError:
                pass
        for pr in self.procs:
            try:
                pr.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    pr.kill()
                except OSError:
                    pass
        shutil.rmtree(self.dir, ignore_errors=True)
        return False


def cli(*_args: str) -> None:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument('-o', '--outdir', default='captures')
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('identity')
    for name in ('stream', 'trigger'):
        p = sub.add_parser(name)
        p.add_argument(
            '--secs',
            type=float,
            default=0 if name == 'stream' else 12,
            help='0 = until Ctrl-C',
        )
        p.add_argument(
            '--left-page',
            type=int,
            default=0,
            help='left page of the first spread (right = left+1); +2 per capture',
        )
        p.add_argument(
            '--live',
            action='store_true',
            help='also open an imv window mirroring the live preview',
        )
        p.add_argument(
            '--no-preview',
            action='store_true',
            help='do not open imv preview windows',
        )
        if name == 'trigger':
            p.add_argument('--delay', type=float, default=3)
    args = ap.parse_args(args=_args)

    os.makedirs(args.outdir, exist_ok=True)

    pending = []

    def on_frame(frame: Frame) -> None:
        pending.append(frame)

    def _preview() -> contextlib.AbstractContextManager[
        Callable[[str, bytes], None]
    ]:
        if args.no_preview:
            return contextlib.nullcontext(lambda _name, _data: None)
        return ImvPreview(['last'] + (['live'] if args.live else []))

    with open_scanner(frame_callback=on_frame) as s:
        if args.cmd == 'identity':
            print(s.identity())
            return
        s.start_stream()

        def save(frame: Frame, name: str) -> None:
            path = os.path.join(args.outdir, name)
            with open(path, 'wb') as f:
                f.write(frame.data)
            print(f'{frame.label()} -> {path}', flush=True)

        with _preview() as update_preview:
            left = args.left_page
            last_pair = None
            saved = 0

            def handle(frame: Frame) -> None:
                nonlocal left, last_pair, saved
                if not frame.is_still:
                    if args.live:
                        update_preview('live', frame.data)
                    return
                wh = frame.size
                dim = f'{wh[0]}x{wh[1]}' if wh else 'unk'
                if (
                    wh[0] * wh[1] if wh else 0
                ) > 8_000_000:  # full-resolution document frame
                    l, r = left, left + 1
                    save(frame, f'page_{l:03d}_{r:03d}_{dim}.jpg')
                    update_preview('last', frame.data)
                    last_pair = (l, r)
                    left += 2
                else:  # preview-resolution laser / deskew-guide frame
                    l, r = last_pair if last_pair else (left, left + 1)
                    save(
                        frame,
                        f'.page_{l:03d}_{r:03d}_deskew_guides_{dim}.jpg',
                    )
                saved += 1

            l, r = left, left + 1
            print(
                f'Streaming. First spread = pages {l}/{r}. '
                'Press the pedal to capture. Ctrl-C to stop.',
                flush=True,
            )
            t0 = time.time()
            triggered = False
            with contextlib.suppress(KeyboardInterrupt):
                # pylint: disable-next=while-used  # `while` is justified here
                while True:
                    s.pump(0.2)
                    for frame in pending:
                        handle(frame)
                    pending.clear()
                    el = time.time() - t0
                    if (
                        args.cmd == 'trigger'
                        and not triggered
                        and el >= args.delay
                    ):
                        print(
                            '>> sending software scan trigger',
                            flush=True,
                        )
                        s.trigger()
                        triggered = True
                    if args.secs and el >= args.secs:
                        break
                    if (
                        args.cmd == 'trigger'
                        and triggered
                        and el >= args.delay + 6
                    ):
                        break
            for frame in pending:
                handle(frame)
            pending.clear()
            print('stats:', s.stats, flush=True)
            print(
                f'saved {saved} still(s); next left page = {left}',
                flush=True,
            )
