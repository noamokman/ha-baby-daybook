"""Shared test fixtures."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest_plugins = ["pytest_homeassistant_custom_component"]

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN = Path(__file__).parent / "golden"

# Adam, the confirmed account: born 2025-08-04, one nap in the app.
ADAM_BIRTHDAY_LOCAL = "2025-08-04T00:00:00"
ADAM_BIRTHDAY_MILLIS = 1754262000000


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let the tests load ``custom_components/baby_daybook``."""
    yield


class QuietActivityStream:
    """An ``ActivityStream`` stand-in that opens nothing and yields nothing.

    The coordinator starts one live activity stream per baby. A test must not
    reach the real Firestore endpoint, so this replaces the stream factory unless
    a test supplies its own; the empty generator ends at once, so the consumer
    task finishes and leaves no lingering task behind.
    """

    def __init__(self, *args, **kwargs) -> None:
        self.args = args
        self.kwargs = kwargs
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True

    async def stream(self):
        if False:  # pragma: no cover - makes this an async generator
            yield


@pytest.fixture(autouse=True)
def no_live_activity_streams(monkeypatch: pytest.MonkeyPatch):
    """Point the coordinator's stream factory at a quiet stand-in by default."""
    monkeypatch.setattr(
        "custom_components.baby_daybook.coordinator.ActivityStream",
        QuietActivityStream,
    )
    yield


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def load_golden(name: str) -> dict:
    return json.loads((GOLDEN / name).read_text(encoding="utf-8"))
