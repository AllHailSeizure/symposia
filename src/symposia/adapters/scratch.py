"""Empty scratch directories for spawned CLI seats."""

from __future__ import annotations

import contextlib
import tempfile
from collections.abc import Iterator


@contextlib.contextmanager
def isolated_scratch_directory(prefix: str) -> Iterator[str]:
    """Yield a private empty working directory and delete it afterward."""

    with tempfile.TemporaryDirectory(prefix=prefix) as cwd:
        yield cwd
