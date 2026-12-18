from typing import Any

from pr_sweep.config import Config, Repo
from pr_sweep.models import Pr, Review
from pr_sweep.proc import run  # noqa: F401


def glab_user(repo: Repo) -> str:
    return ""


def glab_json(repo: Repo, endpoint: str) -> Any:
    return None


def list_mine(repo: Repo, cfg: Config, user: str) -> tuple[list[Pr], list[str], list[str]]:
    return [], [], []


def list_others(repo: Repo, cfg: Config, user: str) -> tuple[list[Review], list[str]]:
    return [], []


def url_prefix(repo: Repo) -> str:
    return ""
