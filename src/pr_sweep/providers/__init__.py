import json
from collections.abc import Callable
from datetime import datetime
from fnmatch import fnmatchcase
from subprocess import CompletedProcess
from typing import TYPE_CHECKING, Any, TypeVar

from pr_sweep.errors import Failed
from pr_sweep.models import Thread

if TYPE_CHECKING:
    from pr_sweep.config import Config

SHAPE_ERRORS = (LookupError, TypeError, ValueError, AttributeError)
SUMMARY_WIDTH = 100

T = TypeVar("T")


def one_line(text: str) -> str:
    return " ".join(text.split())


def summary(text: str) -> str:
    text = one_line(text)
    return text if len(text) <= SUMMARY_WIDTH else text[: SUMMARY_WIDTH - 3] + "..."


def reason(result: CompletedProcess[str]) -> str:
    return one_line(result.stderr or result.stdout) or f"exit {result.returncode}"


def unexpected(error: Exception) -> str:
    return f"the answer has an unexpected shape ({type(error).__name__} {one_line(str(error))})"


def typed(node: Any, kind: type[T], *keys: str) -> T:
    value = node
    for key in keys:
        value = value[key]
    if type(value) is not kind:
        raise Failed(f"{'.'.join(keys)} has the wrong type")
    return value


def moment(node: Any, key: str) -> datetime:
    value = datetime.fromisoformat(typed(node, str, key))
    if value.tzinfo is None:
        raise Failed(f"{key} has no timezone")
    return value


def stale_skip(cfg: "Config", cutoff: datetime | None, read: Callable[[], datetime]) -> str | None:
    if cutoff is not None and read() < cutoff:
        return f"older than {cfg.review_max_age_days} days"
    return None


def is_bot(login: str, patterns: list[str]) -> bool:
    return any(fnmatchcase(login.lower(), pattern.lower().replace("[", "[[]")) for pattern in patterns)


def thread_of(thread_id: str, authors: list[tuple[str, bool]], account: str) -> Thread:
    author, opened_by_bot = authors[0] if authors else ("ghost", False)
    blocking = not opened_by_bot or any(not bot and login.lower() != account.lower() for login, bot in authors[1:])
    item_id = f"{thread_id}:person" if opened_by_bot and blocking else thread_id
    return Thread(thread_id, author, blocking, item_id)


def parse_json(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        raise Failed("the answer is not JSON") from None


def collect(
    nodes: list[Any],
    url_of: Callable[[Any], str | None],
    read: Callable[[Any, str | None], T | None],
) -> tuple[list[T], list[str], list[str]]:
    found: list[T] = []
    failures: list[str] = []
    drafts: list[str] = []
    for node in nodes:
        url = url_of(node)
        label = url or "a PR without a url"
        try:
            item = read(node, url)
            if item is None:
                drafts.append(label)
            else:
                found.append(item)
        except Failed as error:
            failures.append(f"{label}: {error}")
        except SHAPE_ERRORS as error:
            failures.append(f"{label}: {unexpected(error)}")
    return found, failures, drafts
