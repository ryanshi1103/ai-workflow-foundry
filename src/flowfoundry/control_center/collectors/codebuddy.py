"""CodeBuddy CLI collector. Desktop WorkBuddy is not probed."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from ...executors.codebuddy import inspect_codebuddy
from ..model import Observation
from .common import observation_from_probe

PROVIDER = "codebuddy"
SOURCE = "codebuddy.cli.local"


def collect_codebuddy(
    *,
    now: datetime,
    home: Path,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[..., Any] | None = None,
    environ: dict[str, str] | None = None,
    status: dict[str, Any] | None = None,
) -> Observation:
    probe = status or inspect_codebuddy(
        which=which,
        runner=runner,
        environ=environ,
        home=home,
        now=now,
    )
    return observation_from_probe(probe, now=now, source=SOURCE)
