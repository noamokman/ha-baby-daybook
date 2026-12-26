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


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def load_golden(name: str) -> dict:
    return json.loads((GOLDEN / name).read_text(encoding="utf-8"))
