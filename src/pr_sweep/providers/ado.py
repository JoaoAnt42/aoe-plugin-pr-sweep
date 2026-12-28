import os
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, unquote

from pr_sweep.config import Config, Repo, short_name
from pr_sweep.errors import Failed
from pr_sweep.models import Item, OpenPr, Pr, Review, Thread, Waiting
from pr_sweep.proc import run
from pr_sweep.providers import (
    collect,
    is_bot,
    moment,
    one_line,
    parse_json,
    reason,
    stale_skip,
    summary,
    thread_of,
    typed,
)

EPOCH = datetime.fromtimestamp(0, UTC)
REVIEW_LIMIT = 100
APPROVING_VOTES = (5, 10)
REJECTING_VOTES = (-5, -10)
MERGE_STATES = {
    "succeeded": "MERGEABLE",
    "conflicts": "CONFLICTING",
    "queued": "UNKNOWN",
    "notSet": "UNKNOWN",
    None: "UNKNOWN",
}


def org_name(repo: Repo) -> str:
    return unquote(repo.org_url.rsplit("/", 1)[1])


def url_prefix(repo: Repo) -> str:
    return f"{repo.org_url}/{quote(repo.project)}/_git/{quote(short_name(repo))}/pullrequest/"


def az_prefix(repo: Repo) -> str:
    if repo.host != "ado":
        return ""
    pairs = (("AZURE_CONFIG_DIR", repo.azure_config_dir), ("AZURE_EXTENSION_DIR", repo.azure_extension_dir))
    return "".join(f"{key}={value} " for key, value in pairs if value)


def az_run(repo: Repo, *args: str) -> Any:
    env = dict(os.environ)
    if repo.azure_config_dir:
        env["AZURE_CONFIG_DIR"] = repo.azure_config_dir
    if repo.azure_extension_dir:
        env["AZURE_EXTENSION_DIR"] = repo.azure_extension_dir
    return run(["az", *args], env=env)


def az_json(repo: Repo, *args: str) -> Any:
    result = az_run(repo, *args, "--organization", repo.org_url, "--output", "json")
    if result.returncode:
        raise Failed(reason(result))
    return parse_json(result.stdout)


def az_user(repo: Repo) -> str:
    result = az_run(repo, "account", "show", "--query", "user.name", "--output", "tsv")
    user = result.stdout.strip()
    if result.returncode or not user:
        raise Failed(f"no az user: {reason(result)}")
    return user


def ado_invoke(repo: Repo, resource: str, key: str) -> Any:
    return az_json(
        repo,
        "devops",
        "invoke",
        "--area",
        "git",
        "--resource",
        resource,
        "--api-version",
        "7.1",
        "--route-parameters",
        f"project={repo.project}",
        f"repositoryId={short_name(repo)}",
        key,
    )


def ado_open_threads(repo: Repo, number: int) -> list[Any]:
    answer = ado_invoke(repo, "pullRequestThreads", f"pullRequestId={number}")
    return [
        thread
        for thread in typed(answer, list, "value")
        if not thread.get("isDeleted") and thread.get("status") in ("active", "pending")
    ]


def is_build_service(repo: Repo, name: str) -> bool:
    return name.lower().endswith(f"build service ({org_name(repo).lower()})")


def ado_threads(repo: Repo, cfg: Config, user: str, number: int) -> tuple[list[Thread], list[Item]]:
    threads, items = [], []
    for thread in ado_open_threads(repo, number):
        thread_id = str(typed(thread, int, "id"))
        comments = typed(thread, list, "comments")
        if not comments or comments[0].get("commentType") == "system":
            threads.append(thread_of(thread_id, [], user))
            continue
        read = []
        for comment in comments:
            author = comment.get("author") or {}
            login, name = author.get("uniqueName") or "", author.get("displayName") or ""
            bot = is_bot(login, cfg.ignore_logins) or is_build_service(repo, name)
            read.append((comment, login or name, name or login, bot))
        found = thread_of(thread_id, [(key, bot) for _, key, _, bot in read], user)
        threads.append(found)
        if not found.blocking:
            _, _, shown, _ = read[0]
            items.append(Item(f"thread:{thread_id}", f"thread by {summary(shown)}"))
            continue
        comment, key, shown = next((comment, key, shown) for comment, key, shown, bot in reversed(read) if not bot)
        if key.lower() != user.lower():
            items.append(
                Item(
                    f"thread:{thread_id}:{typed(comment, int, 'id')}",
                    f"thread by {summary(shown)}",
                )
            )
    return threads, items


def ado_policies(repo: Repo, number: int) -> tuple[str, bool]:
    answer = az_json(repo, "repos", "pr", "policy", "list", "--id", str(number))
    if type(answer) is not list:
        raise Failed("the policy answer is not a list")
    states, squash = [], False
    for entry in answer:
        config = typed(entry, dict, "configuration")
        if not config.get("isEnabled") or config.get("isDeleted"):
            continue
        kind = typed(config, str, "type", "displayName")
        if kind == "Build":
            states.append(typed(entry, str, "status"))
        elif kind == "Require a merge strategy" and (config.get("settings") or {}).get("allowSquash") is True:
            squash = True
    if "rejected" in states:
        return "FAILURE", squash
    if any(state not in ("approved", "notApplicable") for state in states):
        return "PENDING", squash
    return "SUCCESS", squash


def read_ado_pr(repo: Repo, cfg: Config, user: str, node: Any, url: str) -> Pr:
    number = typed(node, int, "pullRequestId")
    sha = typed(node, str, "lastMergeSourceCommit", "commitId")
    branch = typed(node, str, "sourceRefName").removeprefix("refs/heads/")
    title = typed(node, str, "title")
    votes = [
        (item.get("uniqueName") or item.get("displayName") or "", typed(item, int, "vote"))
        for item in typed(node, list, "reviewers")
    ]
    threads, items = ado_threads(repo, cfg, user, number)
    items += [Item(f"vote:{who}:{vote}", f"vote {vote} by {who}") for who, vote in votes if vote < 0]
    rollup, squash = ado_policies(repo, number)
    decision = (
        "CHANGES_REQUESTED"
        if any(vote < 0 for _, vote in votes)
        else "APPROVED"
        if any(vote in APPROVING_VOTES for _, vote in votes)
        else None
    )
    return Pr(
        url,
        number,
        decision,
        sha,
        branch,
        EPOCH,
        threads,
        [],
        rollup,
        title,
        MERGE_STATES.get(node.get("mergeStatus"), "UNMERGEABLE"),
        items,
        squash,
    )


def read_ado(repo: Repo, creator: str | None, top: int | None = None) -> list[Any]:
    listed = az_json(
        repo,
        "repos",
        "pr",
        "list",
        "--project",
        repo.project,
        "--repository",
        short_name(repo),
        *(["--creator", creator] if creator else []),
        *(["--top", str(top)] if top else []),
        "--status",
        "active",
    )
    if type(listed) is not list:
        raise Failed("the answer is not a list of PRs")
    if top and len(listed) >= top:
        raise Failed(f"{top} or more open PRs")
    return listed


def pr_url(repo: Repo, node: Any) -> str | None:
    number = node.get("pullRequestId") if isinstance(node, dict) else None
    return f"{url_prefix(repo)}{number}" if type(number) is int else None


def read_open(repo: Repo, node: Any) -> OpenPr:
    return OpenPr(
        f"{url_prefix(repo)}{typed(node, int, 'pullRequestId')}",
        one_line(typed(node, str, "title")),
        repo.name,
        typed(node, bool, "isDraft"),
    )


def list_open(repo: Repo, user: str) -> tuple[list[OpenPr], list[str]]:
    listed = read_ado(repo, user, REVIEW_LIMIT)
    found, failures, _ = collect(listed, lambda node: pr_url(repo, node), lambda node, _: read_open(repo, node))
    return found, failures


def list_mine(repo: Repo, cfg: Config, user: str) -> tuple[list[Pr], list[str], list[str]]:
    listed = read_ado(repo, user)
    return collect(
        listed,
        lambda node: pr_url(repo, node),
        lambda node, url: None if node.get("isDraft") is True else read_ado_pr(repo, cfg, user, node, url or ""),
    )


def waits_on_author(repo: Repo, user: str, number: int) -> bool:
    for thread in ado_open_threads(repo, number):
        every = typed(thread, list, "comments")
        if not every or every[0].get("commentType") == "system":
            continue
        comments = [item for item in every if item.get("commentType") != "system"]
        if all(
            ((item.get("author") or {}).get("uniqueName") or "").lower() == user.lower()
            for item in (comments[0], comments[-1])
        ):
            return True
    return False


def commit_date(repo: Repo, sha: str) -> datetime:
    answer = ado_invoke(repo, "commits", f"commitId={sha}")
    return moment(typed(answer, dict, "committer"), "date")


def reviewer_votes(node: Any, *, teams: bool = True) -> list[tuple[str, int]]:
    return [
        (typed(item, str, "uniqueName").lower(), typed(item, int, "vote"))
        for item in typed(node, list, "reviewers")
        if teams or item.get("isContainer") is not True
    ]


def names_me(node: Any, user: str) -> bool:
    present = {"reviewers": [item for item in typed(node, list, "reviewers") if not item.get("hasDeclined")]}
    return (user.lower(), 0) in reviewer_votes(present, teams=False)


def vote_skip(user: str, votes: list[tuple[str, int]]) -> str | None:
    if any(who == user and vote in APPROVING_VOTES for who, vote in votes):
        return "approved by me"
    if any(who != user and vote in REJECTING_VOTES for who, vote in votes):
        return "waiting on the author"
    return None


def read_ado_review(  # noqa: PLR0913, PLR0917
    repo: Repo, cfg: Config, user: str, node: Any, url: str, cutoff: datetime | None = None
) -> Review | None:
    number = typed(node, int, "pullRequestId")
    draft = typed(node, bool, "isDraft")
    creator = typed(node, str, "createdBy", "uniqueName")
    sha = typed(node, str, "lastMergeSourceCommit", "commitId")
    mine = user.lower()
    why = None
    if draft:
        why = "draft"
    elif creator.lower() == mine:
        why = "mine"
    elif is_bot(creator, cfg.ignore_logins):
        why = "bot"
    elif node.get("forkSource") is not None:
        why = "fork with no remote"
    if repo.review_requested:
        built = is_build_service(repo, typed(node, str, "createdBy", "displayName"))
        if why is None and not built and names_me(node, user):
            return Review(url, sha, None)
        if not repo.review:
            return None
    votes = reviewer_votes(node)
    why = why or stale_skip(cfg, cutoff, lambda: commit_date(repo, sha)) or vote_skip(mine, votes)
    if why is None and waits_on_author(repo, user, number):
        return Review(url, sha, "waiting on the author", held=True)
    return Review(url, sha, why)


def list_others(repo: Repo, cfg: Config, user: str, cutoff: datetime | None = None) -> tuple[list[Review], list[str]]:
    listed = read_ado(repo, None, REVIEW_LIMIT)
    reviews, failures, _ = collect(
        listed,
        lambda node: pr_url(repo, node),
        lambda node, url: read_ado_review(repo, cfg, user, node, url or "", cutoff),
    )
    return reviews, failures


def pushed_at(repo: Repo, number: int) -> datetime:
    answer = ado_invoke(repo, "pullRequestIterations", f"pullRequestId={number}")
    return max(moment(iteration, "createdDate") for iteration in typed(answer, list, "value"))


def ado_activity(repo: Repo, number: int) -> list[tuple[str, bool, datetime]]:
    answer = ado_invoke(repo, "pullRequestThreads", f"pullRequestId={number}")
    found = []
    for thread in typed(answer, list, "value"):
        if thread.get("isDeleted"):
            continue
        kind = (thread.get("properties") or {}).get("CodeReviewThreadType") or {}
        vote = kind.get("$value") == "VoteUpdate"
        for comment in typed(thread, list, "comments"):
            if comment.get("isDeleted"):
                continue
            if typed(comment, str, "commentType") != "system" or vote:
                author = typed(comment, str, "author", "uniqueName").lower()
                found.append((author, vote, moment(comment, "publishedDate")))
    return found


def read_ado_waiting(  # noqa: PLR0913, PLR0917
    repo: Repo, cfg: Config, user: str, node: Any, url: str, cutoff: datetime
) -> Waiting | None:
    number = typed(node, int, "pullRequestId")
    title = typed(node, str, "title")
    creator = typed(node, str, "createdBy", "uniqueName")
    bot = is_bot(creator, cfg.ignore_logins) or is_build_service(repo, typed(node, str, "createdBy", "displayName"))
    mine = user.lower()
    if typed(node, bool, "isDraft") or creator.lower() == mine or bot:
        return None
    votes = reviewer_votes(node, teams=False)
    asked = names_me(node, user)
    if not asked and any(who != mine and vote in APPROVING_VOTES for who, vote in votes):
        return None
    committed = commit_date(repo, typed(node, str, "lastMergeSourceCommit", "commitId"))
    if asked:
        return Waiting(url, title, creator, committed, asked=True)
    if committed < cutoff:
        return None
    pushed = pushed_at(repo, number)
    rejecting = {who for who, vote in votes if who != mine and vote in REJECTING_VOTES}
    if any(
        at > pushed and (who == mine or (voted and who in rejecting)) for who, voted, at in ado_activity(repo, number)
    ):
        return None
    return Waiting(url, title, creator, committed)


def list_waiting(repo: Repo, cfg: Config, user: str, cutoff: datetime) -> tuple[list[Waiting], list[str]]:
    listed = read_ado(repo, None, REVIEW_LIMIT)
    waiting, failures, _ = collect(
        listed,
        lambda node: pr_url(repo, node),
        lambda node, url: read_ado_waiting(repo, cfg, user, node, url or "", cutoff),
    )
    return waiting, failures
