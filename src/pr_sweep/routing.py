from pathlib import Path
from typing import Any

from pr_sweep.models import Item, Pr


def feedback(pr: Pr, account: str, ignore_logins: list[str]) -> tuple[list[Item], list[str]]:  # noqa: ARG001
    return [], []


def route(  # noqa: PLR0913
    pr: Pr,  # noqa: ARG001
    items: list[Item],  # noqa: ARG001
    sent_ids: list[str],  # noqa: ARG001
    commenters: list[str],  # noqa: ARG001
    was_ready: bool,  # noqa: ARG001, FBT001
    ci_rounds: int,  # noqa: ARG001
) -> tuple[str, Any]:
    return "wait", ""


def review_due(review: dict[str, Any], state: dict[str, list[str]]) -> bool:  # noqa: ARG001
    return False


def load_state(state_dir: Path) -> dict[str, list[str]]:  # noqa: ARG001
    return {}


def save_state(state_dir: Path, state: dict[str, list[str]]) -> None:  # noqa: ARG001
    return None


def prune_state(state: dict[str, list[str]], listed_urls: set[str], profiles: set[str]) -> dict[str, list[str]]:  # noqa: ARG001
    return state
