import os
from datetime import datetime
from typing import Any, NamedTuple

from pr_sweep.config import Config, Repo
from pr_sweep.errors import Failed
from pr_sweep.models import Note, OpenPr, Pr, Review, Thread, Waiting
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

SEARCH_QUERY = """
query($q: String!) {
  search(query: $q, type: ISSUE, first: 100) {
    pageInfo { hasNextPage }
    nodes {
      ... on PullRequest {
        url number title mergeable isDraft reviewDecision headRefOid headRefName
        isCrossRepository headRepository { nameWithOwner }
        commits(last: 1) { nodes { commit { id committedDate statusCheckRollup { state } } } }
        reviewThreads(first: 100) { pageInfo { hasNextPage } nodes { id isResolved } }
        comments(last: 100) { pageInfo { hasPreviousPage } nodes { id author { login __typename } body createdAt } }
        reviews(last: 100) {
          pageInfo { hasPreviousPage }
          nodes { id author { login __typename } state body createdAt }
        }
      }
    }
  }
}
"""

OPEN_QUERY = """
query($q: String!) {
  search(query: $q, type: ISSUE, first: 100) {
    pageInfo { hasNextPage }
    nodes { ... on PullRequest { url title isDraft repository { nameWithOwner } } }
  }
}
"""

CHECKS_QUERY = """
query($id: ID!) {
  node(id: $id) {
    ... on Commit {
      statusCheckRollup {
        contexts(first: 100) {
          pageInfo { hasNextPage }
          nodes {
            __typename
            ... on CheckRun {
              name status conclusion startedAt completedAt
              checkSuite { status workflowRun { databaseId event workflow { databaseId } } }
            }
            ... on StatusContext { context state }
          }
        }
      }
    }
  }
}
"""

THREAD_QUERY = """
query($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on PullRequestReviewThread {
      id
      comments(first: 100) { pageInfo { hasNextPage } nodes { author { login __typename } } }
    }
  }
}
"""

REVIEW_REQUESTS = "reviewRequests(first: 100) { nodes { requestedReviewer { __typename ... on User { login } } } }"

REVIEW_QUERY = (
    """
query($q: String!) {
  search(query: $q, type: ISSUE, first: 100) {
    pageInfo { hasNextPage }
    nodes {
      ... on PullRequest {
        id url isDraft headRefOid
        author { login __typename }
        commits(last: 1) { nodes { commit { committedDate } } }
        reviews(last: 100) { pageInfo { hasPreviousPage } nodes { author { login __typename } state commit { oid } } }
        """
    + REVIEW_REQUESTS
    + """
      }
    }
  }
}
"""
)

WAITING_QUERY = (
    """
query($q: String!) {
  search(query: $q, type: ISSUE, first: 100) {
    pageInfo { hasNextPage }
    nodes {
      ... on PullRequest {
        url title isDraft reviewDecision headRefOid
        author { login __typename }
        commits(last: 1) { nodes { commit { committedDate } } }
        comments(last: 100) { nodes { author { login __typename } createdAt } }
        reviews(last: 100) { pageInfo { hasPreviousPage } nodes { author { login __typename } state commit { oid } } }
        """
    + REVIEW_REQUESTS
    + """
      }
    }
  }
}
"""
)

REVIEW_THREADS_QUERY = """
query($id: ID!) {
  node(id: $id) {
    ... on PullRequest {
      reviewThreads(first: 100) {
        pageInfo { hasNextPage }
        nodes {
          isResolved
          first: comments(first: 1) { nodes { author { login } } }
          last: comments(last: 1) { nodes { author { login } } }
        }
      }
    }
  }
}
"""

CHECK_ROLLUPS = {
    "SUCCESS": "SUCCESS",
    "NEUTRAL": "SUCCESS",
    "SKIPPED": "SUCCESS",
    "FAILURE": "FAILURE",
    "ERROR": "FAILURE",
    "CANCELLED": "FAILURE",
    "TIMED_OUT": "FAILURE",
    "ACTION_REQUIRED": "FAILURE",
    "STARTUP_FAILURE": "FAILURE",
}


def gh_env(token: str | None = None) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in ("GH_TOKEN", "GITHUB_TOKEN")}
    if token:
        env["GH_TOKEN"] = token
    return env


def gh_token(repo: Repo, cfg: Config) -> str:
    result = run([cfg.gh_path, "auth", "token", "-u", repo.gh_account], env=gh_env())
    token = result.stdout.strip()
    if result.returncode or not token:
        raise Failed(f"no gh token for {repo.gh_account}: {reason(result)}")
    return token


def note_of(item: Any, kind: str) -> Note:
    author = item["author"]
    login, person = (
        ("ghost", True)
        if author is None
        else (
            typed(author, str, "login"),
            typed(author, str, "__typename") == "User",
        )
    )
    return Note(
        typed(item, str, "id"),
        kind,
        login,
        item.get("state", ""),
        typed(item, str, "body"),
        moment(item, "createdAt"),
        person,
    )


def notes_of(node: Any, kind: str) -> list[Note]:
    connection = node[kind + "s"]
    if typed(connection, bool, "pageInfo", "hasPreviousPage"):
        raise Failed(f"more than 100 {kind}s")
    return [note_of(item, kind) for item in connection["nodes"]]


def head_repo_of(node: Any) -> str:
    head = node.get("headRepository")
    name = head.get("nameWithOwner") if isinstance(head, dict) else None
    return name if isinstance(name, str) else ""


def thread_authors(node: Any, cfg: Config) -> list[tuple[str, bool]]:
    comments = node["comments"]
    if typed(comments, bool, "pageInfo", "hasNextPage"):
        raise Failed("more than 100 comments in a review thread")
    authors = []
    for item in comments["nodes"]:
        author = item["author"]
        if author is None:
            authors.append(("ghost", False))
        else:
            login = typed(author, str, "login")
            authors.append((login, typed(author, str, "__typename") == "Bot" or is_bot(login, cfg.ignore_logins)))
    return authors


def read_threads(ids: list[str], cfg: Config, token: str, account: str) -> list[Thread]:
    if not ids:
        return []
    found = typed(graphql(cfg, token, THREAD_QUERY, ids=ids), list, "nodes")
    return [
        thread_of(thread_id, thread_authors(node, cfg), account) for thread_id, node in zip(ids, found, strict=True)
    ]


class WorkflowRun(NamedTuple):
    workflow: tuple[int, str]
    id: int
    finished: bool


class Check(NamedTuple):
    name: str
    outcome: str
    started: datetime | None
    ended: datetime | None
    run: WorkflowRun | None


def workflow_run_of(suite: Any) -> WorkflowRun | None:
    finished = typed(suite, str, "status") == "COMPLETED"
    found = suite["workflowRun"]
    if found is None:
        return None
    workflow = (typed(found, int, "workflow", "databaseId"), typed(found, str, "event"))
    return WorkflowRun(workflow, typed(found, int, "databaseId"), finished)


def check_of(node: Any) -> Check:
    if typed(node, str, "__typename") != "CheckRun":
        return Check(typed(node, str, "context"), typed(node, str, "state"), None, None, None)
    completed = typed(node, str, "status") == "COMPLETED"
    name = typed(node, str, "name")
    outcome = typed(node, str, "conclusion") if completed else "PENDING"
    started = None if node["startedAt"] is None else moment(node, "startedAt")
    ended = None if node["completedAt"] is None else moment(node, "completedAt")
    if outcome == "SKIPPED":
        started = ended or started
    return Check(name, outcome, started, ended, workflow_run_of(node["checkSuite"]))


def started_since(check: Check, when: datetime | None) -> bool:
    return check.started is not None and when is not None and check.started >= when


def replaces(other: Check, check: Check) -> bool:
    if other.outcome == "SKIPPED":
        return check.outcome == "CANCELLED" and started_since(other, check.ended)
    if check.started is None or other.started is None or other.outcome in ("CANCELLED", "STALE"):
        return False
    return other.started > check.started


def replaced_by(check: Check, checks: list[Check]) -> list[WorkflowRun]:
    if check.run is None:
        return []
    peers = [(other, other.run) for other in checks if other.run and other.run.workflow == check.run.workflow]
    namesakes = [(other, run) for other, run in peers if other.name == check.name]
    again = [run for other, run in namesakes if run.id != check.run.id and replaces(other, check)]
    if again or check.outcome != "CANCELLED":
        return again
    listed = {run.id for _, run in namesakes}
    return [
        run
        for other, run in peers
        if run.id > check.run.id and run.id not in listed and started_since(other, check.ended)
    ]


def rolled_up(check: Check) -> str:
    return CHECK_ROLLUPS.get(check.outcome, "PENDING")


def counts_as(check: Check, checks: list[Check]) -> str | None:
    state = rolled_up(check)
    if state != "FAILURE":
        return state
    runs = replaced_by(check, checks)
    if not runs:
        return state
    return None if all(run.finished for run in runs) else "PENDING"


def rollup_of_checks(commit_id: str, state: str, cfg: Config, token: str) -> str | None:
    contexts = graphql(cfg, token, CHECKS_QUERY, id=commit_id)["node"]["statusCheckRollup"]["contexts"]
    if typed(contexts, bool, "pageInfo", "hasNextPage"):
        return state
    checks = [check_of(node) for node in typed(contexts, list, "nodes")]
    counted = [None if is_bot(check.name, cfg.ignore_checks) else counts_as(check, checks) for check in checks]
    if counted == [rolled_up(check) for check in checks]:
        return state
    kept = set(counted) - {None}
    if not kept:
        return None
    return "FAILURE" if "FAILURE" in kept else "PENDING" if "PENDING" in kept else "SUCCESS"


def read_pr(node: Any, cfg: Config, token: str, account: str) -> Pr:
    threads = node["reviewThreads"]
    if typed(threads, bool, "pageInfo", "hasNextPage"):
        raise Failed("more than 100 review threads")
    commit = node["commits"]["nodes"][0]["commit"]
    rollup = commit["statusCheckRollup"]
    state = None if rollup is None else typed(rollup, str, "state")
    if state not in (None, "SUCCESS"):
        state = rollup_of_checks(typed(commit, str, "id"), state, cfg, token)
    decision = node["reviewDecision"]
    if decision is not None:
        typed(node, str, "reviewDecision")
    cross = typed(node, bool, "isCrossRepository")
    unresolved = [typed(item, str, "id") for item in threads["nodes"] if not typed(item, bool, "isResolved")]
    return Pr(
        typed(node, str, "url"),
        typed(node, int, "number"),
        decision,
        typed(node, str, "headRefOid"),
        typed(node, str, "headRefName"),
        moment(commit, "committedDate"),
        read_threads(unresolved, cfg, token, account),
        notes_of(node, "comment") + notes_of(node, "review"),
        state,
        typed(node, str, "title"),
        typed(node, str, "mergeable"),
        head_repo=head_repo_of(node) if cross else None,
    )


def github_url(node: Any) -> str | None:
    return node["url"] if isinstance(node, dict) and isinstance(node.get("url"), str) else None


def graphql(cfg: Config, token: str, query: str, **variables: str | list[str]) -> Any:
    fields = []
    for name, value in variables.items():
        for item in value if isinstance(value, list) else [value]:
            fields += ["-f", f"{name}{'[]' if isinstance(value, list) else ''}={item}"]
    result = run([cfg.gh_path, "api", "graphql", "-f", f"query={query}", *fields], env=gh_env(token))
    if result.returncode:
        raise Failed(reason(result))
    answer = parse_json(result.stdout)
    try:
        if answer.get("errors"):
            raise Failed(one_line(str(answer["errors"])))
        return answer["data"]
    except SHAPE_ERRORS as error:
        raise Failed(unexpected(error)) from None


def read_search(cfg: Config, token: str, query: str, search: str) -> list[Any]:
    data = graphql(cfg, token, query, q=search)
    try:
        found = data["search"]
        if typed(found, bool, "pageInfo", "hasNextPage"):
            raise Failed("more than 100 open PRs")
        return typed(found, list, "nodes")
    except SHAPE_ERRORS as error:
        raise Failed(unexpected(error)) from None


def search_nodes(repo: Repo, cfg: Config, query: str, qualifier: str, token: str) -> list[Any]:
    return read_search(cfg, token, query, f"repo:{repo.name} is:pr is:open {qualifier}{repo.gh_account}")


def read_open(node: Any) -> OpenPr:
    return OpenPr(
        typed(node, str, "url"),
        one_line(typed(node, str, "title")),
        typed(node, str, "repository", "nameWithOwner"),
        typed(node, bool, "isDraft"),
    )


def list_open(account: str, cfg: Config, token: str) -> tuple[list[OpenPr], list[str]]:
    nodes = read_search(cfg, token, OPEN_QUERY, f"is:pr is:open author:{account}")
    found, failures, _ = collect(nodes, github_url, lambda node, _: read_open(node))
    return found, failures


def list_mine(repo: Repo, cfg: Config, token: str) -> tuple[list[Pr], list[str], list[str]]:
    nodes = search_nodes(repo, cfg, SEARCH_QUERY, "author:", token)
    return collect(
        nodes,
        github_url,
        lambda node, _: None if typed(node, bool, "isDraft") else read_pr(node, cfg, token, repo.gh_account),
    )


def review_votes(node: Any) -> list[tuple[str, str, str | None]]:
    connection = node["reviews"]
    if typed(connection, bool, "pageInfo", "hasPreviousPage"):
        raise Failed("more than 100 reviews")
    votes = []
    for item in connection["nodes"]:
        author, commit = item["author"], item["commit"]
        votes.append(
            (
                "ghost" if author is None else typed(author, str, "login"),
                typed(item, str, "state"),
                None if commit is None else typed(commit, str, "oid"),
            )
        )
    return votes


def latest_of_others(votes: list[tuple[str, str, str | None]], account: str) -> list[tuple[str, str | None]]:
    latest = {}
    for login, state, oid in votes:
        if login.lower() != account.lower() and state != "COMMENTED":
            latest[login] = (state, oid)
    return list(latest.values())


def waiting_on_author(votes: list[tuple[str, str, str | None]], account: str, sha: str) -> bool:
    return any(state == "CHANGES_REQUESTED" and oid == sha for state, oid in latest_of_others(votes, account))


def reviewed_on_head(votes: list[tuple[str, str, str | None]], account: str, sha: str) -> bool:
    mine = [oid for login, _, oid in votes if login.lower() == account.lower()]
    return bool(mine) and mine[-1] == sha


def commenter(thread: Any, key: str) -> str | None:
    nodes = typed(thread[key], list, "nodes")
    author = nodes[0]["author"] if nodes else None
    return None if author is None else typed(author, str, "login").lower()


def review_threads(cfg: Config, token: str, pr_id: str) -> Any:
    return graphql(cfg, token, REVIEW_THREADS_QUERY, id=pr_id)["node"]["reviewThreads"]


def held_by_me(threads: Any, account: str) -> bool:
    if typed(threads, bool, "pageInfo", "hasNextPage"):
        return False
    mine = account.lower()
    read = [
        (typed(thread, bool, "isResolved"), commenter(thread, "first"), commenter(thread, "last"))
        for thread in typed(threads, list, "nodes")
    ]
    return any(not resolved and first == last == mine for resolved, first, last in read)


def vote_skip(account: str, votes: list[tuple[str, str, str | None]], sha: str) -> str | None:
    if any(login.lower() == account.lower() and state in ("APPROVED", "DISMISSED") for login, state, _ in votes):
        return "approved by me"
    if waiting_on_author(votes, account, sha):
        return "waiting on the author"
    if reviewed_on_head(votes, account, sha):
        return "reviewed by me on this head"
    return None


def commit_date(node: Any) -> datetime:
    return moment(node["commits"]["nodes"][0]["commit"], "committedDate")


def author_of(node: Any) -> tuple[str, str]:
    author = node["author"]
    if author is None:
        return "ghost", "User"
    return typed(author, str, "login"), typed(author, str, "__typename")


def asks_for(node: Any, account: str) -> bool:
    requested = [item["requestedReviewer"] for item in typed(node, list, "reviewRequests", "nodes")]
    users = [
        typed(who, str, "login").lower()
        for who in requested
        if who is not None and typed(who, str, "__typename") == "User"
    ]
    return account.lower() in users


def read_review(repo: Repo, cfg: Config, token: str, node: Any, cutoff: datetime | None = None) -> Review | None:
    draft, url, sha = typed(node, bool, "isDraft"), typed(node, str, "url"), typed(node, str, "headRefOid")
    login, typename = author_of(node)
    bot = typename == "Bot" or is_bot(login, cfg.ignore_logins)
    if repo.review_requested:
        if not (draft or bot) and asks_for(node, repo.gh_account):
            return Review(url, sha, None)
        if not repo.review:
            return None
    votes = review_votes(node)
    skip: str | None
    if draft:
        skip = "draft"
    elif bot:
        skip = "bot"
    else:
        skip = stale_skip(cfg, cutoff, lambda: commit_date(node)) or vote_skip(repo.gh_account, votes, sha)
    if skip in (None, "reviewed by me on this head") and held_by_me(
        review_threads(cfg, token, typed(node, str, "id")), repo.gh_account
    ):
        return Review(url, sha, "waiting on the author", held=True)
    return Review(url, sha, skip)


def list_others(repo: Repo, cfg: Config, token: str, cutoff: datetime | None = None) -> tuple[list[Review], list[str]]:
    qualifier = "user-review-requested:" if repo.review_requested and not repo.review else "-author:"
    nodes = search_nodes(repo, cfg, REVIEW_QUERY, qualifier, token)
    reviews, failures, _ = collect(nodes, github_url, lambda node, _: read_review(repo, cfg, token, node, cutoff))
    return reviews, failures


def read_waiting(repo: Repo, cfg: Config, node: Any, cutoff: datetime) -> Waiting | None:
    url, title, sha = typed(node, str, "url"), typed(node, str, "title"), typed(node, str, "headRefOid")
    login, typename = author_of(node)
    committed = commit_date(node)
    draft = typed(node, bool, "isDraft")
    decision = None if node["reviewDecision"] is None else typed(node, str, "reviewDecision")
    if draft or typename == "Bot" or is_bot(login, cfg.ignore_logins):
        return None
    account = repo.gh_account
    if asks_for(node, account):
        return Waiting(url, title, login, committed, asked=True)
    if decision == "APPROVED" or committed < cutoff:
        return None
    votes = review_votes(node)
    submitted = [vote for vote in votes if vote[1] not in ("PENDING", "DISMISSED")]
    bots = {
        login
        for login, typename in map(author_of, node["reviews"]["nodes"])
        if typename == "Bot" or is_bot(login, cfg.ignore_logins)
    }
    others = latest_of_others([vote for vote in votes if vote[1] != "PENDING" and vote[0] not in bots], account)
    if decision is None and any(state == "APPROVED" for state, _ in others):
        return None
    commented = any(
        author_of(item)[0].lower() == account.lower() and moment(item, "createdAt") > committed
        for item in typed(node, list, "comments", "nodes")
    )
    if commented or waiting_on_author(votes, account, sha) or reviewed_on_head(submitted, account, sha):
        return None
    return Waiting(url, title, login, committed)


def list_waiting(repo: Repo, cfg: Config, token: str, cutoff: datetime) -> tuple[list[Waiting], list[str]]:
    nodes = search_nodes(repo, cfg, WAITING_QUERY, "-author:", token)
    waiting, failures, _ = collect(nodes, github_url, lambda node, _: read_waiting(repo, cfg, node, cutoff))
    return waiting, failures
