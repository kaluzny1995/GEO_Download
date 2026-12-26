from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest

from model import ReverseGeocodeConfig


class MockLogger(logging.Logger):
    """Shared test logger that records messages for assertion."""

    def __init__(self, name: str = "mock") -> None:
        super().__init__(name)
        self.messages: list[tuple[str, str]] = []

    def info(self, msg: object, *args: object, **kwargs: Any) -> None:
        assert isinstance(msg, str)
        self.messages.append(("INFO", msg))

    def error(self, msg: object, *args: object, **kwargs: Any) -> None:
        assert isinstance(msg, str)
        self.messages.append(("ERROR", msg))

    def warning(self, msg: object, *args: object, **kwargs: Any) -> None:
        assert isinstance(msg, str)
        self.messages.append(("WARNING", msg))


def create_downloader(downloader_cls: type, logger: logging.Logger | None = None, **kwargs: Any) -> Any:
    """Shared factory: build a downloader for a test with a MockLogger unless one is given."""
    return downloader_cls(logger=logger if logger is not None else MockLogger(), **kwargs)


@pytest.fixture(autouse=True)
def _isolated_reverse_geocode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point every downloader at a throwaway lookup and stub the geocode API.

    Tests must never read or extend the shared ``data/reverse_geocode.csv``:
    a coordinate the real lookup misses would query Nominatim for real and
    persist the answer into the repository's data file.
    """
    isolated = ReverseGeocodeConfig(file=str(tmp_path / "reverse_geocode.csv"))
    monkeypatch.setattr("downloader.base.ReverseGeocodeConfig", lambda *args, **kwargs: isolated)
    monkeypatch.setattr("reverse_geocode.reverse_geocode", lambda *args, **kwargs: ("US", "MT"))
