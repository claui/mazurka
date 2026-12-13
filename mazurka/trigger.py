"""Test the capture path without a pedal, via a delayed software trigger."""

from __future__ import annotations

from .api import CaptureSession, TriggerPolicy


def cli(  # pylint: disable=too-many-arguments  # one parameter per CLI flag
    *,
    outdir: str = 'captures',
    left_page: int = 0,
    secs: float = 12.0,
    delay: float = 3.0,
    live: bool = False,
    no_preview: bool = False,
) -> None:
    """Stream and send a software scan trigger after a delay.

    Tests the capture path without needing the pedal.

    :param outdir:
        directory to write captures into. The default is `captures`.
    :param left_page:
        left page of the first spread (right = left+1); +2 per capture.
    :param secs:
        stop after this many seconds. `0` means run until the trigger
        policy finishes or Ctrl-C.
    :param delay:
        seconds after streaming starts to send the software trigger.
    :param live:
        also open an imv window mirroring the live preview.
    :param no_preview:
        do not open imv preview windows.
    """
    with CaptureSession(
        outdir, left_page, TriggerPolicy(delay), live, no_preview
    ) as session:
        session.run(secs)
