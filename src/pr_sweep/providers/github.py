from typing import Any

from pr_sweep.config import Config, Repo


def list_mine(repo: Repo, cfg: Config) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:  # noqa: ARG001
    return [], [], []


def list_others(repo: Repo, cfg: Config) -> tuple[list[dict[str, Any]], list[str]]:  # noqa: ARG001
    return [], []
