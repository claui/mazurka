"""The primary capture API: page writing, trigger policy, and session.

A :class:`CaptureSession` ties the raw-USB driver (:mod:`mazurka.scanner`)
to a :class:`PageWriter` (page numbering, naming, saving) and an optional
imv preview (:mod:`mazurka.preview`). The only difference between the
``stream`` and ``trigger`` commands is the :class:`TriggerPolicy`: wait for
pedal-born still frames, or fire a software trigger after a delay.
"""

from __future__ import annotations

from collections.abc import Callable
import contextlib
import os
import time
from typing import Any, Literal

from .logging import get_logger
from .preview import ImvPreview
from .scanner import Frame, Scanner, open_scanner

logger = get_logger(__name__)


class PageWriter:
    """Number, name, and save captured stills as page pairs.

    Full-resolution document frames advance the page counter by two and
    are saved as ``page_LLL_RRR_WxH.jpg``; preview-resolution laser/deskew
    frames are saved as hidden ``.page_LLL_RRR_deskew_guides_WxH.jpg``
    alongside the most recent spread.

    :param outdir: directory to write captures into (created if absent).
    :param left_page: left page number of the first spread (right = left+1).
    """

    def __init__(self, outdir: str, left_page: int = 0) -> None:
        os.makedirs(outdir, exist_ok=True)
        self._outdir = outdir
        self._left = left_page
        self._last_pair: tuple[int, int] | None = None
        self.saved = 0

    @property
    def left(self) -> int:
        """The left page number of the next spread to be captured."""
        return self._left

    def write(self, frame: Frame) -> str:
        """Save ``frame`` under its page-pair name and return the path."""
        wh = frame.size
        dim = f'{wh[0]}x{wh[1]}' if wh else 'unk'
        if frame.is_document:
            l, r = self._left, self._left + 1
            name = f'page_{l:03d}_{r:03d}_{dim}.jpg'
            self._last_pair = (l, r)
            self._left += 2
        else:
            l, r = self._last_pair or (self._left, self._left + 1)
            name = f'.page_{l:03d}_{r:03d}_deskew_guides_{dim}.jpg'
        path = os.path.join(self._outdir, name)
        with open(path, 'wb') as f:
            f.write(frame.data)
        self.saved += 1
        return path


class TriggerPolicy:
    """When to fire a software scan trigger, and when to auto-stop.

    :param delay:
        seconds after streaming starts to send one software trigger.
        ``None`` (the default) means manual mode: never trigger in software,
        just watch for unsolicited STI frames from the pedal/base button.
    :param grace:
        in software mode, seconds to keep streaming after the trigger
        before auto-stopping (lets the still frame arrive).
    """

    def __init__(
        self, delay: float | None = None, grace: float = 6.0
    ) -> None:
        self._delay = delay
        self._grace = grace
        self._fired = False

    def tick(self, elapsed: float) -> bool:
        """Advance to ``elapsed``; return True once when a trigger is due.

        This is a pure verdict: the caller (the capture loop) acts on it by
        triggering the scanner. The policy holds no device handle.
        """
        if (
            self._delay is not None
            and not self._fired
            and elapsed >= self._delay
        ):
            self._fired = True
            return True
        return False

    def finished(self, elapsed: float) -> bool:
        """Whether the policy wants to stop streaming on its own."""
        return (
            self._delay is not None
            and self._fired
            and elapsed >= self._delay + self._grace
        )


class CaptureSession:
    """Run a capture loop over an open scanner, saving and previewing stills.

    Use as a context manager: entering opens the scanner, starts the video
    stream, and spawns the preview windows; :meth:`run` pumps frames until
    the trigger policy finishes, ``secs`` elapses, or Ctrl-C is pressed.

    :param outdir: directory to write captures into.
    :param left_page: left page number of the first spread.
    :param policy: trigger policy; defaults to manual (pedal) mode.
    :param live: also open an imv window mirroring the live preview.
    :param no_preview: do not open any imv preview windows.
    """

    def __init__(
        self,
        outdir: str = 'captures',
        left_page: int = 0,
        policy: TriggerPolicy | None = None,
        live: bool = False,
        no_preview: bool = False,
    ) -> None:
        self._writer = PageWriter(outdir, left_page)
        self._policy = policy if policy is not None else TriggerPolicy()
        self._live = live
        self._no_preview = no_preview
        self._stack = contextlib.ExitStack()
        self._scanner: Scanner | None = None
        self._update: Callable[[str, bytes], None] = (
            lambda _name, _data: None
        )

    def __enter__(self) -> CaptureSession:
        self._scanner = self._stack.enter_context(open_scanner())
        self._scanner.start_stream()
        if not self._no_preview:
            which = ['last'] + (['live'] if self._live else [])
            self._update = self._stack.enter_context(ImvPreview(which))
        left = self._writer.left
        logger.info(
            'Streaming. First spread = pages %d/%d. '
            'Press the pedal to capture. Ctrl-C to stop.',
            left,
            left + 1,
        )
        return self

    def _handle(self, frame: Frame) -> None:
        if not frame.is_still:
            self._update('live', frame.data)
            return
        path = self._writer.write(frame)
        logger.info('%s -> %s', frame.label(), path)
        if frame.is_document:
            self._update('last', frame.data)

    def run(self, secs: float = 0.0) -> None:
        """Pump frames until the policy finishes, ``secs`` elapses, or Ctrl-C.

        :param secs: stop after this many seconds; ``0`` means run until
            the trigger policy finishes or Ctrl-C is pressed.
        """
        scanner = self._scanner
        assert scanner is not None  # only valid inside the context
        t0 = time.time()
        with contextlib.suppress(KeyboardInterrupt):
            # pylint: disable-next=while-used  # `while` is justified here
            while not (
                self._policy.finished(elapsed := time.time() - t0)
                or (secs and elapsed >= secs)
            ):
                scanner.pump(0.2)
                for frame in scanner.frames():
                    self._handle(frame)
                if self._policy.tick(elapsed):
                    logger.info('sending software scan trigger')
                    scanner.trigger()

    def __exit__(self, *_: Any) -> Literal[False]:
        if self._scanner is not None:
            logger.info('stats: %s', self._scanner.stats)
        logger.info(
            'saved %d still(s); next left page = %d',
            self._writer.saved,
            self._writer.left,
        )
        self._stack.close()
        return False
