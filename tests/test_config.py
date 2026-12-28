import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from pr_sweep import config, sweep
from pr_sweep.models import Pr

GITHUB_ORIGIN = "git@github.com:acme/widgets.git"
ADO_ORIGIN = "https://example-org@dev.azure.com/example-org/Shop/_git/storefront"


@pytest.fixture
def origins(monkeypatch):
    known: dict[str, str] = {}

    def fake_run(cmd, env=None, cwd=None, timeout=60):
        path = cmd[2]
        if path in known:
            return subprocess.CompletedProcess(cmd, 0, known[path] + "\n", "")
        return subprocess.CompletedProcess(cmd, 128, "", "fatal: No such remote 'origin'")

    monkeypatch.setattr(config, "run", fake_run)
    return known


def checkout(root: Path, name: str, origins: dict[str, str], origin: str | None = None) -> str:
    path = root / name
    (path / ".git").mkdir(parents=True)
    if origin is not None:
        origins[str(path)] = origin
    return str(path)


def item(path: str, repo: str = "acme/widgets", profile: str = "work") -> dict:
    return {"repo": repo, "path": path, "profile": profile, "gh_account": "me-dev", "sweep": True, "review": False}


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("git@github.com:acme/widgets.git", ("acme/widgets", {"host": "github"})),
        ("https://github.com/acme/widgets", ("acme/widgets", {"host": "github"})),
        (
            "git@ssh.dev.azure.com:v3/example-org/Shop/storefront",
            ("Shop/storefront", {"host": "ado", "org": "example-org", "project": "Shop", "repo": "storefront"}),
        ),
        (
            "https://example-org@dev.azure.com/example-org/Shop/_git/storefront",
            ("Shop/storefront", {"host": "ado", "org": "example-org", "project": "Shop", "repo": "storefront"}),
        ),
    ],
)
def test_parse_remote_reads_github_and_azure_devops_remotes(url, expected):
    assert config.parse_remote(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "git@gitlab.com:group/sub/repo.git",
        "https://gitlab.com/group/sub/repo.git",
        "https://oauth2:glpat-secret@GitLab.com/group/sub/repo.git",
        "https://user@gitlab.com/group/sub/repo",
        "ssh://git@gitlab.com:2222/group/sub/repo.git",
    ],
)
def test_parse_remote_reads_gitlab_remotes_with_nested_groups_dropping_port_and_credentials(url):
    assert config.parse_remote(url, ["gitlab.com"]) == (
        "group/sub/repo",
        {"host": "gitlab", "gitlab_host": "gitlab.com"},
    )


def test_parse_remote_matches_the_gitlab_host_case_insensitively_and_returns_it_lowercased():
    assert config.parse_remote("git@Git.Example.ORG:team/repo.git", ["git.example.org"]) == (
        "team/repo",
        {"host": "gitlab", "gitlab_host": "git.example.org"},
    )


def test_parse_remote_ignores_a_host_that_is_not_listed():
    assert config.parse_remote("git@git.example.org:team/repo.git", ["gitlab.com"]) is None
    assert config.parse_remote("git@gitlab.com:team/repo.git") is None


def test_settings_without_repos_report_no_repos_configured():
    cfg = config.load({})

    assert cfg.repos == []
    assert any("no repos configured" in line for line in cfg.lines)


@pytest.mark.parametrize(
    ("origin", "repo", "host", "name", "org_url", "project"),
    [
        (GITHUB_ORIGIN, "acme/widgets", "github", "acme/widgets", "", ""),
        (ADO_ORIGIN, "Shop/storefront", "ado", "Shop/storefront", "https://dev.azure.com/example-org", "Shop"),
    ],
)
def test_load_derives_remote_fields_and_expands_home(
    tmp_path, monkeypatch, origins, origin, repo, host, name, org_url, project
):
    monkeypatch.setenv("HOME", str(tmp_path))
    checkout(tmp_path, "src/code", origins, origin)
    settings = {
        "repos": [{**item("~/src/code", repo), "azure_config_dir": "~/.azure-x", "azure_extension_dir": "~/.azure-ext"}]
    }

    cfg = config.load(settings)

    assert cfg.lines == []
    assert [(r.host, r.name, r.org_url, r.project, r.path) for r in cfg.repos] == [
        (host, name, org_url, project, tmp_path / "src/code"),
    ]
    assert (cfg.repos[0].azure_config_dir, cfg.repos[0].azure_extension_dir) == (
        str(tmp_path / ".azure-x"),
        str(tmp_path / ".azure-ext"),
    )


@pytest.mark.parametrize(
    ("break_item", "partial", "reason"),
    [
        (lambda bad, _root, _origins: bad.pop("repo"), {"work"}, "missing repo"),
        (lambda bad, _root, _origins: bad.pop("path"), {"work"}, "missing path"),
        (lambda bad, _root, _origins: bad.pop("profile"), set(), "missing profile"),
        (lambda bad, root, _origins: bad.update(path=str(root / "absent")), {"work"}, "no git checkout"),
        (
            lambda bad, root, origins: bad.update(
                path=checkout(root, "elsewhere", origins, "git@git.example.org:acme/widgets.git")
            ),
            {"work"},
            "origin is not GitHub, Azure DevOps or a GitLab host",
        ),
        (
            lambda bad, root, origins: bad.update(
                path=checkout(root, "other", origins, "git@github.com:acme/gadgets.git")
            ),
            {"work"},
            "origin names acme/gadgets",
        ),
        (
            lambda bad, root, origins: (
                bad.pop("gh_account"),
                bad.update(path=checkout(root, "no-account", origins, "git@github.com:acme/other.git")),
            ),
            {"work"},
            "missing gh_account",
        ),
        (
            lambda bad, _root, _origins: bad.update(path="~no-such-user-pr-sweep/code"),
            {"work"},
            "~no-such-user-pr-sweep/code",
        ),
        (
            lambda bad, root, origins: bad.update(
                path=checkout(root, "az-home", origins, ADO_ORIGIN),
                repo="Shop/storefront",
                azure_config_dir="~no-such-user-pr-sweep/.azure",
            ),
            {"work"},
            "~no-such-user-pr-sweep/.azure",
        ),
    ],
)
def test_bad_repo_item_fails_alone_with_a_line_and_a_partial_profile(tmp_path, origins, break_item, partial, reason):
    good = item(checkout(tmp_path, "good", origins, GITHUB_ORIGIN), "acme/widgets", "home")
    bad = item("", "acme/other")
    break_item(bad, tmp_path, origins)

    cfg = config.load({"repos": [good, bad]})

    assert [r.repo for r in cfg.repos] == ["acme/widgets"]
    assert len(cfg.lines) == 1
    assert "repos[1]" in cfg.lines[0]
    assert reason in cfg.lines[0]
    assert cfg.partial_profiles == partial


@pytest.mark.parametrize(
    ("settings", "origin", "loads"),
    [
        ({}, "git@gitlab.com:group/sub/repo.git", True),
        ({}, "git@git.example.org:group/sub/repo.git", False),
        ({"gitlab_hosts": ["git.example.org"]}, "git@git.example.org:group/sub/repo.git", True),
        ({"gitlab_hosts": ["git.example.org"]}, "git@gitlab.com:group/sub/repo.git", False),
        ({"gitlab_hosts": "git.example.org"}, "git@gitlab.com:group/sub/repo.git", True),
        ({"gitlab_hosts": []}, "git@gitlab.com:group/sub/repo.git", False),
    ],
)
def test_a_remote_loads_as_gitlab_only_on_a_host_in_gitlab_hosts(tmp_path, origins, settings, origin, loads):
    path = checkout(tmp_path, "lab", origins, origin)

    cfg = config.load({**settings, "repos": [item(path, "group/sub/repo")]})

    if not loads:
        assert cfg.repos == []
        assert "origin is not GitHub, Azure DevOps or a GitLab host" in cfg.lines[0]
        return
    assert cfg.lines == []
    assert [(r.host, r.name, r.gitlab_host) for r in cfg.repos] == [
        ("gitlab", "group/sub/repo", origin.split("@")[1].split(":")[0])
    ]


def test_gitlab_hosts_defaults_to_gitlab_dot_com():
    assert config.load({}).gitlab_hosts == ["gitlab.com"]


def test_a_gitlab_origin_with_credentials_and_a_port_loads_with_the_bare_lowercase_host(tmp_path, origins):
    path = checkout(tmp_path, "lab", origins, "https://oauth2:glpat-secret@Git.Example.ORG:8443/group/sub/repo.git")

    cfg = config.load({"gitlab_hosts": ["git.example.org"], "repos": [item(path, "group/sub/repo")]})

    assert cfg.lines == []
    assert [(r.host, r.name, r.gitlab_host) for r in cfg.repos] == [("gitlab", "group/sub/repo", "git.example.org")]


@pytest.mark.parametrize(
    ("name", "host", "short"),
    [
        ("group/sub/repo", "gitlab", "repo"),
        ("acme/widgets", "github", "widgets"),
        ("Shop/storefront", "ado", "storefront"),
    ],
)
def test_the_short_name_is_the_last_path_segment_and_titles_use_it(name, host, short):
    repo = config.Repo(repo=name, path=Path("/x"), profile="work", host=host, name=name)

    assert config.short_name(repo) == short
    assert (
        sweep.title_of(repo, Pr("u", 7, None, "s", "b", datetime.now(UTC), [], [], None, "t", "MERGEABLE"))
        == f"pr-{short}-7"
    )
    assert sweep.review_title(repo) == f"review-{short}"


def test_an_azure_devops_item_needs_no_gh_account(tmp_path, origins):
    bare = item(checkout(tmp_path, "shop", origins, ADO_ORIGIN), "Shop/storefront")
    del bare["gh_account"]

    cfg = config.load({"repos": [bare]})

    assert cfg.lines == []
    assert [r.name for r in cfg.repos] == ["Shop/storefront"]


@pytest.mark.parametrize(("value", "expected"), [(0, 1), (-5, 1), (1440, 1440), (10**12, 1440), (7, 7)])
def test_frequency_is_held_to_the_manifest_bounds(value, expected):
    assert config.load({"frequency_minutes": value}).frequency_minutes == expected


def test_the_default_receive_prompt_lists_the_items():
    assert "{items}" in config.DEFAULT_RECEIVE_PROMPT


def test_dry_run_is_on_by_default():
    assert config.load({}).dry_run is True


@pytest.mark.parametrize(
    ("value", "expected"), [("", ""), ("  ", ""), (5, ""), (["x"], ""), ("  ./check.sh \n", "./check.sh")]
)
def test_gate_is_a_stripped_string_or_empty(value, expected):
    assert config.load({"gate": value}).gate == expected


def test_gate_is_empty_by_default():
    assert config.load({}).gate == ""


def source_item(path: str, name: str = "aws", profile: str = "default") -> dict:
    return {"name": name, "profile": profile, "path": path, "source": "follow-sweep --json"}


def test_follow_up_settings_default_to_hourly_dry_run_with_no_sources():
    cfg = config.load({})

    assert cfg.followups == []
    assert cfg.followup_lines == []
    assert cfg.followup_frequency_minutes == 60
    assert cfg.followup_dry_run is True
    assert cfg.followup_prompt


def test_valid_follow_up_sources_become_sources_with_the_path_expanded_and_an_empty_gate_by_default(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "work").mkdir()
    (tmp_path / "home").mkdir()
    gated = source_item("~/home", "personal", "home") | {"gate": "aws sts get-caller-identity"}

    cfg = config.load({"followups": [source_item("~/work"), gated]})

    assert cfg.followup_lines == []
    assert cfg.lines == ["no repos configured"]
    assert cfg.followups == [
        config.Source("aws", "default", tmp_path / "work", "follow-sweep --json", ""),
        config.Source("personal", "home", tmp_path / "home", "follow-sweep --json", "aws sts get-caller-identity"),
    ]


@pytest.mark.parametrize(
    ("break_item", "reason"),
    [
        (lambda bad, _root: bad.pop("name"), "name"),
        (lambda bad, _root: bad.pop("profile"), "profile"),
        (lambda bad, _root: bad.pop("path"), "path"),
        (lambda bad, _root: bad.pop("source"), "source"),
        (lambda bad, _root: bad.update(name="cih:prod"), "cih:prod"),
        (lambda bad, _root: bad.update(name="good"), "good"),
        (lambda bad, root: bad.update(path=str(root / "absent")), "absent"),
        (lambda bad, root: bad.update(path=str(root / "a-file")), "a-file"),
        (lambda bad, _root: bad.update(path="~no-such-user-pr-sweep/work"), "~no-such-user-pr-sweep/work"),
    ],
)
def test_bad_follow_up_item_fails_alone_with_a_line_on_the_follow_ups_pane_only(tmp_path, break_item, reason):
    (tmp_path / "good").mkdir()
    (tmp_path / "other").mkdir()
    (tmp_path / "a-file").write_text("not a directory")
    good = source_item(str(tmp_path / "good"), "good")
    bad = source_item(str(tmp_path / "other"), "bad")
    break_item(bad, tmp_path)

    cfg = config.load({"followups": [good, bad]})

    assert [source.name for source in cfg.followups] == ["good"]
    assert len(cfg.followup_lines) == 1
    assert "followups[1]" in cfg.followup_lines[0]
    assert reason in cfg.followup_lines[0]
    assert not any("followups" in line for line in cfg.lines)


def test_repos_errors_stay_in_lines_and_follow_up_errors_stay_in_follow_up_lines(tmp_path):
    bad_repo = item("", "acme/other")
    bad_repo.pop("repo")
    bad_source = source_item(str(tmp_path / "absent"))

    cfg = config.load({"repos": [bad_repo], "followups": [bad_source]})

    assert len(cfg.lines) == 1
    assert cfg.lines[0].startswith("repos[0]")
    assert len(cfg.followup_lines) == 1
    assert cfg.followup_lines[0].startswith("followups[0]")


@pytest.mark.parametrize(("value", "expected"), [(0, 1), (-5, 1), (1440, 1440), (10**12, 1440), (7, 7)])
def test_follow_up_frequency_is_held_to_the_manifest_bounds(value, expected):
    assert config.load({"followup_frequency_minutes": value}).followup_frequency_minutes == expected


def test_follow_up_prompt_and_dry_run_come_from_the_settings():
    cfg = config.load({"followup_prompt": "  Check {items} for {profile}  ", "followup_dry_run": False})

    assert cfg.followup_prompt == "Check {items} for {profile}"
    assert cfg.followup_dry_run is False


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({}, 3),
        ({"followup_resend_days": "5"}, 3),
        ({"followup_resend_days": 2.5}, 3),
        ({"followup_resend_days": True}, 3),
        ({"followup_resend_days": None}, 3),
        ({"followup_resend_days": 0}, 1),
        ({"followup_resend_days": -4}, 1),
        ({"followup_resend_days": 7}, 7),
        ({"followup_resend_days": 365}, 365),
        ({"followup_resend_days": 366}, 365),
        ({"followup_resend_days": 10**9}, 365),
    ],
    ids=["missing", "string", "float", "bool", "null", "zero", "negative", "valid", "max", "above-max", "huge"],
)
def test_follow_up_resend_days_is_an_int_from_one_to_365_and_falls_back_to_three(settings, expected):
    assert config.load(settings).followup_resend_days == expected
    assert config.Config().followup_resend_days == 3


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({}, 7),
        ({"review_max_age_days": "5"}, 7),
        ({"review_max_age_days": 2.5}, 7),
        ({"review_max_age_days": True}, 7),
        ({"review_max_age_days": None}, 7),
        ({"review_max_age_days": -4}, 0),
        ({"review_max_age_days": 0}, 0),
        ({"review_max_age_days": 14}, 14),
        ({"review_max_age_days": 365}, 365),
        ({"review_max_age_days": 366}, 365),
        ({"review_max_age_days": 10**9}, 365),
    ],
    ids=["missing", "string", "float", "bool", "null", "negative", "zero-is-off", "valid", "max", "above-max", "huge"],
)
def test_review_max_age_days_is_an_int_from_zero_to_365_and_falls_back_to_seven(settings, expected):
    assert config.load(settings).review_max_age_days == expected
    assert config.Config().review_max_age_days == 7


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({}, False),
        ({"followup_resend_when_closed": True}, True),
        ({"followup_resend_when_closed": False}, False),
        ({"followup_resend_when_closed": "true"}, False),
        ({"followup_resend_when_closed": 1}, False),
        ({"followup_resend_when_closed": None}, False),
    ],
    ids=["missing", "on", "off", "string", "int", "null"],
)
def test_follow_up_resend_when_closed_is_a_boolean_that_falls_back_to_off(settings, expected):
    assert config.load(settings).followup_resend_when_closed is expected
    assert config.Config().followup_resend_when_closed is False


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({}, []),
        ({"ignore_checks": "Tessl Verify"}, []),
        ({"ignore_checks": ["Tessl Verify", "  lint* ", "", "   ", 5, None, ["x"]]}, ["Tessl Verify", "lint*"]),
    ],
    ids=["missing", "not a list", "blank and non-string entries dropped"],
)
def test_ignore_checks_is_a_list_of_stripped_strings_empty_by_default(settings, expected):
    assert config.load(settings).ignore_checks == expected


def test_a_repo_item_keeps_its_worklog_project_which_is_empty_by_default(tmp_path, origins):
    path = checkout(tmp_path, "code", origins, GITHUB_ORIGIN)

    cfg = config.load({"repos": [{**item(path), "worklog_project": "Acme"}, item(path)]})

    assert [repo.worklog_project for repo in cfg.repos] == ["Acme", ""]


def test_a_repo_item_reads_review_requested_and_review_prompt_which_are_off_and_empty_by_default(tmp_path, origins):
    path = checkout(tmp_path, "code", origins, GITHUB_ORIGIN)
    given = {**item(path), "review_requested": True, "review_prompt": "  /review_aoe {url} \n"}
    mistyped = {**item(path), "review_requested": "true", "review_prompt": 5}

    cfg = config.load({"repos": [given, item(path), mistyped]})

    assert [(getattr(repo, "review_requested", None), getattr(repo, "review_prompt", None)) for repo in cfg.repos] == [
        (True, "/review_aoe {url}"),
        (False, ""),
        (False, ""),
    ]


@pytest.mark.parametrize(
    ("settings", "reported"),
    [({}, False), ({"paused_profiles": []}, False), ({"paused_profiles": "work"}, True)],
    ids=["not set", "empty", "not a list"],
)
def test_paused_profiles_that_is_unset_empty_or_not_a_list_pauses_nothing(settings, reported):
    cfg = config.load(settings)

    assert cfg.paused_profiles == []
    assert any("paused_profiles" in line for line in cfg.lines) is reported


def test_only_a_paused_name_that_no_repo_or_follow_up_source_uses_is_reported(tmp_path, origins):
    path = checkout(tmp_path, "code", origins, GITHUB_ORIGIN)
    (tmp_path / "work").mkdir()
    rejected = {"repo": "acme/gone", "profile": "gamma"}

    cfg = config.load(
        {
            "paused_profiles": ["alpha", "beta", "gamma", "ghost"],
            "repos": [item(path, profile="alpha"), rejected],
            "followups": [{**source_item(str(tmp_path / "work")), "profile": "beta"}],
        }
    )

    assert [line for line in cfg.lines if "paused_profiles" in line] == [
        "paused_profiles: no repo or follow-up source uses ghost"
    ]


@pytest.mark.parametrize("broken", ["repos", "followups"])
def test_no_paused_name_is_reported_as_unused_when_the_repos_or_the_follow_ups_cannot_be_read(broken):
    cfg = config.load({"paused_profiles": ["work"], broken: "work"})

    assert f"{broken} is not a list" in [*cfg.lines, *cfg.followup_lines]
    assert [line for line in cfg.lines if "paused_profiles" in line] == []


def test_a_paused_source_still_takes_its_name(tmp_path):
    (tmp_path / "work").mkdir()
    paused = {**source_item(str(tmp_path / "work")), "profile": "work"}

    cfg = config.load({"paused_profiles": ["work"], "followups": [paused, {**paused, "profile": "home"}]})

    assert cfg.followups == []
    assert any("is used twice" in line for line in cfg.followup_lines)
