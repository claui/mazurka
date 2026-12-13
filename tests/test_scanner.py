# pylint: disable=magic-value-comparison, missing-function-docstring

"""Scanner-free tests for the driver's frame reassembly and validation."""

from __future__ import annotations

from collections.abc import Generator, Iterable

import pytest

from mazurka.scanner import FLAG_EOF, FLAG_STI, Frame, FrameReassembler


def _packets(data: bytes, sti: bool) -> Generator[bytes]:
    """Generate 2-byte-header UVC ISO packets for ``data``, EOF on the last."""
    step = 1000
    for off in range(0, len(data), step):
        flags = FLAG_STI if sti else 0
        if off + step >= len(data):
            flags |= FLAG_EOF
        yield bytes([2, flags]) + data[off : off + step]


@pytest.fixture(name='jpeg_payload')
def fixture_jpeg_payload() -> bytes:
    return b'\xff\xd8' + b'\x00' * 6000 + b'\xff\xd9'


@pytest.fixture(name='still_packets')
def fixture_still_packets(jpeg_payload: bytes) -> Generator[bytes]:
    return _packets(jpeg_payload, sti=True)


@pytest.fixture(name='preview_packets')
def fixture_preview_packets(jpeg_payload: bytes) -> Generator[bytes]:
    return _packets(jpeg_payload, sti=False)


@pytest.fixture(name='reassembler')
def fixture_reassembler() -> FrameReassembler:
    return FrameReassembler()


@pytest.fixture(name='truncated_frame')
def fixture_truncated_frame() -> Frame:
    return Frame(b'\xff\xd8truncated', True, 0.0)


def test_reassembles_one_still(
    reassembler: FrameReassembler, still_packets: Iterable[bytes]
) -> None:
    for packet in still_packets:
        reassembler.enqueue(packet)

    frames = list(reassembler.frames())

    assert len(frames) == 1
    assert frames[0].is_still
    assert frames[0].valid
    assert reassembler.stats['stills'] == 1
    assert reassembler.stats['frames'] == 1


def test_preview_frame_not_still(
    reassembler: FrameReassembler, preview_packets: Iterable[bytes]
) -> None:
    for packet in preview_packets:
        reassembler.enqueue(packet)

    frames = list(reassembler.frames())

    assert len(frames) == 1
    assert not frames[0].is_still
    assert reassembler.stats['stills'] == 0


def test_incomplete_frame_invalid(truncated_frame: Frame) -> None:
    assert not truncated_frame.valid
    assert 'INCOMPLETE' in truncated_frame.label()
