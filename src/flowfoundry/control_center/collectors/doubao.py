"""Doubao / Volcano Ark collector. Missing route stays on the page."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from ...executors.doubao import inspect_doubao
from ..model import Observation
from .common import observation_from_probe

PROVIDER = "doubao"
SOURCE = "doubao.ark.coding-plan"


def collect_doubao(
    *,
    now: datetime,
    home: Path,
    environ: Mapping[str, str] | None = None,
    opener: Any = None,
    status: dict[str, Any] | None = None,
) -> Observation:
    del opener
    probe = status or inspect_doubao(environ=environ, home=home, now=now)
    return observation_from_probe(probe, now=now, source=SOURCE)
