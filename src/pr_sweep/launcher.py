import time  # noqa: F401
from dataclasses import dataclass, field
from pathlib import Path

from pr_sweep.config import Repo
from pr_sweep.models import Pr
from pr_sweep.proc import run  # noqa: F401


@dataclass(kw_only=True)
class Ctx:
    dry_run: bool
    launch_cap: int
    created: int = 0
    state_dir: Path
    lines: list[str] = field(default_factory=list)


def find_session(profile: str, title: str, path: Path) -> str | None:  # noqa: ARG001
    return None


def ensure_worktree(repo: Repo, pr: Pr) -> Path:  # noqa: ARG001
    return repo.path


def deliver(profile: str, title: str, path: Path, text: str, ctx: Ctx) -> bool:  # noqa: ARG001, PLR0913
    return False
