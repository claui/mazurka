#!/usr/bin/env python3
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

CLI:
    identity                 print model / firmware / serial
    stream [--secs N]        stream preview; save every STI still to outdir;
                             press the pedal / base button to capture
    trigger [--secs N]       stream and send a software scan trigger after 3 s
                             (tests the capture path without the pedal)
"""

from __future__ import annotations

import argparse
import os
import struct
import sys
import time

import usb1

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


def probe_block(fmt, frame, interval, frame_size, payload):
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


def still_block(fmt, frame, frame_size, payload):
    """11-byte UVC VS_STILL_PROBE block."""
    return struct.pack('<BBB II', fmt, frame, 0, frame_size, payload)


# Preview: frame index 7 = 1536x1152 @ 20 fps (interval 500000), buf 1769472.
PREVIEW = probe_block(1, 7, 500000, 1769472, 0)
PREVIEW_COMMIT = probe_block(1, 7, 500000, 1769472, ISO_PACKET)
# Still: frame index 1 = 7424x5568, buf 20668416.
STILL = still_block(1, 1, 20668416, ISO_PACKET)


def jpeg_size(data):
    i, n = 2, len(data)
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            h = (data[i + 5] << 8) | data[i + 6]
            w = (data[i + 7] << 8) | data[i + 8]
            return w, h
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        if i + 3 >= n:
            break
        seg = (data[i + 2] << 8) | data[i + 3]
        if seg < 2:
            break
        i += 2 + seg
    return None


class Frame:
    __slots__ = ('data', 'is_still', 't')

    def __init__(self, data, is_still, t):
        self.data, self.is_still, self.t = data, is_still, t

    @property
    def size(self):
        return jpeg_size(self.data)

    @property
    def valid(self):
        return (
            self.data[:2] == b'\xff\xd8'
            and self.data[-2:] == b'\xff\xd9'
        )

    def label(self):
        wh = self.size
        dim = '%dx%d' % wh if wh else 'unknown'
        return '%s %s %d B%s' % (
            'STILL' if self.is_still else 'preview',
            dim,
            len(self.data),
            '' if self.valid else ' (INCOMPLETE)',
        )


class Scanner:
    def __init__(self, vid=VID, pid=PID):
        self.vid, self.pid = vid, pid
        self.ctx = None
        self.h = None
        self.streaming = False
        self.frame_callback = None
        self.log_callback = None
        self._running = False
        self._pool = []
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

    def _log(self, msg):
        if self.log_callback:
            self.log_callback(msg)
        else:
            print(msg, file=sys.stderr, flush=True)

    def open(self):
        ctx = usb1.USBContext()
        h = ctx.openByVendorIDAndProductID(self.vid, self.pid)
        if h is None:
            ctx.close()
            raise RuntimeError(
                'no %04x:%04x found (lsusb?)' % (self.vid, self.pid)
            )
        self.ctx, self.h = ctx, h
        try:
            self.h.setAutoDetachKernelDriver(True)
        except usb1.USBErrorNotSupported:
            pass
        self.h.claimInterface(IFACE_VC)
        self.h.claimInterface(IFACE_VS)

    def close(self):
        if self.h is not None:
            try:
                self.stop_stream()
            except Exception as e:
                self._log('stop_stream failed: %r' % e)
            for iface in (IFACE_VS, IFACE_VC):
                try:
                    self.h.releaseInterface(iface)
                except usb1.USBError:
                    pass
            self.h.close()
            self.h = None
        if self.ctx is not None:
            self.ctx.close()
            self.ctx = None

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def xu_write(self, cs, data):
        self.h.controlWrite(
            RT_SET, SET_CUR, cs << 8, XU1, data, timeout=2000
        )

    def xu_read(self, cs, length):
        return self.h.controlRead(
            RT_GET, GET_CUR, cs << 8, XU1, length, timeout=2000
        )

    def identity(self):
        model = self.xu_read(CS_MODEL, 5).decode('ascii', 'replace')
        fw = self.xu_read(CS_FIRMWARE, 29)[3:27].decode(
            'ascii', 'replace'
        )
        serial = self.xu_read(CS_SERIAL, 21)[5:].decode(
            'ascii', 'replace'
        )
        return {'model': model, 'firmware': fw, 'serial': serial}

    def trigger(self):
        self.xu_write(CS_TRIGGER, CMD_TRIGGER)

    def start_stream(self, settle=1.5):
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
                    'housekeeping write CS %#x failed: %r' % (cs, e)
                )
        self.pump(settle)
        if self.stats['bytes'] == 0:
            raise RuntimeError(
                'stream up but no video arrived (negotiation rejected?)'
            )
        self._log(
            'stream up: %d packets, %.2f MB in %.1f s'
            % (self.stats['packets'], self.stats['bytes'] / 1e6, settle)
        )

    def stop_stream(self):
        if not self.streaming:
            return
        self._running = False
        for t in self._pool:
            try:
                if t.isSubmitted():
                    t.cancel()
            except usb1.USBError:
                pass
        deadline = time.time() + 1.0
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
            self._log('could not restore alt 0: %r' % e)
        self._pool = []
        self.streaming = False

    def _on_transfer(self, transfer):
        try:
            for status, buf in transfer.iterISO():
                if status != usb1.TRANSFER_COMPLETED or len(buf) < 2:
                    continue
                hlen, flags = buf[0], buf[1]
                if hlen < 2 or hlen > len(buf):
                    continue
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
                    if (
                        len(self._cur) >= MIN_FRAME_BYTES
                        and not self._saw_err
                    ):
                        frame = Frame(
                            bytes(self._cur), self._cur_sti, time.time()
                        )
                        self.stats['frames'] += 1
                        if frame.is_still:
                            self.stats['stills'] += 1
                        if self.frame_callback:
                            try:
                                self.frame_callback(frame)
                            except Exception as e:
                                self._log(
                                    'frame_callback error: %r' % e
                                )
                    self._cur = bytearray()
                    self._cur_sti = False
                    self._saw_err = False
        except Exception as e:
            self._log('callback error: %r' % e)
        if self._running:
            try:
                transfer.submit()
            except usb1.USBError:
                pass

    def pump(self, seconds):
        deadline = time.time() + seconds
        while time.time() < deadline:
            try:
                self.ctx.handleEventsTimeout(0.02)
            except usb1.USBError:
                break


class ImvPreview:
    """Spawn imv window(s) on temp JPEGs, updated by atomic overwrite.

    imv auto-reloads a file when it is replaced, so no preview machinery lives
    here: just rewrite the temp JPEG with the latest frame's JPEG bytes.
    """

    def __init__(self, which):
        import subprocess
        import tempfile

        from PIL import Image

        self.dir = tempfile.mkdtemp(prefix='czur-imv-')
        self.paths = {}
        self.procs = []
        for i, name in enumerate(which):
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
                    'warning: could not spawn imv (%r); preview disabled'
                    % e,
                    flush=True,
                )

    def update(self, name, data):
        path = self.paths.get(name)
        if not path:
            return
        tmp = path + '.tmp'
        with open(tmp, 'wb') as f:
            f.write(data)
        os.replace(tmp, path)

    def close(self):
        import shutil
        import subprocess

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

    def on_frame(frame):
        pending.append(
            frame
        )  # lightweight: all I/O happens in the main loop

    with Scanner() as s:
        s.frame_callback = on_frame
        if args.cmd == 'identity':
            print(s.identity())
            return
        s.start_stream()

        preview = (
            None
            if args.no_preview
            else ImvPreview(['last'] + (['live'] if args.live else []))
        )
        left = args.left_page
        last_pair = None
        saved = 0

        def save(frame, name):
            path = os.path.join(args.outdir, name)
            with open(path, 'wb') as f:
                f.write(frame.data)
            print('%s -> %s' % (frame.label(), path), flush=True)

        def handle(frame):
            nonlocal left, last_pair, saved
            if not frame.is_still:
                if preview and args.live:
                    preview.update('live', frame.data)
                return
            wh = frame.size
            dim = '%dx%d' % wh if wh else 'unk'
            area = wh[0] * wh[1] if wh else 0
            if area > 8_000_000:  # full-resolution document frame
                L, R = left, left + 1
                save(frame, 'page_%03d_%03d_%s.jpg' % (L, R, dim))
                if preview:
                    preview.update('last', frame.data)
                last_pair = (L, R)
                left += 2
            else:  # preview-resolution laser / deskew-guide frame
                L, R = last_pair if last_pair else (left, left + 1)
                save(
                    frame,
                    '.page_%03d_%03d_deskew_guides_%s.jpg'
                    % (L, R, dim),
                )
            saved += 1

        print(
            'Streaming. First spread = pages %d/%d. Press the pedal to capture. Ctrl-C to stop.'
            % (left, left + 1),
            flush=True,
        )
        t0 = time.time()
        triggered = False
        try:
            while True:
                s.pump(0.2)
                while pending:
                    handle(pending.pop(0))
                el = time.time() - t0
                if (
                    args.cmd == 'trigger'
                    and not triggered
                    and el >= args.delay
                ):
                    print(
                        '>> sending software scan trigger', flush=True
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
        except KeyboardInterrupt:
            pass
        finally:
            while pending:
                handle(pending.pop(0))
            print('stats:', s.stats, flush=True)
            print(
                'saved %d still(s); next left page = %d'
                % (saved, left),
                flush=True,
            )
            if preview:
                preview.close()
