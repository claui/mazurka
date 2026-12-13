"""Stream a preview, saving each pedal-captured still to the output dir."""

from __future__ import annotations

from .api import CaptureSession, TriggerPolicy


def cli(
    *,
    outdir: str = 'captures',
    left_page: int = 0,
    secs: float = 0.0,
    live: bool = False,
    no_preview: bool = False,
) -> None:
    """Stream a preview; save every STI still to the output directory.

    Press the pedal (or the camera button on the unit's base) to capture.

    :param outdir:
        directory to write captures into. The default is `captures`.
    :param left_page:
        left page of the first spread (right = left+1); +2 per capture.
    :param secs:
        stop after this many seconds. `0` means run until Ctrl-C.
    :param live:
        also open an imv window mirroring the live preview.
    :param no_preview:
        do not open imv preview windows.
    """
    with CaptureSession(
        outdir, left_page, TriggerPolicy(), live, no_preview
    ) as session:
        session.run(secs)
