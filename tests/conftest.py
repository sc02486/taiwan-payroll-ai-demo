"""Guard: tests must never change the real data/ or output/ folders.

Every test that runs the program writes to its own temporary folder. If a
test forgets to, this fails the run instead of silently changing demo data.
"""

import hashlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WATCHED = [ROOT / "data", ROOT / "output", ROOT / "config"]


def _fingerprint() -> dict[str, str]:
    result = {}
    for folder in WATCHED:
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                result[str(path.relative_to(ROOT))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


@pytest.fixture(autouse=True)
def repo_data_untouched():
    before = _fingerprint()
    yield
    after = _fingerprint()
    changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
    assert not changed, f"測試改動咗 repo 入面嘅檔案: {changed}"
