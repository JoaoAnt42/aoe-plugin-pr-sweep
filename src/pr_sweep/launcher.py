from pathlib import Path
from typing import Any

from pr_sweep.config import Repo


def find_session(profile: str, title: str, path: Path) -> str | None:  # noqa: ARG001
    return None


def ensure_worktree(repo: Repo, pr: dict[str, Any]) -> Path | None:  # noqa: ARG001
    return None


def deliver(profile: str, title: str, path: Path, text: str, ctx: Any) -> bool:  # noqa: ARG001, PLR0913
    return False
