from __future__ import annotations

import shutil
import uuid
from contextlib import contextmanager
from pathlib import Path


_TEST_TMP = Path(__file__).resolve().parent.parent / ".test-tmp"


@contextmanager
def local_tempdir():
    """A workspace-local temp dir created with plain mkdir.

    tempfile.mkdtemp() can create directories that the Windows DSH sandbox
    refuses to write into; normal mkdir inside the workspace does not have
    that problem, so the test suite stays self-contained and sandbox-safe.
    """
    _TEST_TMP.mkdir(parents=True, exist_ok=True)
    path = _TEST_TMP / f"t-{uuid.uuid4().hex[:10]}"
    path.mkdir()
    try:
        yield str(path)
    finally:
        shutil.rmtree(path, ignore_errors=True)

