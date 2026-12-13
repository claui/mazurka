"""Print the connected scanner's model, firmware, and serial."""

from __future__ import annotations

from .scanner import open_scanner


def cli() -> dict[str, str]:
    """Print model / firmware / serial of the connected scanner.

    :return: a dict with `model`, `firmware`, and `serial` keys.
    """
    with open_scanner() as scanner:
        return scanner.identity()
