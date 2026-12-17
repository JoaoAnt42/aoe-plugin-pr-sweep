import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from pr_sweep.config import Config, Repo
from pr_sweep.errors import Failed
from pr_sweep.models import Note
from pr_sweep.providers import github

ACCOUNT = "me-dev"
WIDGETS = "acme/widgets"
HEAD_DATE = "2026-12-10T10:00:00Z"
AFTER = "2026-12-10T11:00:00Z"
OLD_HEAD = "ab" * 20
TOKEN = "tok-me"


def pr_url(repo, number):
    return f"https://github.com/{repo}/pull/{number}"


def head_of(number):
    return f"{number % 100:02d}" * 20


def author_of(login, bot=False):
    if not login:
        return None
    return {"login": login, "__typename": "Bot" if bot else "User"}


def pr_node(
    number,
    *,
    draft=False,
    decision=None,
    rollup=None,
    threads=(),
    comments=(),
    reviews=(),
    mergeable="MERGEABLE",
    fork=None,
):
    return {
        "url": pr_url(WIDGETS, number),
        "number": number,
        "title": "Rename widget",
        "mergeable": mergeable,
        "isDraft": draft,
        "reviewDecision": decision,
        "headRefOid": head_of(number),
        "headRefName": f"feat/pr-{number}",
        "isCrossRepository": fork is not None,
        "headRepository": {"nameWithOwner": fork or WIDGETS},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "committedDate": HEAD_DATE,
                        "statusCheckRollup": None if rollup is None else {"state": rollup},
                    }
                }
            ]
        },
        "reviewThreads": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [{"id": i, "isResolved": r} for i, r in threads],
        },
        "comments": {
            "pageInfo": {"hasPreviousPage": False},
            "nodes": [
                {"id": i, "author": author_of(a, bot), "body": b, "createdAt": AFTER} for i, a, bot, b in comments
            ],
        },
        "reviews": {
            "pageInfo": {"hasPreviousPage": False},
            "nodes": [
                {"id": i, "author": author_of(a), "state": s, "body": b, "createdAt": AFTER} for i, a, s, b in reviews
            ],
        },
    }


def review_thread(resolved, first, last):
    return {
        "isResolved": resolved,
        "first": {"nodes": [{"author": author_of(first)}]},
        "last": {"nodes": [{"author": author_of(last)}]},
    }


def review_node(number, *, draft=False, author="rev-a", bot=False, reviews=(), review_threads=(), more_threads=False):
    return {
        "url": pr_url(WIDGETS, number),
        "number": number,
        "isDraft": draft,
        "headRefOid": head_of(number),
        "headRefName": f"feat/pr-{number}",
        "isCrossRepository": False,
        "headRepository": {"nameWithOwner": WIDGETS},
        "author": author_of(author, bot),
        "reviewThreads": {
            "pageInfo": {"hasNextPage": more_threads},
            "nodes": [review_thread(*found) for found in review_threads],
        },
        "reviews": {
            "pageInfo": {"hasPreviousPage": False},
            "nodes": [
                {"author": author_of(who), "state": state, "commit": None if oid is None else {"oid": oid}}
                for who, state, oid in reviews
            ],
        },
    }


def search_answer(nodes, more=False):
    return {"data": {"search": {"issueCount": len(nodes), "pageInfo": {"hasNextPage": more}, "nodes": list(nodes)}}}


class FakeGh:
    def __init__(self):
        self.calls = []
        self.tokens = {ACCOUNT: "tok-me"}
        self.answer = search_answer([])

    def __call__(self, cmd, env=None, cwd=None, timeout=60):
        self.calls.append((list(cmd), env))
        if cmd[1:4] == ["auth", "token", "-u"]:
            token = self.tokens.get(cmd[4])
            if token:
                return subprocess.CompletedProcess(cmd, 0, token + "\n", "")
            return subprocess.CompletedProcess(cmd, 1, "", "no token")
        if cmd[1:3] == ["api", "graphql"] and "-F" in cmd:
            number = int(cmd[cmd.index("-F") + 1].removeprefix("number="))
            [node] = [node for node in self.answer["data"]["search"]["nodes"] if node["number"] == number]
            found = {"reviewThreads": node["reviewThreads"]} if "reviewThreads" in node else {}
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"data": {"repository": {"pullRequest": found}}}), "")
        if cmd[1:3] == ["api", "graphql"]:
            out = self.answer if isinstance(self.answer, str) else json.dumps(self.answer)
            return subprocess.CompletedProcess(cmd, 0, out, "")
        return subprocess.CompletedProcess(cmd, 127, "", "unexpected command")

    def graphql(self):
        return [(cmd, env) for cmd, env in self.calls if cmd[1:3] == ["api", "graphql"]]


@pytest.fixture
def gh(monkeypatch):
    fake = FakeGh()
    monkeypatch.setenv("GH_TOKEN", "leaked-gh-token")
    monkeypatch.setenv("GITHUB_TOKEN", "leaked-github-token")
    monkeypatch.setattr(github, "run", fake)
    return fake


@pytest.fixture
def repo():
    return Repo(
        repo=WIDGETS, path=Path("/work/widgets"), profile="work", gh_account=ACCOUNT, host="github", name=WIDGETS
    )


@pytest.mark.parametrize(("cfg", "gh_path"), [(Config(), "gh"), (Config(gh_path="/opt/gh"), "/opt/gh")])
def test_list_mine_uses_gh_path_and_the_account_token_without_ambient_tokens(gh, repo, cfg, gh_path):
    gh.answer = search_answer([pr_node(1), pr_node(2, draft=True)])

    prs, failures, drafts = github.list_mine(repo, cfg, github.gh_token(repo, cfg))

    assert [pr.url for pr in prs] == [pr_url(WIDGETS, 1)]
    assert drafts == [pr_url(WIDGETS, 2)]
    assert failures == []
    token_cmd, token_env = gh.calls[0]
    assert token_cmd == [gh_path, "auth", "token", "-u", ACCOUNT]
    assert "GH_TOKEN" not in token_env
    assert "GITHUB_TOKEN" not in token_env
    [(cmd, env)] = gh.graphql()
    assert cmd[:3] == [gh_path, "api", "graphql"]
    assert f"q=repo:{WIDGETS} is:pr is:open author:{ACCOUNT}" in cmd
    assert env["GH_TOKEN"] == "tok-me"
    assert "GITHUB_TOKEN" not in env


def test_list_mine_reads_the_node_into_a_pr(gh, repo):
    gh.answer = search_answer(
        [
            pr_node(
                3,
                decision="CHANGES_REQUESTED",
                rollup="FAILURE",
                mergeable="CONFLICTING",
                fork="fork-user/widgets",
                threads=[("t1", False), ("t2", True)],
                comments=[("c1", "rev-a", False, "please rename"), ("c2", "linear", True, "synced")],
                reviews=[("r1", "rev-a", "CHANGES_REQUESTED", "fix it")],
            )
        ]
    )

    prs, failures, _ = github.list_mine(repo, Config(), TOKEN)

    assert failures == []
    assert len(prs) == 1
    pr = prs[0]
    assert (pr.url, pr.number, pr.decision, pr.sha, pr.branch) == (
        pr_url(WIDGETS, 3),
        3,
        "CHANGES_REQUESTED",
        head_of(3),
        "feat/pr-3",
    )
    assert (pr.rollup, pr.title, pr.mergeable, pr.head_repo) == (
        "FAILURE",
        "Rename widget",
        "CONFLICTING",
        "fork-user/widgets",
    )
    assert pr.committed == datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    assert pr.threads == ["t1"]
    after = datetime(2026, 12, 10, 11, 0, tzinfo=UTC)
    assert pr.notes == [
        Note("c1", "comment", "rev-a", "", "please rename", after, True),
        Note("c2", "comment", "linear", "", "synced", after, False),
        Note("r1", "review", "rev-a", "CHANGES_REQUESTED", "fix it", after, True),
    ]


def test_an_empty_search_lists_nothing(gh, repo):
    gh.answer = search_answer([])

    assert github.list_mine(repo, Config(), TOKEN) == ([], [], [])
    assert len(gh.graphql()) == 1


@pytest.mark.parametrize(
    "answer",
    [
        {"errors": [{"message": "rate limited"}]},
        {"data": {}},
        search_answer([pr_node(1)], more=True),
    ],
    ids=["errors body", "no data.search", "more than 100 PRs"],
)
def test_list_mine_fails_the_whole_repo_on_a_bad_answer(gh, repo, answer):
    gh.answer = answer

    with pytest.raises(Failed):
        github.list_mine(repo, Config(), TOKEN)


def drop(key):
    return lambda node: node.pop(key)


def set_value(key, value):
    return lambda node: node.update({key: value})


def comment_without_date(node):
    node["comments"]["nodes"][0].pop("createdAt")


@pytest.mark.parametrize(
    "break_node",
    [drop("headRefOid"), set_value("number", "1"), set_value("title", 5), comment_without_date],
    ids=["missing headRefOid", "mistyped number", "mistyped title", "comment without createdAt"],
)
def test_a_bad_node_fails_only_that_pr(gh, repo, break_node):
    bad = pr_node(1, comments=[("c1", "rev-a", False, "please rename")])
    break_node(bad)
    gh.answer = search_answer([bad, pr_node(2)])

    prs, failures, drafts = github.list_mine(repo, Config(), TOKEN)

    assert [pr.url for pr in prs] == [pr_url(WIDGETS, 2)]
    assert len(failures) == 1
    assert pr_url(WIDGETS, 1) in failures[0]
    assert drafts == []


def test_list_others_returns_reviews_with_the_reason_to_skip(gh, repo):
    me = ACCOUNT
    skipped = {
        1: (dict(draft=True), "draft"),
        2: (dict(author="dependabot", bot=True), "bot"),
        3: (dict(author="renovate[bot]"), "bot"),
        4: (dict(reviews=[(me, "APPROVED", head_of(4))]), "approved by me"),
        5: (dict(reviews=[("rev-a", "CHANGES_REQUESTED", head_of(5))]), "waiting on the author"),
    }
    reviewed_on_head = {
        6: dict(reviews=[(me, "COMMENTED", head_of(6))]),
        7: dict(reviews=[(me, "COMMENTED", OLD_HEAD), (me, "CHANGES_REQUESTED", head_of(7))]),
    }
    offered = {
        10: dict(),
        11: dict(reviews=[(me, "COMMENTED", OLD_HEAD)]),
        12: dict(reviews=[("rev-a", "CHANGES_REQUESTED", OLD_HEAD)]),
    }
    nodes = [review_node(n, **kwargs) for n, (kwargs, _) in skipped.items()]
    nodes += [review_node(n, **kwargs) for n, kwargs in {**reviewed_on_head, **offered}.items()]
    gh.answer = search_answer(nodes)

    reviews, failures = github.list_others(repo, Config(), TOKEN)

    assert failures == []
    by_url = {review.url: review for review in reviews}
    assert set(by_url) == {pr_url(WIDGETS, n) for n in [*skipped, *reviewed_on_head, *offered]}
    for number, (_, why) in skipped.items():
        assert by_url[pr_url(WIDGETS, number)].skip == why
    for number in reviewed_on_head:
        assert by_url[pr_url(WIDGETS, number)].skip
    for number in offered:
        assert by_url[pr_url(WIDGETS, number)].skip is None
        assert by_url[pr_url(WIDGETS, number)].sha == head_of(number)
    [(cmd, _), *thread_calls] = gh.graphql()
    assert f"q=repo:{WIDGETS} is:pr is:open -author:{ACCOUNT}" in cmd
    assert [call[call.index("-F") + 1] for call, _ in thread_calls] == [
        f"number={n}" for n in [*reviewed_on_head, *offered]
    ]
    assert all(call[-6:-2] == ["-f", "owner=acme", "-f", "name=widgets"] for call, _ in thread_calls)


MINE_WAITING = (False, ACCOUNT, ACCOUNT)
ANSWERED = (False, ACCOUNT, "rev-a")
REVIEWED_ON_HEAD = [(ACCOUNT, "COMMENTED", head_of(1))]
THREAD_CASES = {
    "my unresolved thread with my comment last": (dict(review_threads=[MINE_WAITING]), "waiting on the author"),
    "my login in another case": (
        dict(review_threads=[(False, ACCOUNT.upper(), ACCOUNT.title())]),
        "waiting on the author",
    ),
    "my review on this head": (
        dict(reviews=REVIEWED_ON_HEAD, review_threads=[MINE_WAITING]),
        "waiting on the author",
    ),
    "one answered thread and one waiting": (dict(review_threads=[ANSWERED, MINE_WAITING]), "waiting on the author"),
    "approved by me": (
        dict(reviews=[(ACCOUNT, "APPROVED", head_of(1))], review_threads=[MINE_WAITING]),
        "approved by me",
    ),
    "draft": (dict(draft=True, review_threads=[MINE_WAITING]), "draft"),
    "another reviewer's changes requested": (
        dict(reviews=[("rev-a", "CHANGES_REQUESTED", head_of(1))], review_threads=[MINE_WAITING]),
        "waiting on the author",
    ),
    "thread someone else started": (dict(review_threads=[(False, "rev-a", ACCOUNT)]), None),
    "thread the author replied to": (dict(review_threads=[ANSWERED]), None),
    "thread resolved": (dict(review_threads=[(True, ACCOUNT, ACCOUNT)]), None),
    "deleted author last": (dict(review_threads=[(False, ACCOUNT, None)]), None),
    "deleted author first": (dict(review_threads=[(False, None, ACCOUNT)]), None),
    "no threads": (dict(), None),
    "more than 100 threads": (dict(review_threads=[MINE_WAITING], more_threads=True), None),
    "answered thread on a head I reviewed": (
        dict(reviews=REVIEWED_ON_HEAD, review_threads=[ANSWERED]),
        "reviewed by me on this head",
    ),
}
HELD_CASES = {
    "my unresolved thread with my comment last",
    "my login in another case",
    "my review on this head",
    "one answered thread and one waiting",
}


@pytest.mark.parametrize(
    ("case", "kwargs", "expected"),
    [(case, kwargs, expected) for case, (kwargs, expected) in THREAD_CASES.items()],
    ids=THREAD_CASES,
)
def test_a_review_waits_on_the_author_only_while_a_thread_i_started_has_my_comment_last(
    gh, repo, case, kwargs, expected
):
    gh.answer = search_answer([review_node(1, **kwargs)])

    reviews, failures = github.list_others(repo, Config(), TOKEN)

    assert failures == []
    assert [(review.url, review.skip, review.held) for review in reviews] == [
        (pr_url(WIDGETS, 1), expected, case in HELD_CASES)
    ]
