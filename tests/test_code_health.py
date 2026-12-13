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
