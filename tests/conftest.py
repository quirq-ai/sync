from pathlib import Path

import pytest

from qqsync import mirror

POLICY = Path(__file__).resolve().parent.parent / "mirror" / "licences.json"


@pytest.fixture(autouse=True)
def licence_policy(monkeypatch):
    """Every test sees the repo's own licence policy, as `qqsync mirror check` reads it by default."""
    for name in ("ALLOWED", "FINGERPRINTS", "CLASSIFIER_IDS", "TEXT_IDS", "LICENCES_DIGEST"):
        monkeypatch.setattr(mirror, name, getattr(mirror, name))
    mirror.load_licences(POLICY)
