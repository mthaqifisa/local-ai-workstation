"""Which secrets LAW takes from where: paid cloud keys are opt-in only (ADR-0037)."""

from __future__ import annotations

from pathlib import Path

import pytest

from law import secrets


def test_paid_cloud_keys_are_never_taken_from_the_environment(tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-from-the-shell")
    values, changed = secrets.ensure(tmp_path / ".env")
    assert "ANTHROPIC_API_KEY" not in values and "ANTHROPIC_API_KEY" not in changed


def test_paid_cloud_keys_come_back_from_an_exported_secrets_file(tmp_path: Path) -> None:
    values, _ = secrets.ensure(tmp_path / ".env", imported={"OPENAI_API_KEY": "sk-exported"})
    assert values["OPENAI_API_KEY"] == "sk-exported"
