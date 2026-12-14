"""The code health report lists only what a change makes worse.

scripts/code_health.py compares a pull request with its base. Code that only
moves must not be reported; a new complex function, a function made more
complex, and new dead code must be. A baseline run that fails must stop the
report rather than read as "no findings", which would report every existing
finding as new.
"""

import importlib.util
import os
import subprocess
import sys

import pytest

SCRIPT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "scripts",
    "code_health.py",
)


@pytest.fixture(scope="module")
def ch():
    spec = importlib.util.spec_from_file_location("code_health", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["code_health"] = mod
    spec.loader.exec_module(mod)
    return mod


def _f(ch, name, cc, line=1, file="pkg/a.py"):
    return {f"{file}::{name}": ch.Func(file, name, line, cc)}


def test_a_function_that_only_moves_is_not_reported(ch):
    base = _f(ch, "open", 40, line=10)
    head = _f(ch, "open", 40, line=900)
    assert ch.worse_functions(base, head, 20) == []


def test_a_new_function_over_the_threshold_is_reported(ch):
    head = {**_f(ch, "small", 5), **_f(ch, "big", 25)}
    worse = ch.worse_functions({}, head, 20)
    assert [(f.name, before) for f, before in worse] == [("big", None)]


def test_a_function_made_more_complex_is_reported_with_its_old_figure(ch):
    worse = ch.worse_functions(_f(ch, "open", 30), _f(ch, "open", 33), 20)
    assert [(f.complexity, before) for f, before in worse] == [(33, 30)]


def test_a_function_made_simpler_or_staying_under_the_threshold_is_not(ch):
    assert ch.worse_functions(_f(ch, "open", 50), _f(ch, "open", 45), 20) == []
    assert ch.worse_functions(_f(ch, "tidy", 5), _f(ch, "tidy", 20), 20) == []


def test_dead_code_that_only_moves_is_not_new(ch):
    base = [ch.Dead("pkg/a.py", 10, "unused variable 'x'")]
    head = [ch.Dead("pkg/a.py", 400, "unused variable 'x'")]
    assert ch.new_dead(base, head) == []


def test_another_copy_of_an_existing_dead_code_message_is_new(ch):
    base = [ch.Dead("pkg/a.py", 10, "unused variable 'x'")]
    head = [
        ch.Dead("pkg/a.py", 10, "unused variable 'x'"),
        ch.Dead("pkg/a.py", 50, "unused variable 'x'"),
    ]
    assert ch.new_dead(base, head) == [ch.Dead("pkg/a.py", 50, "unused variable 'x'")]


def test_a_failed_vulture_run_raises_instead_of_reading_as_clean(
    ch, monkeypatch, tmp_path
):
    (tmp_path / "pkg").mkdir()

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, "", "Error: could not be found")

    monkeypatch.setattr(ch.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="vulture failed"):
        ch.dead_code(str(tmp_path), ["pkg"], [], None, 80)


def test_a_package_missing_from_the_baseline_has_no_findings(ch, tmp_path):
    assert ch.dead_code(str(tmp_path), ["pkg"], [], None, 80) == []


# --- a base with no history in common --------------------------------------- #


def _commit(repo, name, *, orphan=None):
    def git(*args):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=repo,
            check=True,
            capture_output=True,
        )

    if orphan:
        git("checkout", "-q", "--orphan", orphan)
    (repo / name).write_text(name)
    git("add", "-A")
    git("commit", "-q", "-m", name)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def snapshot_repo(tmp_path, monkeypatch):
    """A branch replaced by a fresh root commit, the way a published snapshot
    replaces the one before it: the old head is still there, unrelated."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    old = _commit(tmp_path, "one")
    child = _commit(tmp_path, "two")
    _commit(tmp_path, "three", orphan="snapshot")
    monkeypatch.chdir(tmp_path)
    return old, child


def test_the_fork_point_of_a_descendant_is_the_base(ch, snapshot_repo, tmp_path):
    old, child = snapshot_repo
    subprocess.run(["git", "checkout", "-q", child], cwd=tmp_path, check=True)
    assert ch._fork_point(old) == old


def test_a_base_with_no_history_in_common_has_no_fork_point(ch, snapshot_repo):
    old, _child = snapshot_repo
    assert ch._fork_point(old) is None


def test_a_base_that_was_never_fetched_has_no_fork_point(ch, snapshot_repo):
    assert ch._fork_point("0123456789abcdef0123456789abcdef01234567") is None


def test_with_nothing_to_compare_against_the_whole_tree_is_reported(
    ch, snapshot_repo, monkeypatch, capsys
):
    """The first run after a snapshot is published: comparing failed the job
    with a traceback where there was simply no earlier state to compare."""
    import argparse

    old, _child = snapshot_repo
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    reported = []
    monkeypatch.setattr(ch, "run_full", lambda args: reported.append(args) or 0)
    args = argparse.Namespace(base=old)
    assert ch.run_diff(args) == 0
    assert reported == [args]
    assert "shares no history" in capsys.readouterr().out


# --- absorbed cancellations ------------------------------------------------ #


def _absorbed(ch, body):
    import textwrap

    return [(a.name, a.caught) for a in ch.absorbed_in(textwrap.dedent(body))]


def test_a_coroutine_that_catches_a_cancellation_and_carries_on_is_reported(ch):
    found = _absorbed(
        ch,
        """
        class Cam:
            async def stop(self):
                try:
                    await self.task
                except (asyncio.CancelledError, Exception):
                    log()
                try:
                    await other()
                except BaseException:
                    return
                try:
                    await third()
                except:
                    pass
        """,
    )
    assert found == [
        ("Cam.stop", "CancelledError, Exception"),
        ("Cam.stop", "BaseException"),
        ("Cam.stop", "bare except"),
    ]


def test_a_handler_that_raises_again_is_not_reported(ch):
    assert not _absorbed(
        ch,
        """
        async def open():
            try:
                await handshake()
            except asyncio.CancelledError:
                cleanup()
                raise
            except BaseException as exc:
                if fatal(exc):
                    raise Wrapped() from exc
                raise
        """,
    )


def test_only_coroutines_count_and_exception_alone_does_not(ch):
    # A plain function cannot be cancelled, and "except Exception" lets a
    # cancellation through. A raise inside a nested function is not the
    # handler's own.
    found = _absorbed(
        ch,
        """
        def sync():
            try:
                work()
            except BaseException:
                pass

        async def fine():
            try:
                await work()
            except Exception:
                pass

        async def nested():
            try:
                await work()
            except asyncio.CancelledError:
                def later():
                    raise RuntimeError
                call(later)
        """,
    )
    assert found == [("nested", "CancelledError")]


def test_an_absorbing_handler_that_only_moves_is_not_new(ch):
    base = [ch.Absorbed("m.py", "f", 10, "BaseException")]
    head = [ch.Absorbed("m.py", "f", 99, "BaseException")]
    assert ch.new_absorbed(base, head) == []


def test_one_more_in_the_same_function_or_one_in_a_new_function_is_new(ch):
    base = [ch.Absorbed("m.py", "f", 10, "BaseException")]
    head = [
        ch.Absorbed("m.py", "f", 10, "BaseException"),
        ch.Absorbed("m.py", "f", 30, "CancelledError"),
        ch.Absorbed("m.py", "g", 50, "bare except"),
    ]
    assert [(a.name, a.line) for a in ch.new_absorbed(base, head)] == [
        ("f", 30),
        ("g", 50),
    ]
