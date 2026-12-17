from pr_sweep.config import Config, Repo
from pr_sweep.models import Pr, Review
from pr_sweep.proc import run  # noqa: F401


def list_mine(repo: Repo, cfg: Config) -> tuple[list[Pr], list[str], list[str]]:  # noqa: ARG001
    return [], [], []


def list_others(repo: Repo, cfg: Config) -> tuple[list[Review], list[str]]:  # noqa: ARG001
    return [], []
