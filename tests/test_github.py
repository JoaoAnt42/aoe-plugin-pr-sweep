import json
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import harness
from harness import check_run, checks_answer
from pr_sweep import config
from pr_sweep.config import Config, Repo
from pr_sweep.errors import Failed
from pr_sweep.models import Note, Thread
from pr_sweep.providers import github

ACCOUNT = "me-dev"
WIDGETS = "acme/widgets"
HEAD_DATE = "2026-12-10T10:00:00Z"
AFTER = "2026-12-10T11:00:00Z"
OLD_HEAD = "ab" * 20
TOKEN = "tok-me"
CUTOFF = datetime.fromisoformat(HEAD_DATE) - timedelta(days=7)
STALE_DATE = (CUTOFF - timedelta(seconds=1)).isoformat()


def pr_url(repo, number):
    return f"https://github.com/{repo}/pull/{number}"


def head_of(number):
    return f"{number % 100:02d}" * 20


def author_of(login, bot=False):
    if not login:
        return None
    return {"login": login, "__typename": "Bot" if bot else "User"}


def thread_lookup(authors):
    if authors is None:
        return None
    return {
        "comments": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [{"author": None if who is None else author_of(*who)} for who in authors],
        }
    }


def thread_entry(thread):
    thread_id, resolved, *rest = thread
    return {"id": thread_id, "isResolved": resolved, "_lookup": thread_lookup(rest[0] if rest else [("rev-a", False)])}


def commit_id_of(number):
    return f"C_{number}"


def commit_status(context, state="SUCCESS"):
    return {"__typename": "StatusContext", "context": context, "state": state}


def pr_node(
    number,
    *,
    draft=False,
    decision=None,
    rollup=None,
    checks=None,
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
                        "id": commit_id_of(number),
                        "committedDate": HEAD_DATE,
                        "statusCheckRollup": None if rollup is None else {"state": rollup},
                        "_checks": checks if isinstance(checks, dict) else checks_answer(checks or []),
                    }
                }
            ]
        },
        "reviewThreads": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [thread_entry(thread) for thread in threads],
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


def review_node(
    number,
    *,
    draft=False,
    author="rev-a",
    bot=False,
    reviews=(),
    review_threads=(),
    more_threads=False,
    committed=HEAD_DATE,
):
    return {
        "id": f"PR_{number}",
        "url": pr_url(WIDGETS, number),
        "number": number,
        "isDraft": draft,
        "headRefOid": head_of(number),
        "headRefName": f"feat/pr-{number}",
        "isCrossRepository": False,
        "headRepository": {"nameWithOwner": WIDGETS},
        "author": author_of(author, bot),
        "commits": {"nodes": [{"commit": {"committedDate": committed}}]},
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
        joined = " ".join(cmd)
        if cmd[1:3] == ["api", "graphql"] and "node(id:" in joined and "statusCheckRollup" in joined:
            commit_id = next(part.removeprefix("id=") for part in cmd if part.startswith("id="))
            [commit] = [
                node["commits"]["nodes"][0]["commit"]
                for node in self.answer["data"]["search"]["nodes"]
                if node["commits"]["nodes"][0]["commit"]["id"] == commit_id
            ]
            return subprocess.CompletedProcess(cmd, 0, json.dumps(commit["_checks"]), "")
        if cmd[1:3] == ["api", "graphql"] and "node(id:" in joined:
            pr_id = next(part.removeprefix("id=") for part in cmd if part.startswith("id="))
            [node] = [node for node in self.answer["data"]["search"]["nodes"] if node["id"] == pr_id]
            found = {"reviewThreads": node["reviewThreads"]} if "reviewThreads" in node else {}
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"data": {"node": found}}), "")
        if cmd[1:3] == ["api", "graphql"] and "nodes(ids" in joined:
            answer = self.thread_answer(joined)
            return subprocess.CompletedProcess(cmd, 1 if "errors" in answer else 0, json.dumps(answer), "")
        if cmd[1:3] == ["api", "graphql"]:
            out = self.answer if isinstance(self.answer, str) else json.dumps(self.answer)
            return subprocess.CompletedProcess(cmd, 0, out, "")
        return subprocess.CompletedProcess(cmd, 127, "", "unexpected command")

    def thread_answer(self, joined):
        known = {
            entry["id"]: entry["_lookup"]
            for node in self.answer["data"]["search"]["nodes"]
            for entry in node["reviewThreads"]["nodes"]
        }
        asked = sorted(
            (match.start(), thread_id)
            for thread_id in known
            for match in re.finditer(rf"(?<![\w:-]){re.escape(thread_id)}(?![\w:-])", joined)
        )
        ids = list(dict.fromkeys(thread_id for _, thread_id in asked))
        nodes = [None if known[i] is None else {"id": i, **known[i]} for i in ids]
        missing = [{"type": "NOT_FOUND", "path": ["nodes", at]} for at, node in enumerate(nodes) if node is None]
        return {"data": {"nodes": nodes}, **({"errors": missing} if missing else {})}

    def graphql(self):
        return [(cmd, env) for cmd, env in self.calls if cmd[1:3] == ["api", "graphql"]]

    def check_lookups(self):
        return [
            (cmd, env)
            for cmd, env in self.graphql()
            if "node(id:" in " ".join(cmd) and "statusCheckRollup" in " ".join(cmd)
        ]

    def lookups(self):
        return [" ".join(cmd) for cmd, _ in self.graphql() if "nodes(ids" in " ".join(cmd)]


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
                threads=[("t1", False, [("alice", False)]), ("t2", True)],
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
    assert pr.threads == [Thread("t1", "alice", True, "t1")]
    after = datetime(2026, 12, 10, 11, 0, tzinfo=UTC)
    assert pr.notes == [
        Note("c1", "comment", "rev-a", "", "please rename", after, True),
        Note("c2", "comment", "linear", "", "synced", after, False),
        Note("r1", "review", "rev-a", "CHANGES_REQUESTED", "fix it", after, True),
    ]


def test_thread_authors_are_read_with_one_nodes_call_per_pr_that_has_unresolved_threads(gh, repo):
    gh.answer = search_answer(
        [
            pr_node(
                1,
                threads=[
                    ("PRRT_person", False, [("alice", False)]),
                    ("PRRT_app", False, [("coderabbitai", True)]),
                    ("PRRT_listed", False, [("linear", False), (ACCOUNT.upper(), False)]),
                    ("PRRT_replied", False, [("coderabbitai", True), ("alice", False)]),
                    ("PRRT_done", True, [("alice", False)]),
                ],
            ),
            pr_node(2),
            pr_node(3, draft=True, threads=[("PRRT_draft", False)]),
            pr_node(4, threads=[("PRRT_other", False, [("coderabbitai", True), (ACCOUNT, False)])]),
        ]
    )

    prs, failures, drafts = github.list_mine(repo, Config(ignore_logins=["linear"]), TOKEN)

    assert failures == []
    assert drafts == [pr_url(WIDGETS, 3)]
    by_number = {pr.number: pr for pr in prs}
    assert by_number[1].threads == [
        Thread("PRRT_person", "alice", True, "PRRT_person"),
        Thread("PRRT_app", "coderabbitai", False, "PRRT_app"),
        Thread("PRRT_listed", "linear", False, "PRRT_listed"),
        Thread("PRRT_replied", "coderabbitai", True, "PRRT_replied:person"),
    ]
    assert by_number[2].threads == []
    assert by_number[4].threads == [Thread("PRRT_other", "coderabbitai", False, "PRRT_other")]
    first, second = gh.lookups()
    assert len(gh.graphql()) == 3
    for thread_id in ("PRRT_person", "PRRT_app", "PRRT_listed", "PRRT_replied"):
        assert thread_id in first
    for thread_id in ("PRRT_done", "PRRT_draft", "PRRT_other"):
        assert thread_id not in first
    assert "PRRT_other" in second


def test_a_thread_deleted_before_its_lookup_fails_only_that_pr(gh, repo):
    gh.answer = search_answer([pr_node(1, threads=[("PRRT_gone", False, None)]), pr_node(2)])

    prs, failures, _ = github.list_mine(repo, Config(), TOKEN)

    assert [pr.url for pr in prs] == [pr_url(WIDGETS, 2)]
    assert len(failures) == 1
    assert pr_url(WIDGETS, 1) in failures[0]


def test_a_thread_without_a_known_author_is_the_blocking_ghost(gh, repo):
    gh.answer = search_answer([pr_node(1, threads=[("PRRT_empty", False, []), ("PRRT_null", False, [None])])])

    prs, failures, _ = github.list_mine(repo, Config(), TOKEN)

    assert failures == []
    assert prs[0].threads == [
        Thread("PRRT_empty", "ghost", True, "PRRT_empty"),
        Thread("PRRT_null", "ghost", True, "PRRT_null"),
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


TESSL = "Tessl Verify"
TESSL_CANCELLED = check_run(TESSL, conclusion="CANCELLED")
BUILD_PASSED = check_run("build")
NEWER = dict(run=2, started="2026-12-10T12:00:00Z", ended="2026-12-10T12:00:00Z")
LATER = "2026-12-10T11:00:00Z"
LATEST = "2026-12-10T13:00:00Z"
CANCELLED = check_run("test", conclusion="CANCELLED")
CANCELLED_LATE = check_run("test", conclusion="CANCELLED", ended=LATEST)
FAILED = check_run("test", conclusion="FAILURE")
PASSED_NEWER = check_run("test", **NEWER)
SKIPPED_NEWER = check_run("test", conclusion="SKIPPED", **NEWER)
RUNNING_NEWER = check_run("test", status="IN_PROGRESS", conclusion=None, suite="IN_PROGRESS", **NEWER)
QUEUED_NEWER = check_run("test", status="QUEUED", conclusion=None, suite="QUEUED", **NEWER)
LINT_NEWER = check_run("lint", **NEWER)
ROLLUP_CASES = {
    "an ignored cancelled check beside a passed one": (
        [TESSL],
        "FAILURE",
        [TESSL_CANCELLED, BUILD_PASSED],
        "SUCCESS",
        1,
    ),
    "a glob entry": (["tessl*"], "FAILURE", [TESSL_CANCELLED, BUILD_PASSED], "SUCCESS", 1),
    "an entry in another case": (["TESSL verify"], "FAILURE", [TESSL_CANCELLED, BUILD_PASSED], "SUCCESS", 1),
    "an ignored commit status": (
        ["ci/legacy"],
        "FAILURE",
        [commit_status("ci/legacy", "FAILURE"), BUILD_PASSED],
        "SUCCESS",
        1,
    ),
    "an entry with literal brackets": (
        ["e2e [1/*]"],
        "FAILURE",
        [check_run("e2e [1/4]", conclusion="FAILURE"), BUILD_PASSED],
        "SUCCESS",
        1,
    ),
    "two ignored checks with the same name": (
        [TESSL],
        "FAILURE",
        [TESSL_CANCELLED, check_run(TESSL, conclusion="FAILURE"), BUILD_PASSED],
        "SUCCESS",
        1,
    ),
    "a real failure beside an ignored check": (
        [TESSL],
        "FAILURE",
        [TESSL_CANCELLED, check_run("build", conclusion="FAILURE")],
        "FAILURE",
        1,
    ),
    "a failed commit status beside an ignored check": (
        [TESSL],
        "FAILURE",
        [TESSL_CANCELLED, commit_status("ci/legacy", "ERROR")],
        "FAILURE",
        1,
    ),
    "a cancelled check that is not ignored": (
        [TESSL],
        "FAILURE",
        [TESSL_CANCELLED, check_run("lint", conclusion="CANCELLED")],
        "FAILURE",
        1,
    ),
    **{
        f"a {conclusion} check that is not ignored": (
            [TESSL],
            "FAILURE",
            [TESSL_CANCELLED, check_run("lint", conclusion=conclusion)],
            "FAILURE",
            1,
        )
        for conclusion in ("TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE")
    },
    "a stale check run": ([TESSL], "FAILURE", [TESSL_CANCELLED, check_run("lint", conclusion="STALE")], "PENDING", 1),
    "a pending commit status": (
        [TESSL],
        "FAILURE",
        [TESSL_CANCELLED, commit_status("ci/legacy", "PENDING")],
        "PENDING",
        1,
    ),
    "neutral and skipped checks count as passed": (
        [TESSL],
        "FAILURE",
        [
            TESSL_CANCELLED,
            check_run("docs", conclusion="NEUTRAL"),
            check_run("deploy", conclusion="SKIPPED"),
            BUILD_PASSED,
        ],
        "SUCCESS",
        1,
    ),
    "checks still queued or running": (
        [TESSL],
        "FAILURE",
        [
            TESSL_CANCELLED,
            check_run("build", status="QUEUED", conclusion=None),
            check_run("test", status="IN_PROGRESS", conclusion=None),
        ],
        "PENDING",
        1,
    ),
    "a failure beside a check still running": (
        [TESSL],
        "FAILURE",
        [
            TESSL_CANCELLED,
            check_run("build", conclusion="FAILURE"),
            check_run("test", status="IN_PROGRESS", conclusion=None),
        ],
        "FAILURE",
        1,
    ),
    "an ignored check still running": (
        [TESSL],
        "PENDING",
        [check_run(TESSL, status="IN_PROGRESS", conclusion=None), BUILD_PASSED],
        "SUCCESS",
        1,
    ),
    "every check ignored": ([TESSL], "FAILURE", [TESSL_CANCELLED], None, 1),
    "no check matches the entry": ([TESSL + "x"], "FAILURE", [BUILD_PASSED, check_run("test")], "FAILURE", 1),
    "no checks listed": ([TESSL], "FAILURE", [], "FAILURE", 1),
    "more than 100 checks": (
        [TESSL],
        "FAILURE",
        checks_answer([TESSL_CANCELLED, BUILD_PASSED], more=True),
        "FAILURE",
        1,
    ),
    "an empty setting": ([], "FAILURE", [TESSL_CANCELLED, BUILD_PASSED], "FAILURE", 1),
    "a green PR": ([TESSL], "SUCCESS", [TESSL_CANCELLED, BUILD_PASSED], "SUCCESS", 0),
    "a PR without a rollup": ([TESSL], None, [TESSL_CANCELLED, BUILD_PASSED], None, 0),
    "a green PR with an empty setting": ([], "SUCCESS", [PASSED_NEWER, CANCELLED], "SUCCESS", 0),
    "a cancelled check replaced by a newer pass": (
        [],
        "FAILURE",
        [PASSED_NEWER, CANCELLED, BUILD_PASSED],
        "SUCCESS",
        1,
    ),
    "a cancelled check replaced by a newer skip": (
        [],
        "FAILURE",
        [CANCELLED, SKIPPED_NEWER, BUILD_PASSED],
        "SUCCESS",
        1,
    ),
    "an errored PR with a replaced check": ([], "ERROR", [PASSED_NEWER, CANCELLED], "SUCCESS", 1),
    "a failure in the older run beside a replaced check": (
        [],
        "FAILURE",
        [PASSED_NEWER, CANCELLED, check_run("lint", conclusion="FAILURE")],
        "FAILURE",
        1,
    ),
    "a replaced check with an entry that matches nothing": (
        [TESSL],
        "FAILURE",
        [PASSED_NEWER, CANCELLED, BUILD_PASSED],
        "SUCCESS",
        1,
    ),
    "a replaced check beside an ignored one": (
        [TESSL],
        "FAILURE",
        [PASSED_NEWER, TESSL_CANCELLED, CANCELLED],
        "SUCCESS",
        1,
    ),
    "a pending PR with nothing replaced": ([], "PENDING", [BUILD_PASSED], "PENDING", 1),
    "more than 100 checks with a replaced one": (
        [],
        "FAILURE",
        checks_answer([PASSED_NEWER, CANCELLED], more=True),
        "FAILURE",
        1,
    ),
    "a newer failure after an older pass": (
        [],
        "FAILURE",
        [
            check_run("test", conclusion="FAILURE", run=2, started=LATER),
            check_run("test"),
            check_run("test", workflow=2, run=3, started=LATEST),
        ],
        "FAILURE",
        1,
    ),
    "a failed check replaced by a newer pass": ([], "FAILURE", [PASSED_NEWER, FAILED], "SUCCESS", 1),
    "a newer run queued after a failure": ([], "FAILURE", [QUEUED_NEWER, FAILED], "PENDING", 1),
    "a newer run still going after a failure": ([], "FAILURE", [FAILED, RUNNING_NEWER], "PENDING", 1),
    "a cancelled check replaced by a run still going": ([], "FAILURE", [RUNNING_NEWER, CANCELLED], "PENDING", 1),
    "the same check name failed in another workflow": (
        [],
        "FAILURE",
        [check_run("test", workflow=2, **NEWER), FAILED],
        "FAILURE",
        1,
    ),
    "a cancelled check with only an older pass": (
        [],
        "FAILURE",
        [
            check_run("test", conclusion="CANCELLED", run=2, started=LATER),
            check_run("test"),
            check_run("test", workflow=2, run=3, started=LATEST),
        ],
        "FAILURE",
        1,
    ),
    "a cancelled check beside a newer run of another workflow": (
        [],
        "FAILURE",
        [check_run("lint", workflow=2, suite="IN_PROGRESS", **NEWER), CANCELLED],
        "FAILURE",
        1,
    ),
    "a cancelled check beside a newer run for another event": (
        [],
        "FAILURE",
        [check_run("lint", event="push", suite="IN_PROGRESS", **NEWER), CANCELLED],
        "FAILURE",
        1,
    ),
    "a cancelled check beside a later re-run of an older workflow run": (
        [],
        "FAILURE",
        [
            check_run("lint", started=LATER, suite="IN_PROGRESS"),
            check_run("test", conclusion="CANCELLED", run=2),
        ],
        "FAILURE",
        1,
    ),
    "a newer run that has not listed the cancelled check": (
        [],
        "FAILURE",
        [check_run("lint", suite="IN_PROGRESS", **NEWER), CANCELLED],
        "PENDING",
        1,
    ),
    "a newer run that is queued and has not listed the cancelled check": (
        [],
        "FAILURE",
        [CANCELLED, check_run("lint", conclusion="SKIPPED", suite="QUEUED", **NEWER)],
        "PENDING",
        1,
    ),
    "a newer run that completed without the cancelled check": (
        [],
        "FAILURE",
        [LINT_NEWER, CANCELLED],
        "SUCCESS",
        1,
    ),
    "a newer run that completed with another check failed": (
        [],
        "FAILURE",
        [check_run("lint", conclusion="FAILURE", **NEWER), CANCELLED],
        "FAILURE",
        1,
    ),
    "a failure with only a newer skip": ([], "FAILURE", [SKIPPED_NEWER, FAILED], "FAILURE", 1),
    "a failure with only a newer cancelled run": (
        [],
        "FAILURE",
        [
            check_run("test", conclusion="CANCELLED", **NEWER),
            FAILED,
            check_run("lint", run=3, started=LATEST),
        ],
        "FAILURE",
        1,
    ),
    "a failure then a cancelled run then a skip": (
        [],
        "FAILURE",
        [
            check_run("test", conclusion="SKIPPED", run=3, started=LATEST),
            FAILED,
            check_run("test", conclusion="CANCELLED", **NEWER),
        ],
        "FAILURE",
        1,
    ),
    "an older workflow run re-run and failed": (
        [],
        "FAILURE",
        [check_run("test", conclusion="FAILURE", started=LATER), check_run("test", run=2)],
        "FAILURE",
        1,
    ),
    "an older workflow run re-run and passed after a cancelled one": (
        [],
        "FAILURE",
        [check_run("test", conclusion="CANCELLED", run=2), check_run("test", started=LATER)],
        "SUCCESS",
        1,
    ),
    "a failed check and a later pass in one workflow run": (
        [],
        "FAILURE",
        [check_run("test", started=LATER), FAILED],
        "FAILURE",
        1,
    ),
    "a cancelled check and a later pass in one workflow run": (
        [],
        "FAILURE",
        [check_run("test", started=LATER), CANCELLED],
        "FAILURE",
        1,
    ),
    "a failure for one event and a pass for another": (
        [],
        "FAILURE",
        [check_run("test", **NEWER), check_run("test", conclusion="FAILURE", event="push")],
        "FAILURE",
        1,
    ),
    "a failed check without a workflow run": (
        [],
        "FAILURE",
        [check_run("test", run=None, started=LATER), check_run("test", conclusion="FAILURE", run=None)],
        "FAILURE",
        1,
    ),
    "a failed check without a workflow run beside one with it": (
        [],
        "FAILURE",
        [PASSED_NEWER, check_run("test", conclusion="FAILURE", run=None)],
        "FAILURE",
        1,
    ),
    "a failed check beside a later pass without a workflow run": (
        [],
        "FAILURE",
        [check_run("test", run=None, started=LATER), FAILED],
        "FAILURE",
        1,
    ),
    "a failed check without a start time": (
        [],
        "FAILURE",
        [PASSED_NEWER, check_run("test", conclusion="FAILURE", started=None)],
        "FAILURE",
        1,
    ),
    "a failed check beside a pass without a start time": (
        [],
        "FAILURE",
        [check_run("test", run=2, started=None), FAILED],
        "FAILURE",
        1,
    ),
    "a cancelled check without a workflow run": (
        [],
        "FAILURE",
        [check_run("test", run=None, started=LATER), check_run("test", conclusion="CANCELLED", run=None)],
        "FAILURE",
        1,
    ),
    "a replaced check beside checks without a workflow run": (
        [],
        "FAILURE",
        [PASSED_NEWER, CANCELLED, check_run("CodeRabbit", run=None, started=None), commit_status("ci/legacy")],
        "SUCCESS",
        1,
    ),
    "a cancelled check without a workflow run beside one with it": (
        [],
        "FAILURE",
        [check_run("test", conclusion="CANCELLED", run=None), BUILD_PASSED],
        "FAILURE",
        1,
    ),
    "a newer run without the cancelled check beside a commit status": (
        [],
        "FAILURE",
        [LINT_NEWER, CANCELLED, commit_status("ci/legacy")],
        "SUCCESS",
        1,
    ),
    "a cancelled run and a cancelled re-run of an older one": (
        [],
        "FAILURE",
        [check_run("test", conclusion="CANCELLED", run=2), check_run("test", conclusion="CANCELLED", started=LATER)],
        "FAILURE",
        1,
    ),
    "an older workflow run re-run and skipped after a cancelled one": (
        [],
        "FAILURE",
        [
            check_run("test", conclusion="CANCELLED", run=2),
            check_run("test", conclusion="SKIPPED", started=LATER, ended=LATER),
        ],
        "SUCCESS",
        1,
    ),
    "two newer runs without the cancelled check and the newest still going": (
        [],
        "FAILURE",
        [check_run("build", run=3, started=LATEST, suite="IN_PROGRESS"), CANCELLED, LINT_NEWER],
        "PENDING",
        1,
    ),
    "an older check still running beside a newer pass": (
        [],
        "PENDING",
        [check_run("test", status="IN_PROGRESS", conclusion=None, ended=None, suite="IN_PROGRESS"), PASSED_NEWER],
        "PENDING",
        1,
    ),
    "a failure and a pass that started together": ([], "FAILURE", [check_run("test", run=2), FAILED], "FAILURE", 1),
    "a failure with only a newer stale run": (
        [],
        "FAILURE",
        [check_run("test", conclusion="STALE", **NEWER), FAILED],
        "FAILURE",
        1,
    ),
    "a newer skip that started before the cancellation": ([], "FAILURE", [SKIPPED_NEWER, CANCELLED_LATE], "FAILURE", 1),
    "a newer skip that started as the check was cancelled": (
        [],
        "FAILURE",
        [SKIPPED_NEWER, check_run("test", conclusion="CANCELLED", ended=NEWER["started"])],
        "SUCCESS",
        1,
    ),
    "a newer run that started nothing after the cancellation": (
        [],
        "FAILURE",
        [LINT_NEWER, CANCELLED_LATE],
        "FAILURE",
        1,
    ),
    "a newer run over before the cancellation and another still going": (
        [],
        "FAILURE",
        [
            check_run("lint", run=3, started=LATER),
            check_run("lint", suite="IN_PROGRESS", **NEWER),
            check_run("test", conclusion="CANCELLED", ended="2026-12-10T11:30:00Z"),
        ],
        "PENDING",
        1,
    ),
    "a newer pass that started before the cancellation": ([], "FAILURE", [PASSED_NEWER, CANCELLED_LATE], "SUCCESS", 1),
    "a newer skip of a cancelled check without an end time": (
        [],
        "FAILURE",
        [SKIPPED_NEWER, check_run("test", conclusion="CANCELLED", ended=None)],
        "FAILURE",
        1,
    ),
    "a failed check replaced in a run still going": (
        [],
        "FAILURE",
        [check_run("test", suite="IN_PROGRESS", **NEWER), FAILED],
        "PENDING",
        1,
    ),
    "a cancelled check replaced in a run still going": (
        [],
        "FAILURE",
        [check_run("test", suite="IN_PROGRESS", **NEWER), CANCELLED],
        "PENDING",
        1,
    ),
    "a newer run that skipped the check before its cancellation and went on": (
        [],
        "FAILURE",
        [
            SKIPPED_NEWER,
            check_run("report", run=2, started=LATEST),
            check_run("test", conclusion="CANCELLED", ended="2026-12-10T12:30:00Z"),
        ],
        "FAILURE",
        1,
    ),
    "a cancelled re-run beside a newer run that passed before it and went on": (
        [],
        "FAILURE",
        [
            check_run("test", conclusion="CANCELLED", started=LATER, ended=LATER),
            check_run("test", run=2),
            check_run("report", run=2, started=LATEST),
        ],
        "FAILURE",
        1,
    ),
    "an old skip that a re-run gave a later start": (
        [],
        "FAILURE",
        [
            check_run("test", conclusion="CANCELLED", run=2, started=LATER, ended=LATER),
            check_run("test", conclusion="SKIPPED", started=LATEST),
        ],
        "FAILURE",
        1,
    ),
    "a newer run whose only later start is an old skip": (
        [],
        "FAILURE",
        [
            check_run("test", conclusion="CANCELLED", ended=LATER),
            check_run("lint", conclusion="SKIPPED", run=2, started=LATEST),
        ],
        "FAILURE",
        1,
    ),
    "a skip without an end time after the cancellation": (
        [],
        "FAILURE",
        [check_run("test", conclusion="SKIPPED", run=2, started=LATER, ended=None), CANCELLED],
        "SUCCESS",
        1,
    ),
    "two newer runs without the cancelled check and the older still going": (
        [],
        "FAILURE",
        [CANCELLED, check_run("lint", suite="IN_PROGRESS", **NEWER), check_run("lint", run=3, started=LATEST)],
        "PENDING",
        1,
    ),
    "two newer runs with the newest listed last": (
        [],
        "FAILURE",
        [LINT_NEWER, CANCELLED, check_run("build", run=3, started=LATEST, suite="IN_PROGRESS")],
        "PENDING",
        1,
    ),
    "a newer run whose only check has no start time": (
        [],
        "FAILURE",
        [check_run("lint", run=2, started=None), CANCELLED],
        "FAILURE",
        1,
    ),
    "an older workflow run re-run and stale after a cancelled one": (
        [],
        "FAILURE",
        [check_run("test", conclusion="CANCELLED", run=2), check_run("test", conclusion="STALE", started=LATER)],
        "FAILURE",
        1,
    ),
    "two later passes and the last started still going": (
        [],
        "FAILURE",
        [
            check_run("test", run=2, started=LATEST, suite="IN_PROGRESS"),
            FAILED,
            check_run("test", run=3, started=LATER),
        ],
        "PENDING",
        1,
    ),
    "two later passes and the first started still going": (
        [],
        "FAILURE",
        [
            check_run("test", run=2, started=LATEST),
            FAILED,
            check_run("test", run=3, started=LATER, suite="IN_PROGRESS"),
        ],
        "PENDING",
        1,
    ),
    "a passed check beside a newer pass in a run still going": (
        [TESSL],
        "FAILURE",
        [TESSL_CANCELLED, BUILD_PASSED, check_run("build", suite="IN_PROGRESS", **NEWER)],
        "SUCCESS",
        1,
    ),
    "a skip queued before the cancellation and decided after it": (
        [],
        "FAILURE",
        [
            check_run("test", conclusion="CANCELLED", started=LATER, ended="2026-12-10T11:30:00Z"),
            check_run("test", conclusion="SKIPPED", run=2, started="2026-12-10T10:30:00Z", ended=NEWER["ended"]),
        ],
        "SUCCESS",
        1,
    ),
    "a skip decided the second the check started and was cancelled": (
        [],
        "FAILURE",
        [
            check_run("test", conclusion="CANCELLED", started=LATER, ended=LATER),
            check_run("test", conclusion="SKIPPED", run=2, started=LATEST, ended=LATER),
        ],
        "SUCCESS",
        1,
    ),
}


def ignoring(entries):
    return config.load({"ignore_checks": entries})


@pytest.mark.parametrize(
    ("entries", "state", "checks", "expected", "lookups"),
    list(ROLLUP_CASES.values()),
    ids=list(ROLLUP_CASES),
)
def test_the_rollup_is_worked_out_from_the_checks_that_are_not_ignored(
    gh, repo, entries, state, checks, expected, lookups
):
    gh.answer = search_answer([pr_node(1, rollup=state, checks=checks)])

    prs, failures, _ = github.list_mine(repo, ignoring(entries), TOKEN)

    assert failures == []
    assert [pr.rollup for pr in prs] == [expected]
    assert len(gh.check_lookups()) == lookups
    for cmd, env in gh.check_lookups():
        assert cmd[:3] == ["gh", "api", "graphql"]
        assert f"id={commit_id_of(1)}" in cmd
        assert env["GH_TOKEN"] == TOKEN


def test_the_queries_select_the_commit_id_and_what_tells_check_runs_apart(gh, repo):
    gh.answer = search_answer([pr_node(1, rollup="FAILURE")])

    github.list_mine(repo, Config(), TOKEN)

    [(cmd, _), (checks_cmd, _)] = gh.graphql()
    commit_part = next(part for part in cmd if part.startswith("query=")).split("commits(last: 1)")[1]
    assert re.search(r"\bid\b", commit_part.split("reviewThreads")[0])
    checks_query = " ".join(" ".join(checks_cmd).split())
    assert re.search(r"\bstartedAt completedAt\b", checks_query)
    assert "checkSuite { status workflowRun { databaseId event workflow { databaseId } } }" in checks_query


def without(node, key):
    return {name: value for name, value in node.items() if name != key}


def with_suite(change):
    return [{**BUILD_PASSED, "checkSuite": change(BUILD_PASSED["checkSuite"])}]


def with_workflow_run(change):
    return with_suite(lambda suite: {**suite, "workflowRun": change(suite["workflowRun"])})


BROKEN_ANSWERS = {
    "no check list": {"data": {"node": {"statusCheckRollup": {"contexts": {"pageInfo": {"hasNextPage": False}}}}}},
    "check list of the wrong type": checks_answer("build"),
    "no rollup": {"data": {"node": {"statusCheckRollup": None}}},
    "check of an unknown type": [{**BUILD_PASSED, "__typename": "Other"}],
    "check run without a name": [without(BUILD_PASSED, "name")],
    "check run name of the wrong type": [{**BUILD_PASSED, "name": 5}],
    "check run without a status": [without(BUILD_PASSED, "status")],
    "check run status of the wrong type": [{**BUILD_PASSED, "status": 5}],
    "completed check run without a conclusion": [check_run("build", conclusion=None)],
    "commit status without a context": [without(commit_status("ci/legacy"), "context")],
    "commit status context of the wrong type": [{**commit_status("ci/legacy"), "context": 5}],
    "commit status without a state": [without(commit_status("ci/legacy"), "state")],
    "commit status state of the wrong type": [{**commit_status("ci/legacy"), "state": 5}],
    "errors body": {"errors": [{"message": "rate limited"}]},
    "check run without a start time": [without(BUILD_PASSED, "startedAt")],
    "check run start time of the wrong type": [{**BUILD_PASSED, "startedAt": 5}],
    "check run without an end time": [without(BUILD_PASSED, "completedAt")],
    "check run end time of the wrong type": [{**BUILD_PASSED, "completedAt": 5}],
    "check run without a check suite": [without(BUILD_PASSED, "checkSuite")],
    "check suite of the wrong type": [{**BUILD_PASSED, "checkSuite": 5}],
    "check suite without a status": with_suite(lambda suite: without(suite, "status")),
    "check suite status of the wrong type": with_suite(lambda suite: {**suite, "status": 5}),
    "check suite without a workflow run": with_suite(lambda suite: without(suite, "workflowRun")),
    "workflow run of the wrong type": with_workflow_run(lambda found: 5),
    "workflow run without an id": with_workflow_run(lambda found: without(found, "databaseId")),
    "workflow run id of the wrong type": with_workflow_run(lambda found: {**found, "databaseId": "1"}),
    "workflow run without an event": with_workflow_run(lambda found: without(found, "event")),
    "workflow run event of the wrong type": with_workflow_run(lambda found: {**found, "event": 5}),
    "workflow run without a workflow": with_workflow_run(lambda found: without(found, "workflow")),
    "workflow of the wrong type": with_workflow_run(lambda found: {**found, "workflow": 5}),
    "workflow without an id": with_workflow_run(lambda found: {**found, "workflow": {}}),
    "workflow id of the wrong type": with_workflow_run(lambda found: {**found, "workflow": {"databaseId": "1"}}),
}


@pytest.mark.parametrize("broken", list(BROKEN_ANSWERS.values()), ids=list(BROKEN_ANSWERS))
def test_a_bad_checks_answer_fails_only_that_pr(gh, repo, broken):
    gh.answer = search_answer(
        [
            pr_node(1, rollup="FAILURE", checks=broken),
            pr_node(2, rollup="FAILURE", checks=[TESSL_CANCELLED, BUILD_PASSED]),
        ]
    )

    prs, failures, drafts = github.list_mine(repo, ignoring([TESSL]), TOKEN)

    assert [(pr.url, pr.rollup) for pr in prs] == [(pr_url(WIDGETS, 2), "SUCCESS")]
    assert len(failures) == 1
    assert failures[0].startswith(pr_url(WIDGETS, 1) + ": ")
    assert failures[0].removeprefix(pr_url(WIDGETS, 1) + ": ").strip()
    assert drafts == []


def test_a_mistyped_commit_id_fails_that_pr_before_any_checks_lookup(gh, repo):
    bad = pr_node(1, rollup="FAILURE", checks=[TESSL_CANCELLED])
    bad["commits"]["nodes"][0]["commit"]["id"] = 5
    gh.answer = search_answer([bad, pr_node(2)])

    prs, failures, _ = github.list_mine(repo, ignoring([TESSL]), TOKEN)

    assert [pr.url for pr in prs] == [pr_url(WIDGETS, 2)]
    assert len(failures) == 1
    assert failures[0].startswith(pr_url(WIDGETS, 1) + ": ")
    assert gh.check_lookups() == []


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
    assert [call[-1] for call, _ in thread_calls] == [f"id=PR_{n}" for n in [*reviewed_on_head, *offered]]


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


AGED_CASES = {**THREAD_CASES, "bot author": (dict(author="renovate[bot]"), "bot")}


@pytest.mark.parametrize(
    ("case", "kwargs", "expected"),
    [(case, kwargs, expected) for case, (kwargs, expected) in AGED_CASES.items()],
    ids=AGED_CASES,
)
def test_a_review_inside_the_window_keeps_its_result_when_a_cutoff_is_set(gh, repo, case, kwargs, expected):
    gh.answer = search_answer([review_node(1, **kwargs)])

    reviews, failures = github.list_others(repo, Config(), TOKEN, CUTOFF)

    assert failures == []
    assert [(review.url, review.skip, review.held) for review in reviews] == [
        (pr_url(WIDGETS, 1), expected, case in HELD_CASES)
    ]


@pytest.mark.parametrize(("kwargs", "expected"), list(AGED_CASES.values()), ids=AGED_CASES)
def test_a_review_past_the_cutoff_is_skipped_as_old_before_any_other_reason_and_thread_call(gh, repo, kwargs, expected):
    gh.answer = search_answer([review_node(1, committed=STALE_DATE, **kwargs)])

    reviews, failures = github.list_others(repo, Config(review_max_age_days=7), TOKEN, cutoff=CUTOFF)

    assert failures == []
    why = expected if expected in ("draft", "bot") else "older than 7 days"
    assert [(review.url, review.sha, review.skip, review.held) for review in reviews] == [
        (pr_url(WIDGETS, 1), head_of(1), why, False)
    ]
    [(cmd, _)] = gh.graphql()
    assert "commits(last: 1) { nodes { commit { committedDate } } }" in " ".join(cmd)


def test_a_review_whose_newest_commit_is_exactly_at_the_cutoff_is_reviewed(gh, repo):
    gh.answer = search_answer([review_node(1, committed=CUTOFF.isoformat())])

    reviews, failures = github.list_others(repo, Config(), TOKEN, cutoff=CUTOFF)

    assert failures == []
    assert [(review.url, review.skip) for review in reviews] == [(pr_url(WIDGETS, 1), None)]


def test_a_review_without_a_cutoff_never_reads_the_commit_date(gh, repo):
    gh.answer = search_answer([{**review_node(1), "commits": "garbled"}, review_node(2, committed="not a date")])

    reviews, failures = github.list_others(repo, Config(), TOKEN, cutoff=None)

    assert failures == []
    assert [(review.url, review.skip) for review in reviews] == [(pr_url(WIDGETS, n), None) for n in (1, 2)]


def without_commit_date(node):
    node["commits"]["nodes"][0]["commit"].pop("committedDate")
    return node


BAD_COMMIT_DATES = {
    "no commits": lambda node: {**node, "commits": {"nodes": []}},
    "no commits field": lambda node: {key: value for key, value in node.items() if key != "commits"},
    "commit without a date": without_commit_date,
    "date null": lambda node: {**node, "commits": {"nodes": [{"commit": {"committedDate": None}}]}},
    "date not a string": lambda node: {**node, "commits": {"nodes": [{"commit": {"committedDate": 1765360800}}]}},
    "date without a timezone": lambda node: {
        **node,
        "commits": {"nodes": [{"commit": {"committedDate": "2026-12-10T10:00:00"}}]},
    },
    "date not a date": lambda node: {
        **node,
        "commits": {"nodes": [{"commit": {"committedDate": "last tuesday"}}]},
    },
}


@pytest.mark.parametrize("damage", BAD_COMMIT_DATES.values(), ids=list(BAD_COMMIT_DATES))
def test_a_review_whose_commit_date_cannot_be_read_fails_only_that_pr(gh, repo, damage):
    gh.answer = search_answer([damage(review_node(1)), review_node(2)])

    reviews, failures = github.list_others(repo, Config(), TOKEN, cutoff=CUTOFF)

    assert [(review.url, review.skip) for review in reviews] == [(pr_url(WIDGETS, 2), None)]
    assert len(failures) == 1
    assert failures[0].startswith(pr_url(WIDGETS, 1) + ": ")
    assert failures[0].removeprefix(pr_url(WIDGETS, 1) + ": ").strip()


def waiting_node(number, **kwargs):
    return harness.listable_node(number, WIDGETS, **kwargs)


@pytest.fixture
def h(tmp_path, monkeypatch):
    found = harness.Harness(tmp_path)
    monkeypatch.setattr(github, "run", found.fake.run)
    return found


def list_waiting(h, answer):
    h.add_repo(review_only=True, review_prs=answer)
    return github.list_waiting(h.repos[0], h.config(), TOKEN, harness.WAITING_CUTOFF)


WAITING_CASES = {
    "AC3 author, bot, draft, decision and age": (
        {
            "review required": dict(decision="REVIEW_REQUIRED"),
            "changes required": dict(decision="CHANGES_REQUESTED"),
            "29 days old": dict(committed=harness.AGED_29_DAYS),
            "30 days old to the second": dict(committed=harness.WAITING_CUTOFF.isoformat()),
        },
        {
            "31 days old": dict(committed=harness.AGED_31_DAYS),
            "draft": dict(draft=True),
            "bot account": dict(author=harness.Bot("dependabot")),
            "ignored login": dict(author="ci-bot"),
            "approved": dict(decision="APPROVED"),
        },
    ),
    "AC4 what I already did on it": (
        {
            "my review on an old head": dict(reviews=[(ACCOUNT, "COMMENTED", OLD_HEAD)]),
            "my approval on an old head": dict(reviews=[(ACCOUNT, "APPROVED", OLD_HEAD)]),
            "my comment before the newest commit": dict(comments=[(ACCOUNT, harness.BEFORE)]),
            "another's comment after the newest commit": dict(comments=[("rev-b", harness.AFTER)]),
            "my pending review": dict(reviews=[(ACCOUNT, "PENDING", head_of(1))]),
            "my dismissed approval": dict(reviews=[(ACCOUNT, "DISMISSED", head_of(1))]),
            "my comment at the newest commit date": dict(comments=[(ACCOUNT, HEAD_DATE)]),
        },
        {
            "my review on this head": dict(reviews=[(ACCOUNT, "COMMENTED", head_of(1))]),
            "my approval on this head": dict(reviews=[(ACCOUNT, "APPROVED", head_of(1))]),
            "my comment after the newest commit": dict(comments=[(ACCOUNT, harness.AFTER)]),
            "my comment under another casing": dict(comments=[(ACCOUNT.upper(), harness.AFTER)]),
            "my review under another casing": dict(reviews=[(ACCOUNT.upper(), "COMMENTED", head_of(1))]),
        },
    ),
    "AC5 another reviewer's changes requested": (
        {"requested on an old head": dict(reviews=[("rev-b", "CHANGES_REQUESTED", OLD_HEAD)])},
        {"requested on this head": dict(reviews=[("rev-b", "CHANGES_REQUESTED", head_of(1))])},
    ),
    "another reviewer's approval without a review decision": (
        {
            "dismissed": dict(reviews=[("rev-b", "DISMISSED", head_of(1))]),
            "pending": dict(reviews=[("rev-b", "PENDING", head_of(1))]),
            "withdrawn by requesting changes": dict(
                reviews=[("rev-b", "APPROVED", OLD_HEAD), ("rev-b", "CHANGES_REQUESTED", OLD_HEAD)]
            ),
            "review still required": dict(decision="REVIEW_REQUIRED", reviews=[("rev-b", "APPROVED", head_of(1))]),
            "dismissed after approving": dict(
                reviews=[("rev-b", "APPROVED", OLD_HEAD), ("rev-b", "DISMISSED", head_of(1))]
            ),
            "approved by a bot": dict(reviews=[(harness.Bot("helper"), "APPROVED", head_of(1))]),
        },
        {
            "approved on this head": dict(reviews=[("rev-b", "APPROVED", head_of(1))]),
            "approved on an old head": dict(reviews=[("rev-b", "APPROVED", OLD_HEAD)]),
            "approved and then commented": dict(
                reviews=[("rev-b", "APPROVED", head_of(1)), ("rev-b", "COMMENTED", head_of(1))]
            ),
            "approved with a pending draft after it": dict(
                reviews=[("rev-b", "APPROVED", head_of(1)), ("rev-b", "PENDING", head_of(1))]
            ),
        },
    ),
}


@pytest.mark.parametrize(("listed", "left_out"), list(WAITING_CASES.values()), ids=list(WAITING_CASES))
def test_list_waiting_lists_only_the_prs_that_wait_for_my_review(h, listed, left_out):
    cases = {**listed, **left_out}
    nodes = [{**waiting_node(1, title=name, **kwargs), "url": pr_url(WIDGETS, name)} for name, kwargs in cases.items()]

    found, failures = list_waiting(h, nodes)

    assert failures == []
    assert sorted((pr.url, pr.title, pr.author, pr.committed_at) for pr in found) == sorted(
        (pr_url(WIDGETS, name), name, "rev-a", datetime.fromisoformat(kwargs.get("committed", HEAD_DATE)))
        for name, kwargs in listed.items()
    )
    assert [(name, account) for name, account, _ in h.fake.review_graphql] == [(WIDGETS, ACCOUNT)]
    [(cmd, _)] = h.fake.calls
    for field in ("title", "reviewDecision", "comments", "createdAt"):
        assert re.search(rf"\b{field}\b", " ".join(cmd)), field
    assert h.fake.unexpected == []


TEAM = {"__typename": "Team"}
ASKS_ME = dict(requested=(ACCOUNT,))
ASKED_CASES = {
    "AC1 who the request names": {
        "me": (ASKS_ME, True),
        "me under another casing": (dict(requested=(ACCOUNT.upper(),)), True),
        "me after a team and another person": (dict(requested=(TEAM, "rev-b", ACCOUNT)), True),
        "another person": (dict(requested=("rev-b",)), False),
        "a team": (dict(requested=(TEAM,)), False),
        "a reviewer that cannot be read": (dict(requested=(None,)), False),
        "nobody": (dict(), False),
    },
    "AC2 whatever happened on it": {
        "31 days old": (dict(**ASKS_ME, committed=harness.AGED_31_DAYS), True),
        "approved": (dict(**ASKS_ME, decision="APPROVED"), True),
        "approved by another without a decision": (
            dict(**ASKS_ME, reviews=[("rev-b", "APPROVED", head_of(1))]),
            True,
        ),
        "changes requested by another on this head": (
            dict(**ASKS_ME, reviews=[("rev-b", "CHANGES_REQUESTED", head_of(1))]),
            True,
        ),
        "my review on this head": (dict(**ASKS_ME, reviews=[(ACCOUNT, "COMMENTED", head_of(1))]), True),
        "my approval on this head": (dict(**ASKS_ME, reviews=[(ACCOUNT, "APPROVED", head_of(1))]), True),
        "my comment after the newest commit": (dict(**ASKS_ME, comments=[(ACCOUNT, harness.AFTER)]), True),
        "more than 100 reviews": (dict(**ASKS_ME, more_reviews=True), True),
        "draft": (dict(**ASKS_ME, draft=True), None),
        "bot account": (dict(**ASKS_ME, author=harness.Bot("dependabot")), None),
        "ignored login": (dict(**ASKS_ME, author="ci-bot"), None),
        "31 days old, only a team asked": (dict(requested=(TEAM,), committed=harness.AGED_31_DAYS), None),
    },
}


@pytest.mark.parametrize("cases", list(ASKED_CASES.values()), ids=list(ASKED_CASES))
def test_list_waiting_marks_and_lists_the_prs_that_ask_for_my_review(h, cases):
    nodes = [
        {**waiting_node(1, title=name, **kwargs), "url": pr_url(WIDGETS, name)} for name, (kwargs, _) in cases.items()
    ]

    found, failures = list_waiting(h, nodes)

    assert failures == []
    assert {pr.title: getattr(pr, "asked", None) for pr in found} == {
        name: asked for name, (_, asked) in cases.items() if asked is not None
    }
    [(cmd, _)] = h.fake.calls
    assert (
        "reviewRequests(first: 100) { nodes { requestedReviewer { __typename ... on User { login } } } }"
        in " ".join(" ".join(cmd).split())
    )


def requests(*nodes):
    return lambda node: node.update(reviewRequests={"nodes": list(nodes)})


BAD_WAITING_NODES = {
    "no title": lambda node: node.pop("title"),
    "title not a string": lambda node: node.update(title=5),
    "no reviewDecision": lambda node: node.pop("reviewDecision"),
    "reviewDecision not a string": lambda node: node.update(reviewDecision=5),
    "no comments": lambda node: node.pop("comments"),
    "my comment without a date": lambda node: node["comments"]["nodes"][0].pop("createdAt"),
    "no reviews": lambda node: node.pop("reviews"),
    "commit without a date": lambda node: node["commits"]["nodes"][0]["commit"].pop("committedDate"),
    "author login not a string": lambda node: node.update(author={"login": 5, "__typename": "User"}),
    "no reviewRequests": lambda node: node.pop("reviewRequests"),
    "reviewRequests null": lambda node: node.update(reviewRequests=None),
    "review request nodes not a list": lambda node: node.update(reviewRequests={"nodes": {}}),
    "request without a reviewer": requests({}),
    "reviewer not an object": requests({"requestedReviewer": ACCOUNT}),
    "reviewer without a type": requests({"requestedReviewer": {"login": ACCOUNT}}),
    "requested user without a login": requests({"requestedReviewer": {"__typename": "User"}}),
    "requested login not a string": requests({"requestedReviewer": {"__typename": "User", "login": 5}}),
}


@pytest.mark.parametrize("damage", list(BAD_WAITING_NODES.values()), ids=list(BAD_WAITING_NODES))
def test_list_waiting_records_an_error_for_a_malformed_pr(h, damage):
    bad = waiting_node(1, comments=[(ACCOUNT, harness.BEFORE)])
    damage(bad)

    found, failures = list_waiting(h, [bad, waiting_node(2)])

    assert [pr.url for pr in found] == [pr_url(WIDGETS, 2)]
    assert len(failures) == 1
    assert failures[0].startswith(pr_url(WIDGETS, 1) + ": ")


@pytest.mark.parametrize(
    "answer",
    [
        {**search_answer([]), "errors": [{"message": "rate limited"}]},
        {"data": {}},
        {"data": {"search": {"pageInfo": {"hasNextPage": False}, "nodes": None}}},
    ],
    ids=["errors in a 200", "no data.search", "nodes not a list"],
)
def test_list_waiting_fails_the_whole_repo_on_a_malformed_answer(h, answer):
    with pytest.raises(Failed):
        list_waiting(h, answer)


def test_list_waiting_reads_the_newest_100_comments_of_a_pr_that_has_more(h):
    quiet = waiting_node(1, comments=[("rev-b", harness.AFTER)])
    answered = waiting_node(2, comments=[(ACCOUNT, harness.AFTER)])
    for node in (quiet, answered):
        node["comments"]["pageInfo"]["hasPreviousPage"] = True

    found, failures = list_waiting(h, [quiet, answered])

    assert failures == []
    assert [pr.url for pr in found] == [pr_url(WIDGETS, 1)]
    assert "comments(last: 100)" in " ".join(h.fake.calls[-1][0])


def test_the_review_launch_query_does_not_ask_for_what_only_the_list_reads(h):
    h.add_repo(review_only=True, review_prs=[])

    github.list_others(h.repos[0], h.config(), TOKEN)

    [(cmd, _)] = h.fake.calls
    for field in ("title", "reviewDecision", "comments"):
        assert not re.search(rf"\b{field}\b", " ".join(cmd)), field


def test_list_waiting_lists_nothing_without_an_error_for_an_empty_result(h):
    assert list_waiting(h, []) == ([], [])
