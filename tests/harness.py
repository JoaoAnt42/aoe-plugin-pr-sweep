import itertools
import json
import os
import re
import traceback
from contextlib import ExitStack
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple
from unittest import mock
from urllib.parse import parse_qs, quote, unquote, urlsplit

from pr_sweep import config, followups, launcher, proc, sweep
from pr_sweep.config import Config, Repo
from pr_sweep.providers import ado, github, gitlab

GH = "/usr/bin/gh"
NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
HEAD_DATE = "2026-12-10T10:00:00Z"
BEFORE = "2026-12-10T09:00:00Z"
AFTER = "2026-12-10T11:00:00Z"
ACCOUNT = "me-dev"
WIDGETS = "acme/widgets"
READY_KEY = "ready:work"
OLD_HEAD = "ab" * 20
WAITING_CUTOFF = NOW - timedelta(days=30)
AGED_29_DAYS = (NOW - timedelta(days=29)).isoformat()
AGED_31_DAYS = (NOW - timedelta(days=31)).isoformat()
IGNORE_LOGINS = ["*[bot]", "ci-bot", "scan-*", "linkbot"]
RECEIVE_PROMPT = "Work through the feedback on {url} ({repo}).\n\nNew feedback since the last round:\n{items}"
REVIEW_PROMPT = "Review {url} in {repo}."

SHOP_ORG = "example-org"
SHOP_PROJECT = "Shop"
SHOP_REPO = "storefront"
SHOP_NAME = f"{SHOP_PROJECT}/{SHOP_REPO}"
SHOP_ORG_URL = "https://dev.azure.com/example-org"
LEDGER_ORG = "second-org"
LEDGER_PROJECT = "Back Office"
LEDGER_REPO = "ledger-api"
LEDGER_NAME = f"{LEDGER_PROJECT}/{LEDGER_REPO}"
LEDGER_ORG_URL = "https://dev.azure.com/second-org"
ME_SHOP = "me@shop.example"
ME_LEDGER = "me@ledger.example"

GITLAB_HOST = "gitlab.com"
GITLAB_FIXTURES = Path(__file__).parent / "fixtures" / "gitlab"
GITLAB_RECORDED = "https://gitlab.com/me-dev/pr-sweep-fixtures"
FORK_PROJECT_ID = 222
FORK_PATH = "rev-b/widgets"


class Bot(str):
    pass


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz)


class Strict(dict):
    def __missing__(self, key):
        raise AssertionError(f"no entry for {key!r}, have {sorted(self)}")


class Launch(NamedTuple):
    path: str
    title: str
    kickoff: Path
    profile: str
    prompt: str
    cmd: list


def pr_url(repo, number):
    return f"https://github.com/{repo}/pull/{number}"


def head_of(number):
    return f"{number % 100:02d}" * 20


def author_of(login):
    if not login:
        return None
    return {"login": str(login), "__typename": "Bot" if isinstance(login, Bot) else "User"}


def thread_lookup(authors):
    if authors is None:
        return None
    return {
        "comments": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [{"author": author_of(author)} for author in authors],
        }
    }


def thread_entry(thread):
    thread_id, resolved, *rest = thread
    return {"id": thread_id, "isResolved": resolved, "_lookup": thread_lookup(rest[0] if rest else ["rev-a"])}


def commit_id_of(repo, number):
    return f"C_{repo}#{number}"


def checks_answer(nodes, more=False):
    return {"data": {"node": {"statusCheckRollup": {"contexts": {"pageInfo": {"hasNextPage": more}, "nodes": nodes}}}}}


def check_run(
    name,
    status="COMPLETED",
    conclusion="SUCCESS",
    *,
    run=1,
    workflow=1,
    event="pull_request",
    started=HEAD_DATE,
    ended=HEAD_DATE,
    suite="COMPLETED",
):
    found = {"databaseId": run, "event": event, "workflow": {"databaseId": workflow}}
    return {
        "__typename": "CheckRun",
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "startedAt": started,
        "completedAt": ended,
        "checkSuite": {"status": suite, "workflowRun": None if run is None else found},
    }


def pr_node(
    number,
    repo=WIDGETS,
    *,
    draft=False,
    decision=None,
    branch=None,
    committed=HEAD_DATE,
    rollup=None,
    checks=None,
    threads=(),
    comments=(),
    reviews=(),
    title="Rename widget",
    mergeable="MERGEABLE",
    fork=None,
):
    return {
        "url": pr_url(repo, number),
        "number": number,
        "title": title,
        "mergeable": mergeable,
        "isDraft": draft,
        "reviewDecision": decision,
        "headRefOid": head_of(number),
        "headRefName": branch or f"feat/pr-{number}",
        "isCrossRepository": fork is not None,
        "headRepository": {"nameWithOwner": fork or repo},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "id": commit_id_of(repo, number),
                        "committedDate": committed,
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
            "nodes": [{"id": i, "author": author_of(a), "body": b, "createdAt": t} for i, a, b, t in comments],
        },
        "reviews": {
            "pageInfo": {"hasPreviousPage": False},
            "nodes": [
                {"id": i, "author": author_of(a), "state": s, "body": b, "createdAt": t} for i, a, s, b, t in reviews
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
    repo="acme/revs",
    *,
    draft=False,
    author="rev-a",
    reviews=(),
    fork=None,
    review_threads=(),
    more_threads=False,
    committed=HEAD_DATE,
    requested=(),
    more_reviews=False,
):
    return {
        "id": f"PR_{repo}#{number}",
        "url": pr_url(repo, number),
        "number": number,
        "isDraft": draft,
        "headRefOid": head_of(number),
        "headRefName": f"feat/pr-{number}",
        "isCrossRepository": fork is not None,
        "headRepository": {"nameWithOwner": fork or repo},
        "author": author_of(author),
        "commits": {"nodes": [{"commit": {"committedDate": committed}}]},
        "reviewThreads": {
            "pageInfo": {"hasNextPage": more_threads},
            "nodes": [review_thread(*found) for found in review_threads],
        },
        "reviews": {
            "pageInfo": {"hasPreviousPage": more_reviews},
            "nodes": [
                {"author": author_of(who), "state": state, "commit": None if oid is None else {"oid": oid}}
                for who, state, oid in reviews
            ],
        },
        "reviewRequests": {
            "nodes": [{"requestedReviewer": who if isinstance(who, dict) else author_of(who)} for who in requested]
        },
    }


def listable_node(number, repo="acme/revs", *, title="Rename widget", decision=None, comments=(), **kwargs):
    return {
        **review_node(number, repo, **kwargs),
        "title": title,
        "reviewDecision": decision,
        "comments": {
            "pageInfo": {"hasPreviousPage": False},
            "nodes": [{"author": author_of(who), "createdAt": created} for who, created in comments],
        },
    }


def iterations_answer(*dates):
    return {
        "count": len(dates),
        "value": [{"id": n, "createdDate": at, "updatedDate": at, "reason": "push"} for n, at in enumerate(dates, 1)],
    }


def ready_pr(number, repo=WIDGETS, **kwargs):
    return pr_node(number, repo, **{"decision": "APPROVED", "rollup": "SUCCESS", **kwargs})


def search_answer(nodes, more=False):
    return {"data": {"search": {"issueCount": len(nodes), "pageInfo": {"hasNextPage": more}, "nodes": list(nodes)}}}


def open_node(number, repo=WIDGETS, *, title="Rename widget", draft=False):
    return {"url": pr_url(repo, number), "title": title, "isDraft": draft, "repository": {"nameWithOwner": repo}}


def session(sid, title, state="live", profile="work", created="2026-12-14T08:00:00Z", path=None):
    found = {"id": sid, "title": title, "profile": profile, "state": state, "created_at": created}
    if path is not None:
        found["path"] = str(path)
    return found


def inbox_session(sid="s-inbox", profile="default", title="pr-sweep", **kwargs):
    return session(sid, title, profile=profile, **kwargs)


def asks(number, repo=WIDGETS):
    return pr_node(number, repo, threads=[(f"t{number}", False)])


def comment_on(number, text="please rename the widget"):
    return pr_node(number, comments=[(f"c-{number}", "rev-a", text, AFTER)])


def ids_of(node):
    ids = [item["id"] for item in node["reviewThreads"]["nodes"]] + [
        item["id"] for kind in ("comments", "reviews") for item in node[kind]["nodes"]
    ]
    if node["mergeable"] == "CONFLICTING":
        ids.append("conflict:" + node["headRefOid"])
    return ids


def done(code, out="", err=""):
    return SimpleNamespace(returncode=code, stdout=out, stderr=err)


def wt(path, branch):
    return f"{path}-worktrees/{branch.replace('/', '-')}"


def ado_url(org, project, repo, number):
    return f"https://dev.azure.com/{org}/{quote(project)}/_git/{repo}/pullrequest/{number}"


def shop_url(number):
    return ado_url(SHOP_ORG, SHOP_PROJECT, SHOP_REPO, number)


def ledger_url(number):
    return ado_url(LEDGER_ORG, LEDGER_PROJECT, LEDGER_REPO, number)


def ado_sha(number, generation=0):
    return f"{number:03x}{generation}" * 10


def person(unique, display=None):
    return {"uniqueName": unique, "displayName": display or unique}


def reviewer(unique, vote):
    return {**person(unique), "vote": vote}


def ado_pr(
    number,
    *,
    draft=False,
    title="Rename widget",
    branch=None,
    merge="succeeded",
    reviewers=(),
    generation=0,
    creator=ME_SHOP,
    fork=False,
    committed=HEAD_DATE,
):
    return {
        "_committed": committed,
        **({"forkSource": {"repository": {"name": f"fork-of-{SHOP_REPO}"}}} if fork else {}),
        "pullRequestId": number,
        "isDraft": draft,
        "title": title,
        "status": "active",
        "sourceRefName": f"refs/heads/{branch or f'feat/ado-{number}'}",
        "targetRefName": "refs/heads/main",
        "lastMergeSourceCommit": {"commitId": ado_sha(number, generation)},
        "mergeStatus": merge,
        "reviewers": list(reviewers),
        "createdBy": person(creator, "Me Dev"),
    }


def ado_review(number, **kwargs):
    return ado_pr(number, **{"creator": "dev-x@shop.example", **kwargs})


def ado_ready(number, **kwargs):
    return ado_pr(number, **{"reviewers": [reviewer("rev-a@shop.example", 10)], **kwargs})


def comment(cid, author, kind="text", content="please change this"):
    return {"id": cid, "commentType": kind, "author": author, "content": content}


def thread(tid, comments, status="active", deleted=False):
    return {"id": tid, "status": status, "isDeleted": deleted, "comments": list(comments)}


def threads_answer(*threads):
    return {"count": len(threads), "value": list(threads)}


def policy(kind, status, enabled=True, deleted=False, settings=None):
    return {
        "status": status,
        "configuration": {
            "isEnabled": enabled,
            "isDeleted": deleted,
            "type": {"displayName": kind},
            "settings": settings or {},
        },
    }


REV_A = person("rev-a@shop.example", "Rev A")
REV_B = person("rev-b@shop.example", "Rev B")
ME = person(ME_SHOP, "Me Dev")
BUILD_BOT = person("", "Storefront Build Service (example-org)")
BUILD_SERVICE = person("Build\\00000000-0000-0000-0000-000000000000", BUILD_BOT["displayName"])


def glab_url(path, number, host=GITLAB_HOST):
    return f"https://{host}/{path}/-/merge_requests/{number}"


def glab_fixture(name, host=GITLAB_HOST, path=WIDGETS):
    text = (GITLAB_FIXTURES / name).read_text().replace(GITLAB_RECORDED, f"https://{host}/{path}")
    return json.loads(text)


GLAB_NOTE_IDS = itertools.count(5000)


def glab_discussion(discussion_id, *logins, resolved=False):
    template = glab_fixture("discussions_1.json")[0]
    base = template["notes"][0]
    notes = [
        {**base, "id": next(GLAB_NOTE_IDS), "author": {**base["author"], "username": login}, "resolved": resolved}
        for login in logins
    ]
    return {**template, "id": discussion_id, "resolved": resolved, "notes": notes}


def glab_mr(
    number,
    path=WIDGETS,
    host=GITLAB_HOST,
    *,
    author=ACCOUNT,
    draft=False,
    title="Rename widget",
    branch=None,
    status="mergeable",
    pipeline="success",
    approvers=(),
    discussions=(),
    fork=None,
    gone=False,
    committed=HEAD_DATE,
):
    mr = glab_fixture("mr_2.json", host, path)
    sha = head_of(number)
    mr.update(
        iid=number,
        web_url=glab_url(path, number, host),
        sha=sha,
        source_branch=branch or f"feat/pr-{number}",
        title=title,
        draft=draft,
        detailed_merge_status=status,
        has_conflicts=False,
        author={**mr["author"], "username": author},
    )
    for key in ("head_pipeline", "pipeline"):
        mr[key] = None if pipeline is None else {**mr[key], "status": pipeline, "sha": sha}
    projects = {}
    if gone:
        mr["source_project_id"] = None
    elif fork:
        mr["source_project_id"] = FORK_PROJECT_ID
        projects[FORK_PROJECT_ID] = {**glab_fixture("project.json", host, path), "id": FORK_PROJECT_ID}
        projects[FORK_PROJECT_ID]["path_with_namespace"] = fork
    approvals = glab_fixture("approvals_2.json", host, path)
    template = approvals["approved_by"][0]
    approvals["approved_by"] = [{**template, "user": {**template["user"], "username": login}} for login in approvers]
    commit = {**glab_fixture("commit_1.json", host, path), "id": sha, "committed_date": committed}
    return {
        "mr": mr,
        "discussions": list(discussions),
        "approvals": approvals,
        "commit": commit,
        "projects": projects,
    }


def glab_review(number, path="acme/revs", host=GITLAB_HOST, **kwargs):
    return glab_mr(number, path, host, **{"author": "rev-a", **kwargs})


def glab_ready(number, path=WIDGETS, host=GITLAB_HOST, **kwargs):
    return glab_mr(number, path, host, **{"approvers": ["rev-a"], **kwargs})


def option(cmd, *names):
    for index, part in enumerate(cmd[:-1]):
        if part in names:
            return cmd[index + 1]
    return None


def flat(text):
    return " ".join(text.split())


def urls_in(text):
    return [line for line in text.splitlines() if "://" in line]


class Fake:
    def __init__(self, harness):
        self.h = harness
        self.calls = []
        self.tokens = {}
        self.search = {}
        self.review_search = {}
        self.review_graphql = []
        self.graphql = []
        self.open_search = {}
        self.open_graphql = []
        self.lookups = []
        self.check_lookups = []
        self.sessions = {}
        self.worktrees = {}
        self.add_rc = 0
        self.send_rc = 0
        self.fail_titles = set()
        self.fail_ids = set()
        self.list_result = None
        self.list_script = []
        self.fail_text = "boom-reason"
        self.kickoffs = Strict()
        self.kickoff_log = []
        self.launch_log = []
        self.state_at_launch = []
        self.captures = []
        self.capture_text = None
        self.capture_rc = 0
        self.statuses = {}
        self.show_results = {}
        self.shows = []
        self.unexpected = []
        self.gate_result = (0, "", "")
        self.gate_calls = []
        self.remotes = {}
        self.az_users = {"shop": ME_SHOP, "ledger": ME_LEDGER}
        self.az_prs = {}
        self.az_review_prs = {}
        self.az_policies = {}
        self.az_threads = {}
        self.az_iterations = {}
        self.az_calls = []
        self.glab_users = {}
        self.glab_mrs = {}
        self.glab_calls = []
        self.git_calls = []
        self.branch_state = {}
        self.branch_at = {}
        self.fetch_fail = {}
        self.add_fail = {}
        self.moved = []
        self.extra_remotes = {}
        self.remote_fail = {}
        self.missing_remote_refs = set()
        self.update_ref_fail = {}
        self.worktree_list_fail = {}
        self.az_user_fail = {}
        self.branch_remotes = {}
        self.fetch_filter = ""
        self.shell = {}
        self.shell_calls = []
        self.delivered = []
        self.list_fail = set()

    def titles(self):
        return {item["id"]: item["title"] for group in self.sessions.values() for item in group}

    def run(self, cmd, env=None, cwd=None, timeout=None):
        cmd = [str(part) for part in cmd]
        if cmd[0] == "git" and cmd[1] != "-C" and cwd is not None:
            cmd = ["git", "-C", str(cwd), *cmd[1:]]
        self.calls.append((cmd, env))
        if cmd[:2] == ["sh", "-c"] and cmd[2] not in self.shell:
            self.gate_calls.append((cmd, timeout))
            return done(*self.gate_result)
        if cmd[:4] == [GH, "auth", "token", "-u"] and len(cmd) == 5:
            token = self.tokens.get(cmd[4])
            return done(0, token + "\n") if token else done(1, "", "no token for " + cmd[4])
        joined = " ".join(cmd)
        if cmd[:3] == [GH, "api", "graphql"] and "node(id:" in joined and "statusCheckRollup" in joined:
            return self.checks_lookup(cmd)
        if cmd[:3] == [GH, "api", "graphql"] and "node(id:" in joined:
            return self.review_threads(cmd)
        if cmd[:3] == [GH, "api", "graphql"]:
            if "nodes(ids" in joined:
                return self.thread_lookup(joined, env)
            query = next((part.removeprefix("q=") for part in cmd if part.startswith("q=")), "")
            if everywhere := re.fullmatch(r"is:pr is:open author:(\S+)", query):
                return self.account_search(everywhere.group(1), env)
            asked = re.search(r"repo:([^\s\"\\]+) is:pr is:open (?:-author|user-review-requested):([^\s\"\\]+)", joined)
            if asked:
                self.review_graphql.append((asked.group(1), asked.group(2), env))
                answer = self.review_search.get(asked.group(1), search_answer([]))
                return done(0, answer if isinstance(answer, str) else json.dumps(answer))
            found = re.search(r"repo:([^\s\"\\]+) is:pr is:open author:([^\s\"\\]+)", joined)
            if found and found.group(1) in self.search:
                self.graphql.append((found.group(1), found.group(2), env))
                answer = self.search[found.group(1)]
                return done(0, answer if isinstance(answer, str) else json.dumps(answer))
        elif cmd[0] == "az":
            return self.az(cmd, env, timeout)
        elif cmd[0] == "glab":
            return self.glab(cmd, env, timeout)
        elif cmd[:2] == ["sh", "-c"] and len(cmd) == 3 and cmd[2] in self.shell:
            self.shell_calls.append((cmd[2], str(cwd), timeout))
            return done(*self.shell[cmd[2]])
        elif cmd[:5] == ["aoe", "list", "--json", "--all", "-p"] and len(cmd) == 6:
            if self.list_script:
                return done(*self.list_script.pop(0))
            if cmd[5] in self.list_fail:
                return done(1, "", self.fail_text)
            if self.list_result:
                return done(*self.list_result)
            return done(0, json.dumps([s for group in self.sessions.values() for s in group]))
        elif cmd[:4] == ["aoe", "session", "show", "--json"] and cmd[4] == "-p" and len(cmd) == 7:
            return self.show(cmd)
        elif cmd[:3] == ["aoe", "session", "capture"]:
            return self.capture(cmd)
        elif cmd[:3] == ["aoe", "send", "-p"] and len(cmd) == 7 and cmd[5] == "--":
            self.state_at_launch.append(self.h.launch_snapshot())
            rc = self.send_rc if not self.fail_ids or cmd[4] in self.fail_ids else 0
            self.delivered.append((self.titles().get(cmd[4], cmd[4]), cmd[-1]))
            return done(rc, self.fail_text if rc else "", self.fail_text if rc else "")
        elif cmd[:2] == ["aoe", "add"]:
            return self.add(cmd)
        elif cmd[:2] == ["git", "-C"] and len(cmd) > 3:
            return self.git(cmd, env)
        self.unexpected.append(cmd)
        return done(127, "", "unexpected command")

    def account_search(self, account, env):
        self.open_graphql.append((account, env))
        if (env or {}).get("GH_TOKEN") != self.tokens.get(account):
            return done(1, "", "HTTP 401: Bad credentials")
        answer = self.open_search.get(account, search_answer([]))
        if isinstance(answer, SimpleNamespace):
            return answer
        return done(0, answer if isinstance(answer, str) else json.dumps(answer))

    def checks_lookup(self, cmd):
        commit_id = next(part.removeprefix("id=") for part in cmd if part.startswith("id="))
        self.check_lookups.append(commit_id)
        [commit] = [
            node["commits"]["nodes"][0]["commit"]
            for answer in self.search.values()
            if isinstance(answer, dict)
            for node in answer["data"]["search"]["nodes"]
            if node["commits"]["nodes"][0]["commit"]["id"] == commit_id
        ]
        return done(0, json.dumps(commit["_checks"]))

    def review_threads(self, cmd):
        pr_id = next(part.removeprefix("id=") for part in cmd if part.startswith("id="))
        nodes = [
            node
            for answer in self.review_search.values()
            if isinstance(answer, dict)
            for node in answer["data"]["search"]["nodes"]
            if node.get("id") == pr_id
        ]
        [node] = nodes
        found = {"reviewThreads": node["reviewThreads"]} if "reviewThreads" in node else {}
        return done(0, json.dumps({"data": {"node": found}}))

    def thread_lookup(self, joined, env):
        known, bodies = {}, {}
        for answer in self.search.values():
            data = answer.get("data") if isinstance(answer, dict) else None
            found = data.get("search") if isinstance(data, dict) else None
            for node in found.get("nodes", []) if isinstance(found, dict) else []:
                for entry in node.get("reviewThreads", {}).get("nodes", []):
                    if isinstance(entry["id"], str):
                        known[entry["id"]] = entry["_lookup"]
                        if "_lookup_body" in node:
                            bodies[entry["id"]] = node["_lookup_body"]
        asked = sorted(
            (match.start(), thread_id)
            for thread_id in known
            for match in re.finditer(rf"(?<![\w:-]){re.escape(thread_id)}(?![\w:-])", joined)
        )
        ids = list(dict.fromkeys(thread_id for _, thread_id in asked))
        self.lookups.append((ids, env))
        for thread_id in ids:
            if thread_id in bodies:
                body = bodies[thread_id]
                return done(0, body if isinstance(body, str) else json.dumps(body))
        nodes = [None if known[i] is None else {"id": i, **known[i]} for i in ids]
        missing = [{"type": "NOT_FOUND", "path": ["nodes", at]} for at, node in enumerate(nodes) if node is None]
        if missing:
            return done(1, json.dumps({"data": {"nodes": nodes}, "errors": missing}), "gh: Could not resolve to a node")
        return done(0, json.dumps({"data": {"nodes": nodes}}))

    def add(self, cmd):
        path, profile, title, prompt = cmd[2], option(cmd, "-p"), option(cmd, "--title"), option(cmd, "--prompt")
        self.state_at_launch.append(self.h.launch_snapshot())
        named = re.match(r"Read (\S+?)(?: and execute it| \(the pr-sweep inbox\))", prompt or "")
        kickoff = Path(named.group(1)) if named else Path("/nonexistent")
        text = kickoff.read_text() if kickoff.is_file() else ""
        self.kickoffs[title] = text
        self.kickoff_log.append((title, text))
        self.delivered.append((title, text))
        self.launch_log.append(Launch(path, title, kickoff, profile, prompt, cmd))
        if self.add_rc and (not self.fail_titles or title in self.fail_titles):
            return done(self.add_rc, self.fail_text, self.fail_text)
        self.sessions.setdefault("created", []).append(session("new-" + title, title, profile=profile, path=path))
        return done(0, "")

    def show(self, cmd):
        self.shows.append(cmd)
        if cmd[6] in self.show_results:
            return self.show_results[cmd[6]]
        return done(0, json.dumps({"id": cmd[6], "status": self.statuses.get(cmd[6], "running")}))

    def capture(self, cmd):
        self.captures.append(cmd)
        shown = self.capture_text
        if isinstance(shown, dict):
            shown = shown.get(cmd[5], "")
        if shown is None:
            created = [s for s in self.sessions.get("created", []) if s["id"] == cmd[5]]
            logged = [launch for launch in self.launch_log if created and launch.title == created[0]["title"]]
            shown = f"Read {logged[-1].kickoff} and execute it" if logged else ""
        return done(self.capture_rc, "" if self.capture_rc else shown, "capture-boom" if self.capture_rc else "")

    def az(self, cmd, env, timeout):
        self.az_calls.append((cmd, env, timeout))
        text = " ".join(cmd)
        answer = None
        if cmd[:3] == ["az", "account", "show"]:
            who = "shop" if ".azure-shop" in (env or {}).get("AZURE_CONFIG_DIR", "") else "ledger"
            if who in self.az_user_fail:
                return self.az_user_fail[who]
            return done(0, self.az_users[who] + "\n")
        if cmd[:4] == ["az", "repos", "pr", "list"]:
            repo = option(cmd, "--repository", "-r")
            answer = self.az_prs.get(repo) if "--creator" in cmd else self.az_review_prs.get(repo, [])
        elif cmd[:5] == ["az", "repos", "pr", "policy", "list"]:
            answer = self.az_policies.get(int(option(cmd, "--id") or 0), [])
        elif cmd[:3] == ["az", "devops", "invoke"] and "pullRequestThreads" in text:
            found = re.search(r"pullRequestId=(\d+)", text)
            answer = self.az_threads.get(int(found.group(1)) if found else 0, threads_answer())
        elif cmd[:3] == ["az", "devops", "invoke"] and "pullRequestIterations" in text:
            found = re.search(r"pullRequestId=(\d+)", text)
            answer = self.az_iterations.get(int(found.group(1)) if found else 0)
        elif cmd[:3] == ["az", "devops", "invoke"] and option(cmd, "--resource") == "commits":
            commit_id = next(part.removeprefix("commitId=") for part in cmd if part.startswith("commitId="))
            listed = [*self.az_prs.values(), *self.az_review_prs.values()]
            dates = [
                node["_committed"]
                for nodes in listed
                if isinstance(nodes, list)
                for node in nodes
                if isinstance(node, dict)
                and "_committed" in node
                and node.get("lastMergeSourceCommit", {}).get("commitId") == commit_id
            ]
            answer = {"committer": {"date": dates[0]}} if dates else None
        if answer is None:
            self.unexpected.append(cmd)
            return done(127, "", "unexpected command")
        if isinstance(answer, SimpleNamespace):
            return answer
        return done(0, answer if isinstance(answer, str) else json.dumps(answer))

    def glab(self, cmd, env, timeout):
        self.glab_calls.append((cmd, env, timeout))
        answer = self.glab_answer(cmd) if cmd[:3] == ["glab", "api", "--hostname"] and len(cmd) == 5 else None
        if answer is None:
            self.unexpected.append(cmd)
            return done(127, "", "unexpected command")
        if isinstance(answer, SimpleNamespace):
            return answer
        return done(0, answer if isinstance(answer, str) else json.dumps(answer))

    def glab_answer(self, cmd):
        host = cmd[3]
        parts = urlsplit(cmd[4].lstrip("/"))
        path, query = unquote(parts.path), parse_qs(parts.query)
        if path == "user":
            login = self.glab_users.get(host)
            if login is None:
                return done(1, "", "glab: 401 Unauthorized")
            return {**glab_fixture("user.json", host), "username": login}
        project = re.fullmatch(r"projects/(\d+)", path)
        if project:
            for (found_host, _), lists in self.glab_mrs.items():
                for entry in lists["mine"] + lists["others"]:
                    if found_host == host and int(project[1]) in entry["projects"]:
                        return entry["projects"][int(project[1])]
            return None
        route = re.fullmatch(
            r"projects/(.+?)/(?:merge_requests(?:/(\d+)(?:/(discussions|approvals))?)?|repository/commits/(\w+))", path
        )
        lists = self.glab_mrs.get((host, route[1])) if route else None
        if lists is None:
            return None
        if route[2] is None and not route[4]:
            listing = lists["mine" if "author_username" in query else "others"]
            if isinstance(listing, dict):
                return listing
            return [
                {key: value for key, value in entry["mr"].items() if key not in ("head_pipeline", "pipeline")}
                for entry in listing
            ]
        entries = lists["mine"] + lists["others"]
        if route[4]:
            return next((entry["commit"] for entry in entries if entry["mr"]["sha"] == route[4]), None)
        entry = next((entry for entry in entries if entry["mr"]["iid"] == int(route[2])), None)
        if entry is None:
            return None
        if route[3] == "discussions":
            if query.get("per_page") != ["100"] or len(query.get("page", [])) != 1 or not query["page"][0].isdigit():
                return None
            page = int(query["page"][0])
            return entry["discussions"][(page - 1) * 100 : page * 100]
        return entry[route[3] or "mr"]

    def sha_of(self, ref):
        ref = re.sub(r"\^\{[a-z]*\}$", "", ref)
        if re.fullmatch(r"[0-9a-f]{40}", ref):
            return ref
        if ref == "HEAD":
            return "0" * 40
        names = "|".join(re.escape(name) for name in {"origin", *(n for r in self.extra_remotes.values() for n in r)})
        remote = re.match(rf"(?:refs/remotes/|remotes/)?({names})/(.+)", ref)
        if remote:
            if remote.group(1) == "origin" and remote.group(2) in self.missing_remote_refs:
                return None
            return "2" * 40 if remote.group(1) == "origin" else "6" * 40
        branch = re.sub(r"^(refs/)?heads/", "", ref)
        state = self.branch_state.get(branch, "none")
        return {"none": None, "equal": "2" * 40, "behind": "1" * 40, "diverged": "4" * 40}[state]

    @staticmethod
    def ancestor(first, second):
        return first == second or (first == "1" * 40 and second in ("2" * 40, "6" * 40))

    def branch_in(self, rest, repo):
        for part in rest:
            found = re.match(r"(?:refs/remotes/)?origin/(.+)", part) or re.match(r"refs/heads/(.+)", part)
            if found:
                return found.group(1)
        return self.branch_at.get(repo)

    def move(self, branch):
        state = self.branch_state.get(branch, "none")
        if state == "diverged":
            return done(128, "", "fatal: Not possible to fast-forward, aborting.")
        if state == "behind":
            self.branch_state[branch] = "equal"
        self.moved.append(branch)
        return done(0)

    def git(self, cmd, env):
        repo, rest = cmd[2], cmd[3:]
        self.git_calls.append((cmd, env))
        verb = rest[0]
        main = f"worktree {repo}\nHEAD {'0' * 40}\nbranch refs/heads/master\n\n"
        if rest == ["worktree", "list", "--porcelain"]:
            if repo in self.worktree_list_fail:
                return done(1, "", self.worktree_list_fail[repo])
            return done(0, self.worktrees.get(repo, main))
        if rest == ["remote", "get-url", "origin"]:
            remote = self.remotes.get(repo)
            return done(0, remote + "\n") if remote else done(2, "", "error: No such remote 'origin'")
        if verb == "remote" and repo in self.remote_fail:
            return done(1, "", self.remote_fail[repo])
        if verb == "remote":
            urls = {
                name: url
                for name, url in {"origin": self.remotes.get(repo), **self.extra_remotes.get(repo, {})}.items()
                if url
            }
            if rest[1:] in (["-v"], ["--verbose"]):
                return done(
                    0, "".join(f"{n}\t{u} (fetch){self.fetch_filter}\n{n}\t{u} (push)\n" for n, u in urls.items())
                )
            if rest[1:] == []:
                return done(0, "".join(f"{n}\n" for n in urls))
            if rest[1:2] == ["get-url"] and len(rest) == 3:
                if rest[2] in urls:
                    return done(0, urls[rest[2]] + "\n")
                return done(2, "", f"error: No such remote '{rest[2]}'")
        if verb == "config" and len(rest) == 3 and rest[1] == "--get":
            tracked = re.fullmatch(r"branch\.(.+)\.remote", rest[2])
            if tracked:
                remote = self.branch_remotes.get(tracked.group(1))
                return done(0, remote + "\n") if remote else done(1)
            found = re.fullmatch(r"remote\.(.+)\.url", rest[2])
            urls = {"origin": self.remotes.get(repo), **self.extra_remotes.get(repo, {})}
            if found and urls.get(found.group(1)):
                return done(0, urls[found.group(1)] + "\n")
            return done(1)
        if verb == "fetch":
            target = rest[-1]
            branch = target.split(":")[0].lstrip("+")
            if branch in self.fetch_fail:
                return done(1, "", self.fetch_fail[branch])
            dest = target.split(":", 1)[1].lstrip("+") if ":" in target else ""
            return self.move(branch) if dest and not dest.startswith(("refs/remotes", "remotes")) else done(0)
        if rest[:2] == ["worktree", "add"]:
            args = rest[2:]
            made = None
            for flag in ("-b", "-B"):
                if flag in args:
                    made = args[args.index(flag) + 1]
                    del args[args.index(flag) : args.index(flag) + 2]
            names = [part for part in args if not part.startswith("-")]
            path = names[0]
            branch = made or names[1]
            if branch in self.add_fail:
                return done(128, "", self.add_fail[branch])
            Path(path).mkdir(parents=True, exist_ok=True)
            self.worktrees[repo] = self.worktrees.get(repo, main) + (
                f"worktree {path}\nHEAD {'0' * 40}\nbranch refs/heads/{branch}\n\n"
            )
            self.branch_at[path] = branch
            if self.branch_state.get(branch, "none") == "none":
                self.branch_state[branch] = "equal"
            return done(0)
        refs = [part for part in rest[1:] if not part.startswith("-")]
        if verb in ("rev-parse", "show-ref"):
            sha = self.sha_of(refs[-1]) if refs else "0" * 40
            return done(0, sha + "\n") if sha else done(1, "", "fatal: Needed a single revision")
        if verb == "merge-base":
            first, second = self.sha_of(refs[-2]), self.sha_of(refs[-1])
            if "--is-ancestor" in rest:
                return done(0 if self.ancestor(first, second) else 1)
            if self.ancestor(first, second):
                return done(0, first + "\n")
            return done(0, second + "\n") if self.ancestor(second, first) else done(0, "3" * 40 + "\n")
        if verb == "rev-list":
            ends = re.split(r"\.{2,3}", refs[-1])
            first, second = self.sha_of(ends[0]), self.sha_of(ends[1])
            left = 0 if self.ancestor(first, second) else 1
            right = 0 if self.ancestor(second, first) else 1
            return done(0, f"{left}\t{right}\n" if "--left-right" in rest else f"{right}\n")
        if verb == "branch" and ("--list" in rest or "--show-current" in rest):
            return done(0, "")
        if verb in ("merge", "reset", "update-ref", "pull", "branch", "checkout", "switch"):
            branch = self.branch_in(rest, repo)
            if verb == "update-ref" and branch in self.update_ref_fail:
                return done(128, "", self.update_ref_fail[branch])
            return self.move(branch) if branch else done(0)
        if verb in ("status", "log", "config", "symbolic-ref", "cat-file", "for-each-ref", "diff"):
            return done(0, "")
        self.unexpected.append(cmd)
        return done(127, "", "unexpected command")


class Harness:
    def __init__(self, root):
        self.tmp = Path(root)
        self.state_dir = self.tmp / "state"
        self.state = self.state_dir / "state.json"
        self.kickoffs = self.tmp / "state" / "kickoffs"
        self.checkouts = self.tmp / "checkouts"
        self.checkouts.mkdir(parents=True)
        self.az_dir = self.tmp / ".azure-shop"
        self.az_extensions = self.tmp / ".azure" / "cliextensions"
        self.repos = []
        self.fake = Fake(self)
        self.inbox_mode = "overall"
        self.inbox_profile = "default"
        self.gate = ""
        self.config_lines = []
        self.rejected = []
        self.partial_profiles = set()
        self.paused_profiles = []
        self.extra = {
            "receive_prompt": RECEIVE_PROMPT,
            "review_prompt": REVIEW_PROMPT,
            "ignore_logins": list(IGNORE_LOGINS),
        }
        self.result = None
        self.lines = []
        self.out = ""

    def config(self, dry_run=False):
        return Config(
            repos=list(self.repos),
            lines=list(self.config_lines),
            rejected=list(self.rejected),
            partial_profiles=set(self.partial_profiles),
            paused_profiles=list(self.paused_profiles),
            dry_run=dry_run,
            inbox_mode=self.inbox_mode,
            inbox_profile=self.inbox_profile,
            gh_path=GH,
            gate=self.gate,
            **self.extra,
        )

    def checkout(self, where, remote):
        where.mkdir(parents=True)
        (where / ".git").mkdir()
        self.fake.remotes[str(where)] = remote
        return where

    def add_repo(
        self,
        name=WIDGETS,
        account=ACCOUNT,
        profile="work",
        prs=(),
        where=None,
        review_prs=None,
        review_only=False,
        merge_command="",
    ):
        path = where or self.checkouts / name.split("/")[1]
        self.checkout(path, f"git@github.com:{name}.git")
        self.repos.append(
            Repo(
                repo=name,
                path=path,
                profile=profile,
                gh_account=account,
                sweep=not review_only,
                review=review_only or review_prs is not None,
                merge_command=merge_command,
                host="github",
                name=name,
            )
        )
        self.fake.tokens[account] = f"tok-{account}"
        self.fake.search[name] = search_answer(prs)
        if review_prs is not None:
            self.fake.review_search[name] = (
                review_prs if isinstance(review_prs, (str, dict)) else search_answer(review_prs)
            )
        return path

    def add_ado(
        self,
        org,
        project,
        repo,
        prs=(),
        profile="work",
        account=ACCOUNT,
        review_prs=None,
        review_only=False,
        azure=False,
        merge_command="",
    ):
        path = self.checkout(self.checkouts / repo, f"git@ssh.dev.azure.com:v3/{org}/{quote(project)}/{repo}")
        name = f"{project}/{repo}"
        self.repos.append(
            Repo(
                repo=name,
                path=path,
                profile=profile,
                gh_account=account,
                sweep=not review_only,
                review=review_only or review_prs is not None,
                merge_command=merge_command,
                azure_config_dir=str(self.az_dir) if azure else "",
                azure_extension_dir=str(self.az_extensions) if azure else "",
                host="ado",
                name=name,
                org_url=f"https://dev.azure.com/{quote(org)}",
                project=project,
            )
        )
        self.fake.az_prs[repo] = list(prs)
        if review_prs is not None:
            self.fake.az_review_prs[repo] = review_prs if isinstance(review_prs, (str, dict)) else list(review_prs)
        return path

    def add_shop(self, prs=(), **kwargs):
        return self.add_ado(SHOP_ORG, SHOP_PROJECT, SHOP_REPO, prs, **{"azure": True, **kwargs})

    def add_ledger(self, prs=(), **kwargs):
        return self.add_ado(LEDGER_ORG, LEDGER_PROJECT, LEDGER_REPO, prs, **kwargs)

    def add_gitlab(
        self,
        name=WIDGETS,
        host=GITLAB_HOST,
        prs=(),
        profile="work",
        user=ACCOUNT,
        review_prs=None,
        review_only=False,
        merge_command="",
    ):
        path = self.checkout(self.checkouts / name.rsplit("/", 1)[1], f"git@{host}:{name}.git")
        self.repos.append(
            Repo(
                repo=name,
                path=path,
                profile=profile,
                sweep=not review_only,
                review=review_only or review_prs is not None,
                merge_command=merge_command,
                host="gitlab",
                name=name,
                gitlab_host=host,
            )
        )
        self.fake.glab_users[host] = user
        self.fake.glab_mrs[(host, name)] = {"mine": list(prs), "others": list(review_prs or [])}
        return path

    def write_state(self, data):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state.write_text(data if isinstance(data, str) else json.dumps(data))

    def snapshot(self):
        return Strict(json.loads(self.state.read_text())) if self.state.exists() else Strict()

    def launch_snapshot(self):
        try:
            return self.snapshot() if self.state.exists() else None
        except ValueError:
            return None

    def state_text(self):
        return self.state.read_text() if self.state.exists() else ""

    def run(self, dry=False, stop=lambda: False):
        cfg = self.config(dry_run=dry)
        with ExitStack() as stack:
            for module in (config, github, ado, gitlab, launcher, sweep):
                stack.enter_context(mock.patch.object(module, "run", self.fake.run, create=True))
            stack.enter_context(mock.patch.object(sweep, "datetime", Clock, create=True))
            stack.enter_context(mock.patch("time.sleep"))
            stack.enter_context(mock.patch.dict(os.environ))
            os.environ.pop("AZURE_CONFIG_DIR", None)
            os.environ.pop("AZURE_EXTENSION_DIR", None)
            try:
                self.result = sweep.run_once(cfg, self.state_dir, stop)
            except Exception:
                raise AssertionError(traceback.format_exc()) from None
        self.lines = list(self.result.lines)
        self.out = "\n".join(self.lines)
        assert self.merges() == []
        assert self.fake.unexpected == []
        return 1 if self.result.failures else 0

    def commands(self, match):
        return [cmd for cmd, _ in self.fake.calls if match(cmd)]

    @staticmethod
    def is_inbox(title):
        return title == "pr-sweep" or title.startswith("pr-sweep-")

    def adds(self):
        return [launch for launch in self.fake.launch_log if not self.is_inbox(launch.title)]

    def inbox_adds(self, title=None):
        return [
            launch for launch in self.fake.launch_log if self.is_inbox(launch.title) and title in (None, launch.title)
        ]

    def sends(self):
        titles = self.fake.titles()
        return self.commands(lambda cmd: cmd[:2] == ["aoe", "send"] and not self.is_inbox(titles.get(cmd[4], "")))

    def inbox_sends(self, title=None):
        titles = self.fake.titles()
        return self.commands(
            lambda cmd: (
                cmd[:2] == ["aoe", "send"]
                and self.is_inbox(titles.get(cmd[4], ""))
                and title in (None, titles.get(cmd[4]))
            )
        )

    def inbox(self, profile=None):
        title = "pr-sweep" if profile is None else f"pr-sweep-{profile}"
        titles = self.fake.titles()
        parts = [text for name, text in self.fake.kickoff_log if name == title]
        parts += [cmd[-1] for cmd in self.commands(lambda c: c[:2] == ["aoe", "send"] and titles.get(c[4]) == title)]
        return "\n".join(parts)

    def inbox_deliveries(self, title=None):
        return len(self.inbox_adds(title)) + len(self.inbox_sends(title))

    def merges(self):
        return self.commands(
            lambda cmd: (
                (cmd[0] in (GH, "gh", "glab") and "merge" in cmd[1:3]) or cmd[:4] == ["az", "repos", "pr", "update"]
            )
        )

    def launches(self):
        return self.adds() + self.sends()

    def all_launches(self):
        return self.commands(lambda cmd: cmd[:2] in (["aoe", "add"], ["aoe", "send"]))

    def route_lines(self, url):
        return [line for line in self.lines if line.startswith(url + " ")]

    def failure_lines(self, url):
        return [
            line
            for line in self.route_lines(url)
            if not line.split(" ", 1)[1].startswith(("receive", "send to", "wait:", "ready", "would"))
        ]

    def lines_with(self, text):
        return [line for line in self.lines if text in line]

    def git_commands(self, *prefix):
        return [cmd for cmd, _ in self.fake.git_calls if cmd[3 : 3 + len(prefix)] == list(prefix)]

    def worktree_with(self, path, branch):
        existing = self.tmp / f"wt-{branch.replace('/', '-')}"
        existing.mkdir(exist_ok=True)
        self.fake.worktrees[str(path)] = (
            f"worktree {path}\nHEAD {'0' * 40}\nbranch refs/heads/master\n\n"
            f"worktree {existing}\nHEAD {'0' * 40}\nbranch refs/heads/{branch}\n\n"
        )
        return existing


class FollowHarness(Harness):
    def __init__(self, root):
        super().__init__(root)
        self.followups_file = self.state_dir / "followups.json"
        self.sources = []
        self.follow_lines = []
        self.follow_extra = {}
        self.follow_dry_run = False
        self.sweep_dry_run = False

    def add_source(self, name, items=(), *, profile="work", gate="", rc=0, out=None, err="", where=None):
        path = where or self.checkouts / name
        path.mkdir(parents=True, exist_ok=True)
        command = f"{name}-source"
        self.sources.append(config.Source(name, profile, path, command, gate))
        self.fake.shell[command] = (rc, json.dumps(list(items)) if out is None else out, err)
        if gate.strip():
            self.fake.shell[gate] = (0, "", "")
        return path

    def set_output(self, name, items=(), *, rc=0, out=None, err=""):
        self.fake.shell[f"{name}-source"] = (rc, json.dumps(list(items)) if out is None else out, err)

    def follow_config(self):
        cfg = Config(
            followups=list(self.sources),
            followup_lines=list(self.follow_lines),
            followup_dry_run=self.follow_dry_run,
            dry_run=self.sweep_dry_run,
            **self.follow_extra,
        )
        if self.paused_profiles:
            loaded = config.load(
                {
                    "paused_profiles": list(self.paused_profiles),
                    "followups": [{**asdict(source), "path": str(source.path)} for source in self.sources],
                }
            )
            cfg.followups = loaded.followups
            cfg.followup_lines = [*self.follow_lines, *loaded.followup_lines]
        return cfg

    def run_followups(self, stop=None):
        cfg = self.follow_config()
        with ExitStack() as stack:
            for module in (proc, config, launcher, followups):
                stack.enter_context(mock.patch.object(module, "run", self.fake.run, create=True))
            stack.enter_context(mock.patch("time.sleep"))
            try:
                self.result = followups.run_once(cfg, self.state_dir, stop or (lambda: False))
            except Exception:
                raise AssertionError(traceback.format_exc()) from None
        self.lines = list(self.result.lines)
        self.out = "\n".join(self.lines)
        assert self.fake.unexpected == []
        return 1 if self.result.failures else 0

    def write_followups(self, data):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.followups_file.write_text(data if isinstance(data, str) else json.dumps(data))

    def sent_state(self):
        return json.loads(self.followups_file.read_text())

    def texts(self, title):
        return [text for name, text in self.fake.delivered if name == title]
