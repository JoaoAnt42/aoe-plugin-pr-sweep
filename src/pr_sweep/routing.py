import json
from pathlib import Path
from typing import Any

from pr_sweep.errors import Failed
from pr_sweep.models import Item, Note, Pr, Review, Thread
from pr_sweep.providers import is_bot

BAD_CHECKS = ("FAILURE", "ERROR")
URL_PREFIXES = ("review:", "review-wait:", "review-held:", "undelivered:")


def _fresh_notes(pr: Pr, account: str, ignore_logins: list[str]) -> list[Note]:
    return [
        note
        for note in pr.notes
        if note.state != "APPROVED"
        and note.author.lower() != account.lower()
        and not is_bot(note.author, ignore_logins)
        and note.body.strip()
        and note.at > pr.committed
    ]


def _thread_note(thread: Thread) -> str:
    if not thread.blocking:
        return " (bot)"
    return " (bot, a person replied)" if thread.item_id != thread.id else ""


def feedback(pr: Pr, account: str, ignore_logins: list[str]) -> tuple[list[Item], list[str]]:
    fresh = _fresh_notes(pr, account, ignore_logins)
    items: dict[str, Item] = {}

    def add(item_id: str, text: str) -> None:
        items.setdefault(item_id, Item(item_id, text))

    if pr.items is not None:
        for item in pr.items:
            add(item.id, item.text)
    else:
        for thread in pr.threads:
            add(thread.item_id, f"unresolved review thread by {thread.author}{_thread_note(thread)}")
        if pr.decision == "CHANGES_REQUESTED":
            asked = [note for note in pr.notes if note.state == "CHANGES_REQUESTED"]
            if asked:
                add(asked[-1].id, f"changes requested by {asked[-1].author}")
            else:
                add("changes-requested:" + pr.sha, "changes requested")
        for note in fresh:
            add(note.id, f"{note.kind} by {note.author}")
    if pr.mergeable == "CONFLICTING":
        add("conflict:" + pr.sha, f"merge conflict on {pr.sha[:7]}")
    if pr.rollup in BAD_CHECKS:
        add("ci:" + pr.sha, f"checks {pr.rollup.lower()} on {pr.sha[:7]}")
    return list(items.values()), list(dict.fromkeys(note.author for note in fresh if note.person))


def _waiting_for(pr: Pr, commenters: list[str], *, was_ready: bool) -> str | None:
    unknown = pr.mergeable == "UNKNOWN"
    gates = (
        (pr.decision != "APPROVED", f"not approved ({pr.decision or 'no review'})"),
        (pr.rollup != "SUCCESS", f"checks {(pr.rollup or 'none').lower()}"),
        (unknown and not was_ready, "mergeability unknown"),
        (not unknown and pr.mergeable != "MERGEABLE", f"not mergeable ({pr.mergeable})"),
        (any(thread.blocking for thread in pr.threads), "unresolved threads"),
        (bool(commenters), f"comments since last push (by {', '.join(commenters)})"),
    )
    return next((reason for failed, reason in gates if failed), None)


def _ci_ids(sent_ids: list[str]) -> list[str]:
    return [sent for sent in sent_ids if sent.startswith("ci:")]


def route(  # noqa: PLR0913, PLR0917
    pr: Pr,
    items: list[Item],
    sent_ids: list[str],
    commenters: list[str],
    was_ready: bool,  # noqa: FBT001
    ci_rounds: int,
) -> tuple[str, Any]:
    new = [item for item in items if item.id not in sent_ids]
    if len(_ci_ids(sent_ids)) >= ci_rounds:
        held = [item for item in new if item.id.startswith("ci:")]
        new = [item for item in new if item not in held]
        if held and not new:
            return "capped", held
    if new:
        return "receive", new
    waiting = _waiting_for(pr, commenters, was_ready=was_ready)
    return ("wait", waiting) if waiting else ("ready", None)


def ci_spent(pr: Pr, sent_ids: list[str], ci_rounds: int) -> bool:
    if pr.rollup not in BAD_CHECKS:
        return False
    rounds = _ci_ids(sent_ids)
    head = "ci:" + pr.sha
    return (rounds.index(head) if head in rounds else len(rounds)) >= ci_rounds


def review_due(review: Review, state: dict[str, list[str]]) -> bool:
    if f"review-held:{review.url}" in state and review.skip in (None, "reviewed by me on this head"):
        return True
    saved = state.get(f"review:{review.url}")
    return review.skip is None and (not saved or review.sha != saved[0])


def load_state(state_dir: Path, name: str = "state.json") -> dict[str, list[str]]:
    path = state_dir / name
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except ValueError as error:
        raise Failed(f"{path} is not valid JSON: {error}") from error
    if not isinstance(state, dict) or not all(
        isinstance(ids, list) and all(isinstance(item, str) for item in ids) for ids in state.values()
    ):
        raise Failed(f"{path} must map keys to lists of ids")
    return state


def save_state(state_dir: Path, state: dict[str, Any], name: str = "state.json") -> None:
    path = state_dir / name
    pending = path.with_name(path.name + ".tmp")
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        pending.write_text(json.dumps(state, indent=2) + "\n")
        pending.replace(path)
    except OSError as error:
        raise Failed(f"cannot save {path}: {error}") from error


def _kept(key: str, listed_urls: set[str]) -> bool:
    for prefix in URL_PREFIXES:
        if key.startswith(prefix):
            return key[len(prefix) :] in listed_urls
    return key in listed_urls


def prune_state(state: dict[str, list[str]], listed_urls: set[str]) -> dict[str, list[str]]:
    return {key: ids for key, ids in state.items() if _kept(key, listed_urls)}
