import os
from datetime import datetime
from typing import Any
from urllib.parse import quote

from pr_sweep.config import Config, Repo
from pr_sweep.errors import Failed
from pr_sweep.models import Note, OpenPr, Pr, Review, Thread
from pr_sweep.proc import run
from pr_sweep.providers import (
    SHAPE_ERRORS,
    collect,
    is_bot,
    moment,
    one_line,
    parse_json,
    reason,
    stale_skip,
    thread_of,
    typed,
    unexpected,
)

LIST_LIMIT = 100
DISCUSSION_PAGES = 10
GLAB_TOKEN_VARS = ("GITLAB_TOKEN", "GITLAB_ACCESS_TOKEN", "OAUTH_TOKEN")
ROLLUPS = {"success": "SUCCESS", "skipped": "SUCCESS", "failed": "FAILURE", "canceled": "ERROR"}
CONFLICT_STATES = ("conflict", "broken_status")
UNKNOWN_STATES = ("checking", "unchecked", "preparing", "approvals_syncing")
GATED_STATES = (
    "mergeable",
    "not_approved",
    "discussions_not_resolved",
    "ci_must_pass",
    "ci_still_running",
    "requested_changes",
)


def url_prefix(repo: Repo) -> str:
    return f"https://{repo.gitlab_host}/{repo.name}/-/merge_requests/"


def glab_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in GLAB_TOKEN_VARS}


def glab_json(repo: Repo, endpoint: str) -> Any:
    result = run(["glab", "api", "--hostname", repo.gitlab_host, endpoint], env=glab_env())
    if result.returncode:
        raise Failed(reason(result))
    return parse_json(result.stdout)


def glab_user(repo: Repo) -> str:
    try:
        user = typed(glab_json(repo, "user"), str, "username")
    except Failed as error:
        raise Failed(f"no glab user for {repo.gitlab_host}: {error}") from None
    except SHAPE_ERRORS as error:
        raise Failed(f"no glab user for {repo.gitlab_host}: {unexpected(error)}") from None
    if not user:
        raise Failed(f"no glab user for {repo.gitlab_host}: the username is empty")
    return user


def project_endpoint(repo: Repo, tail: str) -> str:
    return f"projects/{quote(repo.name, safe='')}/{tail}"


def mr_endpoint(repo: Repo, number: int, tail: str = "") -> str:
    return project_endpoint(repo, f"merge_requests/{number}{tail}")


def read_gitlab(repo: Repo, author_filter: str) -> list[Any]:
    listed = glab_json(
        repo, project_endpoint(repo, f"merge_requests?state=opened&{author_filter}&per_page={LIST_LIMIT}")
    )
    if type(listed) is not list:
        raise Failed("the answer is not a list of MRs")
    if len(listed) >= LIST_LIMIT:
        raise Failed(f"{LIST_LIMIT} or more open MRs")
    prefix = url_prefix(repo)
    for node in listed:
        url = mr_url(node)
        if url is not None and not url.startswith(prefix):
            raise Failed(f"web_url {url} does not match {prefix}")
    return listed


def mr_url(node: Any) -> str | None:
    return node["web_url"] if isinstance(node, dict) and isinstance(node.get("web_url"), str) else None


def source_of(node: Any) -> int | None:
    return None if node["source_project_id"] is None else typed(node, int, "source_project_id")


def head_repo_of(repo: Repo, node: Any) -> str | None:
    source, target = source_of(node), typed(node, int, "target_project_id")
    if source is None:
        return ""
    if source == target:
        return None
    return typed(glab_json(repo, f"projects/{source}"), str, "path_with_namespace")


def open_notes(discussion: Any) -> list[Any] | None:
    notes = [note for note in typed(discussion, list, "notes") if not typed(note, bool, "system")]
    unresolved = [typed(note, bool, "resolvable") and not typed(note, bool, "resolved") for note in notes]
    return notes if any(unresolved) else None


def read_discussions(repo: Repo, number: int) -> list[Any]:
    discussions: list[Any] = []
    for page in range(1, DISCUSSION_PAGES + 1):
        batch = glab_json(repo, mr_endpoint(repo, number, f"/discussions?per_page={LIST_LIMIT}&page={page}"))
        if type(batch) is not list:
            raise Failed("the answer is not a list of discussions")
        discussions += batch
        if len(batch) < LIST_LIMIT:
            return discussions
    raise Failed(f"more than {LIST_LIMIT * DISCUSSION_PAGES} discussions")


def note_is_bot(note: Any, cfg: Config) -> bool:
    return note["author"].get("bot") is True or is_bot(typed(note, str, "author", "username"), cfg.ignore_logins)


def read_threads(discussions: list[Any], cfg: Config, user: str) -> list[Thread]:
    threads = []
    for discussion in discussions:
        notes = open_notes(discussion)
        if notes is not None:
            authors = [(typed(note, str, "author", "username"), note_is_bot(note, cfg)) for note in notes]
            threads.append(thread_of(typed(discussion, str, "id"), authors, user))
    return threads


def read_notes(discussions: list[Any], cfg: Config, user: str) -> list[Note]:
    found = []
    for discussion in discussions:
        if discussion.get("individual_note") is not True:
            continue
        for note in typed(discussion, list, "notes"):
            login = typed(note, str, "author", "username")
            if typed(note, bool, "system") or login.lower() == user.lower():
                continue
            found.append(
                Note(
                    str(typed(note, int, "id")),
                    "comment",
                    login,
                    "",
                    typed(note, str, "body"),
                    moment(note, "created_at"),
                    not note_is_bot(note, cfg),
                )
            )
    return found


def read_rollup(repo: Repo, single: Any, sha: str, number: int) -> str | None:
    pipeline = single["head_pipeline"]
    if pipeline is None:
        return None
    pipeline_sha = typed(pipeline, str, "sha")
    if pipeline_sha != sha:
        # A merged-results or merge-train pipeline runs on a merge commit whose parent is the MR head
        if typed(pipeline, str, "ref") not in (f"refs/merge-requests/{number}/{kind}" for kind in ("merge", "train")):
            return None
        commit = glab_json(repo, project_endpoint(repo, f"repository/commits/{pipeline_sha}"))
        if sha not in typed(commit, list, "parent_ids"):
            return None
    return ROLLUPS.get(typed(pipeline, str, "status"), "PENDING")


def read_mergeable(single: Any, status: str) -> str:
    if single.get("has_conflicts") is True or status in CONFLICT_STATES:
        return "CONFLICTING"
    if status in UNKNOWN_STATES:
        return "UNKNOWN"
    return "MERGEABLE" if status in GATED_STATES else status.upper()


def read_decision(approvals: Any, status: str) -> str | None:
    approved, approved_by = typed(approvals, bool, "approved"), typed(approvals, list, "approved_by")
    if status == "requested_changes":
        return "CHANGES_REQUESTED"
    # With no approval rule GitLab answers approved true and an empty approved_by
    return "APPROVED" if approved and approved_by else None


def read_gitlab_pr(repo: Repo, cfg: Config, user: str, node: Any) -> Pr | None:
    url, number = typed(node, str, "web_url"), typed(node, int, "iid")
    sha, branch, title = typed(node, str, "sha"), typed(node, str, "source_branch"), typed(node, str, "title")
    if typed(node, bool, "draft"):
        return None
    head_repo = head_repo_of(repo, node)
    single = glab_json(repo, mr_endpoint(repo, number))
    status = typed(single, str, "detailed_merge_status")
    discussions = read_discussions(repo, number)
    threads, notes = read_threads(discussions, cfg, user), read_notes(discussions, cfg, user)
    decision = read_decision(glab_json(repo, mr_endpoint(repo, number, "/approvals")), status)
    commit = glab_json(repo, project_endpoint(repo, f"repository/commits/{sha}"))
    return Pr(
        url,
        number,
        decision,
        sha,
        branch,
        moment(commit, "committed_date"),
        threads,
        notes,
        read_rollup(repo, single, sha, number),
        title,
        read_mergeable(single, status),
        head_repo=head_repo,
    )


def read_open(repo: Repo, node: Any) -> OpenPr:
    return OpenPr(
        typed(node, str, "web_url"),
        one_line(typed(node, str, "title")),
        repo.name,
        typed(node, bool, "draft"),
    )


def list_open(repo: Repo, user: str) -> tuple[list[OpenPr], list[str]]:
    listed = read_gitlab(repo, f"author_username={quote(user, safe='')}")
    found, failures, _ = collect(listed, mr_url, lambda node, _: read_open(repo, node))
    return found, failures


def list_mine(repo: Repo, cfg: Config, user: str) -> tuple[list[Pr], list[str], list[str]]:
    listed = read_gitlab(repo, f"author_username={quote(user, safe='')}")
    return collect(listed, mr_url, lambda node, _: read_gitlab_pr(repo, cfg, user, node))


def approved_by_me(repo: Repo, user: str, number: int) -> bool:
    approvals = glab_json(repo, mr_endpoint(repo, number, "/approvals"))
    approvers = [typed(entry, str, "user", "username").lower() for entry in typed(approvals, list, "approved_by")]
    return user.lower() in approvers


def waits_on_author(repo: Repo, user: str, number: int) -> bool:
    for discussion in read_discussions(repo, number):
        notes = open_notes(discussion)
        if notes:
            first, last = (typed(note, str, "author", "username").lower() for note in (notes[0], notes[-1]))
            if first == last == user.lower():
                return True
    return False


def commit_date(repo: Repo, sha: str) -> datetime:
    return moment(glab_json(repo, project_endpoint(repo, f"repository/commits/{sha}")), "committed_date")


def read_gitlab_review(repo: Repo, cfg: Config, user: str, node: Any, cutoff: datetime | None = None) -> Review:
    url, number = typed(node, str, "web_url"), typed(node, int, "iid")
    sha, draft = typed(node, str, "sha"), typed(node, bool, "draft")
    forked = source_of(node) != typed(node, int, "target_project_id")
    if draft:
        why = "draft"
    elif note_is_bot(node, cfg):
        why = "bot"
    elif forked:
        why = "fork with no remote"
    elif stale := stale_skip(cfg, cutoff, lambda: commit_date(repo, sha)):
        why = stale
    elif approved_by_me(repo, user, number):
        why = "approved by me"
    elif waits_on_author(repo, user, number):
        return Review(url, sha, "waiting on the author", held=True)
    else:
        why = None
    return Review(url, sha, why)


def list_others(repo: Repo, cfg: Config, user: str, cutoff: datetime | None = None) -> tuple[list[Review], list[str]]:
    listed = read_gitlab(repo, f"not[author_username]={quote(user, safe='')}")
    reviews, failures, _ = collect(listed, mr_url, lambda node, _: read_gitlab_review(repo, cfg, user, node, cutoff))
    return reviews, failures
