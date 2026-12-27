import tomllib
from pathlib import Path

import pytest

from pr_sweep import config, worker

MANIFEST = tomllib.loads((Path(__file__).resolve().parent.parent / "aoe-plugin.toml").read_text())
SETTINGS = {setting["key"]: setting for setting in MANIFEST["settings"]}


def test_the_worker_reads_every_setting_the_manifest_declares():
    assert sorted(worker.SETTING_KEYS) == sorted(SETTINGS)


@pytest.mark.parametrize("key", [key for key in SETTINGS if key not in ("repos", "followups")])
def test_each_manifest_default_matches_the_config_default(key):
    assert SETTINGS[key]["default"] == getattr(config.Config(), key)


def test_dry_run_is_on_by_default_in_the_manifest():
    assert SETTINGS["dry_run"]["default"] is True


def test_the_frequency_bounds_match_the_manifest():
    assert (SETTINGS["frequency_minutes"]["min"], SETTINGS["frequency_minutes"]["max"]) == config.FREQUENCY_BOUNDS


def test_the_review_max_age_is_an_integer_defaulting_to_7_within_the_review_age_bounds():
    setting = SETTINGS["review_max_age_days"]
    assert setting["type"] == "integer"
    assert setting["default"] == 7
    assert (setting["min"], setting["max"]) == config.REVIEW_AGE_BOUNDS


def test_the_guide_settings_table_lists_the_review_max_age_with_its_default():
    guide = (Path(__file__).resolve().parent.parent / "docs" / "guide.md").read_text()
    rows = [line.split("|")[1:3] for line in guide.splitlines() if line.startswith("| `review_max_age_days`")]
    assert [(key.strip(), default.strip()) for key, default in rows] == [("`review_max_age_days`", "7")]


def test_the_merge_command_setting_says_url_is_replaced():
    merge = next(field for field in SETTINGS["repos"]["fields"] if field["key"] == "merge_command")
    assert "{url}" in merge["description"]


FOLLOWUP_KEYS = ("followups", "followup_frequency_minutes", "followup_prompt", "followup_dry_run")


def test_the_worker_reads_the_four_follow_up_settings():
    assert set(FOLLOWUP_KEYS) <= set(worker.SETTING_KEYS)


def test_the_manifest_declares_the_follow_up_sources_as_an_object_list():
    assert SETTINGS["followups"]["type"] == "object_list"
    fields = {field["key"]: field for field in SETTINGS["followups"]["fields"]}
    assert {key for key, field in fields.items() if field.get("required")} == {"name", "profile", "path", "source"}
    assert fields["gate"]["default"] == ""
    assert not fields["gate"].get("required")


def test_the_follow_up_frequency_is_an_integer_defaulting_to_60_within_the_same_bounds():
    setting = SETTINGS["followup_frequency_minutes"]
    assert setting["type"] == "integer"
    assert setting["default"] == 60
    assert (setting["min"], setting["max"]) == config.FREQUENCY_BOUNDS


def test_follow_up_dry_run_is_on_by_default_in_the_manifest():
    assert SETTINGS["followup_dry_run"]["default"] is True


def test_the_manifest_declares_the_follow_up_prompt_with_its_placeholders():
    setting = SETTINGS["followup_prompt"]
    assert setting["type"] == "string"
    assert "{profile}" in setting["description"]
    assert "{items}" in setting["description"]


def test_the_manifest_declares_the_followups_run_now_call_and_the_second_home_pane():
    calls = [call["name"] for call in MANIFEST["provider_calls"]]
    assert sorted(calls) == ["followups_run_now", "run_now"]
    home_panes = [entry["id"] for entry in MANIFEST["ui"] if entry["slot"] == "home-pane"]
    assert sorted(home_panes) == ["pr_sweep_followups_pane", "pr_sweep_pane"]


def test_the_manifest_declares_gitlab_hosts_as_a_string_list_defaulting_to_gitlab_dot_com():
    assert SETTINGS["gitlab_hosts"]["type"] == "string_list"
    assert SETTINGS["gitlab_hosts"]["default"] == ["gitlab.com"]
    assert "gitlab_hosts" in worker.SETTING_KEYS


def test_the_manifest_declares_follow_up_resend_when_closed_as_an_off_bool_the_worker_reads():
    assert SETTINGS["followup_resend_when_closed"]["type"] == "bool"
    assert SETTINGS["followup_resend_when_closed"]["default"] is False
    assert "followup_resend_when_closed" in worker.SETTING_KEYS


GUIDE = (Path(__file__).resolve().parent.parent / "docs" / "guide.md").read_text()


def test_the_guide_lists_follow_up_resend_when_closed_off_by_default_and_names_the_rule_in_what_is_sent():
    rows = [line for line in GUIDE.splitlines() if line.startswith("| `followup_resend_when_closed` |")]
    assert len(rows) == 1
    assert rows[0].split("|")[2].strip() == "off"
    section = GUIDE.split("### What is sent, and when")[1].split("\n## ")[0].split("\n### ")[0]
    assert "followup_resend_when_closed" in section


def test_the_guide_lists_ignore_checks_empty_by_default_and_for_github_only():
    rows = [line for line in GUIDE.splitlines() if line.startswith("| `ignore_checks` |")]
    assert len(rows) == 1
    assert rows[0].split("|")[2].strip() == "empty"
    assert "GitHub only" in rows[0]
    [paragraph] = [line for line in GUIDE.splitlines() if line.startswith("`ignore_checks` entries")]
    assert "`[` and `]` literal" in paragraph
    assert "more than 100 checks isn't filtered" in paragraph


def test_the_manifest_declares_worklog_project_as_an_optional_repo_string_empty_by_default():
    fields = {field["key"]: field for field in SETTINGS["repos"]["fields"]}
    assert "worklog_project" in fields
    assert (fields["worklog_project"]["type"], fields["worklog_project"]["default"]) == ("string", "")
    assert not fields["worklog_project"].get("required")


@pytest.mark.parametrize(
    ("key", "kind", "default"), [("review_requested", "bool", False), ("review_prompt", "string", "")]
)
def test_the_manifest_declares_the_review_request_repo_settings_off_by_default(key, kind, default):
    fields = {field["key"]: field for field in SETTINGS["repos"]["fields"]}
    assert key in fields
    assert (fields[key]["type"], fields[key]["default"]) == (kind, default)
    assert not fields[key].get("required")


def test_the_manifest_declares_paused_profiles_as_an_empty_string_list_the_worker_reads():
    assert "paused_profiles" in SETTINGS
    assert SETTINGS["paused_profiles"]["type"] == "string_list"
    assert SETTINGS["paused_profiles"]["default"] == []
    assert "paused_profiles" in worker.SETTING_KEYS
