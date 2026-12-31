import json
import math
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from pr_sweep.config import Repo, parse_remote
from pr_sweep.errors import Failed
from pr_sweep.models import Pr
from pr_sweep.proc import run
from pr_sweep.providers import reason, typed

CONFIRM_SECONDS = 70
SLOW_SECONDS = 180
EXECUTE_PROMPT = "Read {kickoff} and execute it. Follow its instructions exactly. Start now."
PANE_TAIL_LINES = 15
PANE_ERRORS = (
    (
        "signed out",
        re.compile(
            r"^\W*(API Error: 401\b|Invalid API key|OAuth (access )?token (has expired|is invalid)|Please run /login)",
            re.IGNORECASE,
        ),
    ),
    (
        "hit a usage limit",
        re.compile(r"^\W*(You've hit your (usage )?limit|Claude AI usage limit reached)", re.IGNORECASE),
    ),
    ("billing: credit balance too low", re.compile(r"^\W*Credit balance is too low", re.IGNORECASE)),
)
API_ERROR = re.compile(r"^\W*API Error: (\d{3})\b")
UNREAD = "pane unread"


@dataclass(kw_only=True)
class Ctx:
    state_dir: Path
    created: int = 0
    opened: dict[str, str] = field(default_factory=dict)
    landed: str | None = None


class Target(NamedTuple):
    profile: str
    title: str
    path: Path
    kickoff: str
    prompt: str = EXECUTE_PROMPT


class Live(NamedTuple):
    id: str
    title: str
    created_at: str
    path: str | None


def _live(item: Any) -> Live:
    path = item.get("path")
    return Live(
        typed(item, str, "id"),
        typed(item, str, "title"),
        typed(item, str, "created_at"),
        path if isinstance(path, str) else None,
    )


def _live_sessions(profile: str) -> list[Live]:
    result = run(["aoe", "list", "--json", "--all", "-p", profile])
    if result.returncode:
        raise Failed(reason(result))
    try:
        return [
            _live(item) for item in json.loads(result.stdout) if item["state"] == "live" and item["profile"] == profile
        ]
    except (ValueError, LookupError, TypeError, Failed):
        raise Failed("aoe list gave an unexpected answer") from None


def _at(session: Live, path: Path) -> bool:
    return session.path is not None and os.path.realpath(session.path) == os.path.realpath(path)


def _newest(live: list[Live], title: str) -> Live | None:
    titled = [session for session in live if session.title == title]
    return max(titled, key=lambda session: session.created_at) if titled else None


def _titled(live: list[Live], title: str) -> str | None:
    newest = _newest(live, title)
    return newest.id if newest else None


def find_inbox(profile: str, title: str) -> str | None:
    return _titled(_live_sessions(profile), title)


def owned_sessions(profile: str, owned: Callable[[str], bool]) -> list[Live]:
    return [session for session in _live_sessions(profile) if owned(session.title)]


def busy_title(profile: str, owned: Callable[[str], bool]) -> str | None:
    mine = owned_sessions(profile, owned)
    return max(mine, key=lambda session: session.created_at).title if mine else None


def _here(profile: str, path: Path) -> list[Live]:
    return [session for session in _live_sessions(profile) if _at(session, path)]


def find_session(profile: str, title: str, path: Path, review_title: str) -> Live | None:
    here = _here(profile, path)
    return _newest(here, title) or next((session for session in here if session.title != review_title), None)


def review_session(profile: str, path: Path, title: str) -> str | None:
    return _titled(_here(profile, path), title)


def _git(
    repo: Repo, *args: str, env: dict[str, str] | None = None, timeout: int = 60
) -> subprocess.CompletedProcess[str]:
    return run(["git", "-C", str(repo.path), *args], env=env, timeout=timeout)


def _remote_naming(repo: Repo, head_repo: str) -> str:
    result = _git(repo, "remote", "-v")
    if result.returncode:
        raise Failed(f"git remote failed: {reason(result)}")
    hosted = {"host": "gitlab", "gitlab_host": repo.gitlab_host} if repo.gitlab_host else {"host": "github"}
    for line in result.stdout.splitlines():
        name, _, rest = line.partition("\t")
        url, _, tail = rest.partition(" ")
        parsed = parse_remote(url, [repo.gitlab_host]) if tail.startswith("(fetch)") else None
        if parsed and parsed[1] == hosted and parsed[0].lower() == head_repo.lower():
            return name
    raise Failed(f"no remote of the checkout names {head_repo}")


def _fork_remote(repo: Repo, pr: Pr) -> str:
    if not pr.head_repo:
        raise Failed("its head repo is gone")
    return _remote_naming(repo, pr.head_repo)


def _check_tracks(repo: Repo, pr: Pr, remote: str) -> None:
    tracked = _git(repo, "config", "--get", f"branch.{pr.branch}.remote")
    if tracked.returncode == 1:
        contains = _git(repo, "merge-base", "--is-ancestor", pr.sha, f"refs/heads/{pr.branch}")
        if contains.returncode not in (0, 1, 128):
            raise Failed(f"cannot compare {pr.branch} with the PR's head: {reason(contains)}")
        if contains.returncode:
            why = "it has no upstream and doesn't contain the PR's head"
            raise Failed(f"local {pr.branch} does not track {remote}: {why}")
    elif tracked.returncode:
        raise Failed(f"cannot read the upstream of {pr.branch}: {reason(tracked)}")
    elif tracked.stdout.strip() != remote:
        raise Failed(f"local {pr.branch} does not track {remote}")


def worktree_for(repo: Repo, pr: Pr) -> Path | None:
    result = _git(repo, "worktree", "list", "--porcelain")
    if result.returncode:
        raise Failed(f"git worktree list failed: {reason(result)}")
    where = None
    for line in result.stdout.splitlines():
        if line.startswith("worktree "):
            where = line.removeprefix("worktree ")
        elif line == f"branch refs/heads/{pr.branch}" and where:
            if pr.head_repo is not None:
                _check_tracks(repo, pr, _fork_remote(repo, pr))
            return Path(where)
    return None


def _fast_forward(repo: Repo, remote_name: str, branch: str, local: str) -> None:
    remote = _git(repo, "rev-parse", "--verify", f"refs/remotes/{remote_name}/{branch}")
    if remote.returncode:
        raise Failed(f"{remote_name}/{branch} is missing: {reason(remote)}")
    head = remote.stdout.strip()
    if head == local:
        return
    if _git(repo, "merge-base", "--is-ancestor", local, head).returncode == 0:
        moved = _git(repo, "update-ref", f"refs/heads/{branch}", head, local)
        if moved.returncode:
            raise Failed(f"cannot fast-forward {branch}: {reason(moved)}")
    elif _git(repo, "merge-base", "--is-ancestor", head, local).returncode:
        raise Failed(f"local {branch} has diverged from {remote_name}/{branch}")


def worktree_target(repo: Repo, pr: Pr) -> Path:
    return Path(f"{repo.path}-worktrees/{pr.branch.replace('/', '-')}")


def _ssh_command(repo: Repo) -> str:
    if os.environ.get("GIT_SSH_COMMAND"):
        return os.environ["GIT_SSH_COMMAND"]
    configured = _git(repo, "config", "--get", "core.sshCommand")
    return (not configured.returncode and configured.stdout.strip()) or "ssh"


def ensure_worktree(repo: Repo, pr: Pr) -> Path:
    existing = worktree_for(repo, pr)
    if existing:
        return existing
    remote = _fork_remote(repo, pr) if pr.head_repo is not None else "origin"
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_SSH_COMMAND": f"{_ssh_command(repo)} -o BatchMode=yes",
    }
    fetched = _git(repo, "fetch", remote, pr.branch, env=env, timeout=SLOW_SECONDS)
    if fetched.returncode:
        raise Failed(f"fetch failed: {reason(fetched)}")
    local = _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{pr.branch}")
    target = worktree_target(repo, pr)
    start = [str(target), pr.branch]
    if not local.returncode:
        if pr.head_repo:
            _check_tracks(repo, pr, remote)
        _fast_forward(repo, remote, pr.branch, local.stdout.strip())
    elif pr.head_repo:
        start = ["-b", pr.branch, str(target), f"{remote}/{pr.branch}"]
    added = _git(repo, "worktree", "add", *start)
    if added.returncode:
        raise Failed(f"worktree add failed: {reason(added)}")
    return target


def _capture_command(profile: str, session_id: str) -> list[str]:
    return ["aoe", "session", "capture", "-p", profile, session_id, "--strip-ansi", "-n", "200"]


def _pane_error(pane: str) -> str | None:
    lines = [line.strip() for line in pane.splitlines() if line.strip()]
    for line in reversed(lines[-PANE_TAIL_LINES:]):
        for text, pattern in PANE_ERRORS:
            if pattern.match(line):
                return text
        if code := API_ERROR.match(line):
            return f"API error {code[1]}"
    return None


def stall_reason(profile: str, session_id: str) -> str | None:
    shown = run(["aoe", "session", "show", "--json", "-p", profile, session_id])
    if shown.returncode:
        raise Failed(reason(shown))
    try:
        status = typed(json.loads(shown.stdout), str, "status").lower()
    except (ValueError, LookupError, TypeError, Failed):
        raise Failed("aoe session show gave an unexpected answer") from None
    if status == "error":
        return "the agent exited"
    if status == "stopped":
        return "stopped"
    if status != "idle":
        return None
    captured = run(_capture_command(profile, session_id))
    return UNREAD if captured.returncode else _pane_error(captured.stdout)


def _kickoff_landed(profile: str, session_id: str, kickoff: Path) -> bool:
    command = _capture_command(profile, session_id)
    needle = "".join(kickoff.name.split())
    deadline = time.monotonic() + CONFIRM_SECONDS
    while (remaining := deadline - time.monotonic()) > 0:
        shown = run(command, timeout=math.ceil(remaining))
        if shown.returncode:
            return False
        if needle in "".join(shown.stdout.split()):
            return True
        time.sleep(1)
    return False


def launch(target: Target, text: str, ctx: Ctx) -> bool:
    ctx.landed = None
    kickoff = ctx.state_dir / f"{target.kickoff}.md"
    try:
        kickoff.parent.mkdir(parents=True, exist_ok=True)
        kickoff.write_text(text)
    except OSError as error:
        raise Failed(f"cannot write {kickoff}: {error}") from error
    prompt = target.prompt.format(kickoff=kickoff)
    ctx.created += 1
    ctx.opened[target.profile] = target.title
    added = run(
        [
            "aoe",
            "add",
            str(target.path),
            "-p",
            target.profile,
            "--tool",
            "claude",
            "--title",
            target.title,
            "--trust-hooks",
            "--launch",
            "--prompt",
            prompt,
        ],
        timeout=SLOW_SECONDS,
    )
    if added.returncode:
        raise Failed(f"launch failed: {reason(added)}")
    try:
        here = _here(target.profile, target.path)
    except Failed:
        return False
    created_id = _titled(here, target.title)
    ctx.landed = created_id
    return created_id is not None and _kickoff_landed(target.profile, created_id, kickoff)


def deliver(target: Target, text: str, ctx: Ctx, session: str | None) -> bool:
    if session is None:
        return launch(target, text, ctx)
    sent = run(["aoe", "send", "-p", target.profile, session, "--", text])
    if sent.returncode:
        raise Failed(f"send failed: {reason(sent)}")
    return True
