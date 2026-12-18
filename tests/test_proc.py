import subprocess
import sys

from pr_sweep import proc


def test_a_command_that_runs_past_its_timeout_exits_124():
    result = proc.run([sys.executable, "-c", "import time; time.sleep(5)"], timeout=1)
    assert (result.returncode, result.stdout) == (124, "")
    assert "timed out after 1s" in result.stderr


def test_a_command_that_cannot_start_exits_127():
    result = proc.run(["/nonexistent/pr-sweep-tool"])
    assert result.returncode == 127
    assert "/nonexistent/pr-sweep-tool" in result.stderr


def test_children_get_no_stdin(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(proc.subprocess, "run", fake_run)
    proc.run(["true"])
    assert seen["stdin"] is subprocess.DEVNULL


def test_output_that_is_not_utf8_is_replaced_and_never_raises():
    result = proc.run(["sh", "-c", "printf '\\377'; printf '\\377' >&2"])
    assert result.returncode == 0
    assert result.stdout == "\ufffd"
    assert result.stderr == "\ufffd"


def test_a_command_runs_in_the_working_directory_it_is_given(tmp_path):
    result = proc.run([sys.executable, "-c", "import os; print(os.getcwd())"], cwd=tmp_path)
    assert result.stdout.strip() == str(tmp_path.resolve())
