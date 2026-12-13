"""Live preview windows backed by the imv image viewer.

imv auto-reloads a file when it is replaced, so no preview machinery lives
here beyond spawning the viewer and atomically overwriting temp JPEGs with
the latest frame's bytes.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
import contextlib
import os
import shutil
import subprocess
import tempfile
import time
from typing import Any, Literal, override

from PIL import Image


class ImvPreview(
    contextlib.AbstractContextManager[Callable[[str, bytes], None]]
):
    """Spawn imv window(s) on temp JPEGs, updated by atomic overwrite.

    Entering the context returns an ``update(name, data)`` callable that
    rewrites the named window's JPEG. Names without a window are ignored.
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
        """Atomically overwrite the named window's JPEG with ``data``."""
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
