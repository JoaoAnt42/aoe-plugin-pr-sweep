import json
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pr_sweep.config import Repo, parse_remote
from pr_sweep.errors import Failed, NoRemote
from pr_sweep.models import Pr
from pr_sweep.proc import run

CONFIRM_SECONDS = 70


@dataclass(kw_only=True)
class Ctx:
    dry_run: bool
    launch_cap: int
    created: int = 0
    state_dir: Path
    lines: list[str] = field(default_factory=list)


def _reason(result: subprocess.CompletedProcess[str]) -> str:
    return " ".join((result.stderr or result.stdout).split()) or f"exit {result.returncode}"


def _live_sessions(profile: str) -> list[dict[str, Any]]:
    result = run(["aoe", "list", "--json", "--all", "-p", profile])
    if result.returncode:
        raise Failed(f"aoe list failed: {_reason(result)}")
    try:
        return [item for item in json.loads(result.stdout) if item["state"] == "live" and item["profile"] == profile]
    except (ValueError, LookupError, TypeError):
        raise Failed("aoe list gave an unexpected answer") from None


def _titled(live: list[dict[str, Any]], title: str) -> str | None:
    titled = [item for item in live if item["title"] == title]
    return max(titled, key=lambda item: item["created_at"])["id"] if titled else None


def _is_review_title(title: str) -> bool:
    return title.startswith("review-") or title.split()[:1] == ["review"]


def find_session(profile: str, title: str, path: Path) -> str | None:
    live = _live_sessions(profile)
    titled = _titled(live, title)
    if titled:
        return titled
    return next(
        (item["id"] for item in live if item.get("path") == str(path) and not _is_review_title(item["title"])),
        None,
    )


def _git(repo: Repo, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return run(["git", "-C", str(repo.path), *args], env=env)


def _worktree_for(repo: Repo, pr: Pr) -> Path | None:
    result = _git(repo, "worktree", "list", "--porcelain")
    if result.returncode:
        raise Failed(f"git worktree list failed: {_reason(result)}")
    where = None
    for line in result.stdout.splitlines():
        if line.startswith("worktree "):
            where = line.removeprefix("worktree ")
        elif line == f"branch refs/heads/{pr.branch}" and where:
            return Path(where)
    return None


def _remote_naming(repo: Repo, head_repo: str) -> str:
    result = _git(repo, "remote", "-v")
    if result.returncode:
        raise Failed(f"git remote failed: {_reason(result)}")
    for line in result.stdout.splitlines():
        name, _, rest = line.partition("\t")
        url, _, kind = rest.rpartition(" ")
        parsed = parse_remote(url) if kind == "(fetch)" else None
        if parsed and parsed[1]["host"] == "github" and parsed[0].lower() == head_repo.lower():
            return name
    raise NoRemote(f"no remote of the checkout names {head_repo}")


def _fast_forward(repo: Repo, remote_name: str, branch: str, local: str) -> None:
    remote = _git(repo, "rev-parse", "--verify", f"refs/remotes/{remote_name}/{branch}")
    if remote.returncode:
        raise Failed(f"{remote_name}/{branch} is missing: {_reason(remote)}")
    head = remote.stdout.strip()
    if head == local:
        return
    if _git(repo, "merge-base", "--is-ancestor", local, head).returncode == 0:
        moved = _git(repo, "update-ref", f"refs/heads/{branch}", head, local)
        if moved.returncode:
            raise Failed(f"cannot fast-forward {branch}: {_reason(moved)}")
    elif _git(repo, "merge-base", "--is-ancestor", head, local).returncode:
        raise Failed(f"local {branch} has diverged from {remote_name}/{branch}")


def ensure_worktree(repo: Repo, pr: Pr) -> Path:
    existing = _worktree_for(repo, pr)
    if existing:
        return existing
    if pr.head_repo == "":
        raise Failed("its head repo is gone")
    remote = _remote_naming(repo, pr.head_repo) if pr.head_repo else "origin"
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_SSH_COMMAND": f"{os.environ.get('GIT_SSH_COMMAND', 'ssh')} -o BatchMode=yes",
    }
    fetched = _git(repo, "fetch", remote, pr.branch, env=env)
    if fetched.returncode:
        raise Failed(f"fetch failed: {_reason(fetched)}")
    local = _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{pr.branch}")
    target = f"{repo.path}-worktrees/{pr.branch.replace('/', '-')}"
    start = [target, pr.branch]
    if not local.returncode:
        if pr.head_repo:
            tracked = _git(repo, "config", "--get", f"branch.{pr.branch}.remote")
            if tracked.stdout.strip() != remote:
                raise Failed(f"local {pr.branch} does not track {remote}")
        _fast_forward(repo, remote, pr.branch, local.stdout.strip())
    elif pr.head_repo:
        start = ["-b", pr.branch, target, f"{remote}/{pr.branch}"]
    added = _git(repo, "worktree", "add", *start)
    if added.returncode:
        raise Failed(f"worktree add failed: {_reason(added)}")
    return Path(target)


def _kickoff_landed(profile: str, session_id: str, kickoff: Path) -> bool:
    command = ["aoe", "session", "capture", "-p", profile, session_id, "--strip-ansi", "-n", "200"]
    needle = "".join(kickoff.name.split())
    deadline = time.monotonic() + CONFIRM_SECONDS
    while True:
        shown = run(command)
        if needle in "".join(shown.stdout.split()):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(1)


def deliver(profile: str, title: str, path: Path, text: str, ctx: Ctx) -> bool:
    session_id = find_session(profile, title, path)
    if session_id:
        return run(["aoe", "send", "-p", profile, session_id, text]).returncode == 0
    if ctx.created >= ctx.launch_cap:
        return False
    kickoff = ctx.state_dir / f"{title}.md"
    try:
        kickoff.parent.mkdir(parents=True, exist_ok=True)
        kickoff.write_text(text)
    except OSError as error:
        raise Failed(f"cannot write {kickoff}: {error}") from error
    prompt = f"Read {kickoff} and execute it. Follow its instructions exactly. Start now."
    added = run(
        ["aoe", "add", str(path), "-p", profile, "--tool", "claude", "--title", title,
         "--trust-hooks", "--launch", "--prompt", prompt],
    )
    if added.returncode:
        return False
    ctx.created += 1
    created_id = _titled(_live_sessions(profile), title)
    return created_id is not None and _kickoff_landed(profile, created_id, kickoff)
