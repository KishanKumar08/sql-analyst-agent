"""Tests must not depend on the developer's own .env or shell settings."""
import os

import pytest

_PREFIXES = ("AGENT_", "AZURE_OPENAI_", "OPENAI_", "ANTHROPIC_")


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in list(os.environ):
        if name.startswith(_PREFIXES) or name == "DATABASE_URL":
            monkeypatch.delenv(name)
