import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from make_fixtures import build  # noqa: E402


@pytest.fixture(scope="session")
def fixtures() -> Path:
    return build()
