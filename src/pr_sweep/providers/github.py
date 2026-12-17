import os
from datetime import datetime
from typing import Any

from pr_sweep.config import Config, Repo
from pr_sweep.errors import Failed
from pr_sweep.models import Note, Pr, Review
from pr_sweep.proc import run
from pr_sweep.providers import SHAPE_ERRORS, collect, is_bot, one_line, parse_json, reason, typed, unexpected

SEARCH_QUERY = """
query($q: String!) {
  search(query: $q, type: ISSUE, first: 100) {
    pageInfo { hasNextPage }
    nodes {
      ... on PullRequest {
        url number title mergeable isDraft reviewDecision headRefOid headRefName
        isCrossRepository headRepository { nameWithOwner }
        commits(last: 1) { nodes { commit { committedDate statusCheckRollup { state } } } }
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

REVIEW_QUERY = """
query($q: String!) {
  search(query: $q, type: ISSUE, first: 100) {
    pageInfo { hasNextPage }
    nodes {
      ... on PullRequest {
        url isDraft headRefOid
        author { login __typename }
        reviewThreads(first: 100) {
          pageInfo { hasNextPage }
          nodes {
            isResolved
            first: comments(first: 1) { nodes { author { login } } }
            last: comments(last: 1) { nodes { author { login } } }
          }
        }
        reviews(last: 100) { pageInfo { hasPreviousPage } nodes { author { login __typename } state commit { oid } } }
      }
    }
  }
}
"""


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


def moment(node: Any, key: str) -> datetime:
    value = datetime.fromisoformat(typed(node, str, key))
    if value.tzinfo is None:
        raise Failed(f"{key} has no timezone")
    return value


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


def read_pr(node: Any) -> Pr:
    threads = node["reviewThreads"]
    if typed(threads, bool, "pageInfo", "hasNextPage"):
        raise Failed("more than 100 review threads")
    commit = node["commits"]["nodes"][0]["commit"]
    rollup = commit["statusCheckRollup"]
    decision = node["reviewDecision"]
    if decision is not None:
        typed(node, str, "reviewDecision")
    cross = typed(node, bool, "isCrossRepository")
    return Pr(
        typed(node, str, "url"),
        typed(node, int, "number"),
        decision,
        typed(node, str, "headRefOid"),
        typed(node, str, "headRefName"),
        moment(commit, "committedDate"),
        [typed(item, str, "id") for item in threads["nodes"] if not typed(item, bool, "isResolved")],
        notes_of(node, "comment") + notes_of(node, "review"),
        None if rollup is None else typed(rollup, str, "state"),
        typed(node, str, "title"),
        typed(node, str, "mergeable"),
        head_repo=head_repo_of(node) if cross else None,
    )


def github_url(node: Any) -> str | None:
    return node["url"] if isinstance(node, dict) and isinstance(node.get("url"), str) else None


def search_nodes(repo: Repo, cfg: Config, query: str, qualifier: str, token: str) -> list[Any]:
    search = f"repo:{repo.name} is:pr is:open {qualifier}{repo.gh_account}"
    result = run(
        [cfg.gh_path, "api", "graphql", "-f", f"query={query}", "-f", f"q={search}"],
        env=gh_env(token),
    )
    if result.returncode:
        raise Failed(reason(result))
    answer = parse_json(result.stdout)
    try:
        if answer.get("errors"):
            raise Failed(one_line(str(answer["errors"])))
        found = answer["data"]["search"]
        if typed(found, bool, "pageInfo", "hasNextPage"):
            raise Failed("more than 100 open PRs")
        return typed(found, list, "nodes")
    except SHAPE_ERRORS as error:
        raise Failed(unexpected(error)) from None


def list_mine(repo: Repo, cfg: Config, token: str) -> tuple[list[Pr], list[str], list[str]]:
    nodes = search_nodes(repo, cfg, SEARCH_QUERY, "author:", token)
    return collect(nodes, github_url, lambda node, _: None if typed(node, bool, "isDraft") else read_pr(node))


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


def waiting_on_author(votes: list[tuple[str, str, str | None]], account: str, sha: str) -> bool:
    latest = {}
    for login, state, oid in votes:
        if login.lower() != account.lower() and state != "COMMENTED":
            latest[login] = (state, oid)
    return any(state == "CHANGES_REQUESTED" and oid == sha for state, oid in latest.values())


def reviewed_on_head(votes: list[tuple[str, str, str | None]], account: str, sha: str) -> bool:
    mine = [oid for login, _, oid in votes if login.lower() == account.lower()]
    return bool(mine) and mine[-1] == sha


def commenter(thread: Any, key: str) -> str | None:
    nodes = typed(thread[key], list, "nodes")
    author = nodes[0]["author"] if nodes else None
    return None if author is None else typed(author, str, "login").lower()


def held_by_me(node: Any, account: str) -> bool:
    threads = node["reviewThreads"]
    if typed(threads, bool, "pageInfo", "hasNextPage"):
        return False
    mine = account.lower()
    waiting = [
        not typed(thread, bool, "isResolved")
        and commenter(thread, "first") == mine
        and commenter(thread, "last") == mine
        for thread in typed(threads, list, "nodes")
    ]
    return any(waiting)


def review_skip(
    account: str,
    ignored: str | None,
    votes: list[tuple[str, str, str | None]],
    sha: str,
    held: bool,  # noqa: FBT001
) -> str | None:
    if ignored:
        return ignored
    if any(login.lower() == account.lower() and state in ("APPROVED", "DISMISSED") for login, state, _ in votes):
        return "approved by me"
    if waiting_on_author(votes, account, sha):
        return "waiting on the author"
    if held:
        return "waiting on the author"
    if reviewed_on_head(votes, account, sha):
        return "reviewed by me on this head"
    return None


def read_review(repo: Repo, cfg: Config, node: Any) -> Review:
    draft, url, sha = typed(node, bool, "isDraft"), typed(node, str, "url"), typed(node, str, "headRefOid")
    author = node["author"]
    login, typename = (
        ("ghost", "User")
        if author is None
        else (
            typed(author, str, "login"),
            typed(author, str, "__typename"),
        )
    )
    votes = review_votes(node)
    held = held_by_me(node, repo.gh_account) and not waiting_on_author(votes, repo.gh_account, sha)
    bot = typename == "Bot" or is_bot(login, cfg.ignore_logins)
    skip = review_skip(repo.gh_account, "draft" if draft else "bot" if bot else None, votes, sha, held)
    return Review(url, sha, skip, held=held and skip == "waiting on the author")


def list_others(repo: Repo, cfg: Config, token: str) -> tuple[list[Review], list[str]]:
    nodes = search_nodes(repo, cfg, REVIEW_QUERY, "-author:", token)
    reviews, failures, _ = collect(nodes, github_url, lambda node, _: read_review(repo, cfg, node))
    return reviews, failures
