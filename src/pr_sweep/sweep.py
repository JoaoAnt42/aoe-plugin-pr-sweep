from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from pr_sweep.config import Config
from pr_sweep.proc import run  # noqa: F401


@dataclass
class RunResult:
    lines: list[str] = field(default_factory=list)
    failures: int = 0


def run_once(cfg: Config, state_dir: Path, now: datetime) -> RunResult:  # noqa: ARG001
    return RunResult()
