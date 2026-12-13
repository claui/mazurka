# pylint: disable=magic-value-comparison, missing-function-docstring

"""Scanner-free tests for the capture API: page writing, policy, and loop."""

from __future__ import annotations

from pathlib import Path

from mazurka.api import PageWriter, TriggerPolicy
from mazurka.scanner import Frame


class FakeFrame(Frame):
    """A Frame with a controllable size, for naming/classification tests."""

    def __init__(
        self, dims: tuple[int, int] | None, is_still: bool = True
    ) -> None:
        super().__init__(b'\xff\xd8fake\xff\xd9', is_still, 0.0)
        self._dims = dims

    @property
    def size(self) -> tuple[int, int] | None:
        return self._dims


def test_document_frame_advances_two(tmp_path: Path) -> None:
    writer = PageWriter(str(tmp_path), left_page=0)
    path = writer.write(FakeFrame((7424, 5568)))
    assert path.endswith('page_000_001_7424x5568.jpg')
    assert writer.left == 2
    assert writer.saved == 1


def test_guides_frame_uses_last_pair(tmp_path: Path) -> None:
    writer = PageWriter(str(tmp_path), left_page=4)
    writer.write(FakeFrame((7424, 5568)))  # pages 4/5, left -> 6
    path = writer.write(FakeFrame((1536, 1152)))  # guides for 4/5
    assert path.endswith('.page_004_005_deskew_guides_1536x1152.jpg')
    assert writer.left == 6
    assert writer.saved == 2


def test_guides_before_any_document(tmp_path: Path) -> None:
    writer = PageWriter(str(tmp_path), left_page=2)
    path = writer.write(FakeFrame((1536, 1152)))
    assert path.endswith('.page_002_003_deskew_guides_1536x1152.jpg')
    assert writer.left == 2


def test_unknown_size_named_unk(tmp_path: Path) -> None:
    writer = PageWriter(str(tmp_path))
    path = writer.write(FakeFrame(None))
    assert path.endswith('.page_000_001_deskew_guides_unk.jpg')


def test_is_document_threshold() -> None:
    assert FakeFrame((7424, 5568)).is_document
    assert not FakeFrame((1536, 1152)).is_document
    assert not FakeFrame(None).is_document


def test_pedal_policy_never_triggers() -> None:
    policy = TriggerPolicy()
    assert not policy.tick(100.0)
    assert not policy.finished(100.0)


def test_software_policy_triggers_once_then_finishes() -> None:
    policy = TriggerPolicy(delay=3.0, grace=6.0)
    assert not policy.tick(2.0)
    assert policy.tick(3.0)  # due: fires once
    assert not policy.tick(4.0)  # latched
    assert not policy.finished(8.0)
    assert policy.finished(9.0)
