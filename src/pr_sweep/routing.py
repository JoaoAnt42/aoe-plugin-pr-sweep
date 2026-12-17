from pathlib import Path
from typing import Any


def route(  # noqa: PLR0913
    pr: dict[str, Any],  # noqa: ARG001
    items: list[Any],  # noqa: ARG001
    sent_ids: list[str],  # noqa: ARG001
    commenters: list[str],  # noqa: ARG001
    was_ready: bool,  # noqa: ARG001, FBT001
    ci_rounds: int,  # noqa: ARG001
) -> tuple[str, str | None]:
    return "wait", None


def review_due(review: dict[str, Any], state: dict[str, list[str]]) -> bool:  # noqa: ARG001
    return False


def load_state(state_dir: Path) -> dict[str, list[str]]:  # noqa: ARG001
    return {}


def save_state(state_dir: Path, state: dict[str, list[str]]) -> None:
    return None
