"""Muse Code collector. A missing entitlement stays visible as PLAN_REQUIRED."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from ...executors.muse import inspect_muse
from ..model import Observation
from .common import observation_from_probe

PROVIDER = "muse"
SOURCE = "muse.cli.local"


def collect_muse(
    *,
    now: datetime,
    home: Path,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[..., Any] | None = None,
    environ: dict[str, str] | None = None,
    status: dict[str, Any] | None = None,
) -> Observation:
    probe = status or inspect_muse(
        which=which,
        runner=runner,
        environ=environ,
        home=home,
        now=now,
    )
    return observation_from_probe(probe, now=now, source=SOURCE)
