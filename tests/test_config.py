import subprocess
from pathlib import Path

import pytest

from pr_sweep import config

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
                path=checkout(root, "elsewhere", origins, "git@gitlab.com:acme/widgets.git")
            ),
            {"work"},
            "origin is not GitHub or Azure DevOps",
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
