"""Real-desktop fixes Dec 17, 2026: Calculator clear-before-type, executor
`open` timeout/dedupe, repeat-open recovery, multi-display confirmation.

Failures: Gemini looped `open "Calculator"`; DeepSeek typed 123+456 without
clearing so digits accumulated; executor `open ~/Downloads` timed out at
10 s under load; planners re-opened Downloads because the captured display
did not show the Finder window, piling up windows.
"""

import asyncio
import subprocess
import sys

import pytest

from freefall.act import executor as executor_mod
from freefall.act.executor import Executor, open_timeout
from freefall.act.quartz import DryRunBackend
from freefall.brain.prompt import build_context, system_prompt
from freefall.clock import SessionClock
from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.types import DisplayGeometry, Frame
from test_brain import _live

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS executor paths")


# ------------------------------------------------------------------ prompt


def test_prompt_teaches_clear_before_type_and_multi_display():
    prompt = system_prompt(platform="macos", app_client=True)
    assert "Clear before you type" in prompt
    assert "press cmd+a" in prompt
    assert "press escape first" in prompt and "cmd+0 is NOT clear" in prompt
    assert "accumulated digits" in prompt
    assert "ONE display only" in prompt
    assert "never open the same app or folder again" in prompt


def test_context_names_display_and_frontmost_app():
    frame = Frame(
        b"jpeg", 1280, 540, 0.0,
        display=DisplayGeometry(display_id=2, x=0, y=0, width_pt=2560, height_pt=1080, is_main=False),
    )
    ctx = build_context(
        task="show Downloads", frame=frame, turn=2, max_turns=6, held="none",
        confirmed=[], feedback=[], frontmost_app="Finder",
    )
    assert "display 2 (2560x1080 pt)" in ctx
    assert "one display only" in ctx
    assert "Frontmost app" in ctx and "Finder" in ctx
    assert "even if this display does not show it" in ctx


# ---------------------------------------------------------------- executor


class FakeProc:
    def __init__(self, argv, returncode=0, stderr="", timeout=False):
        self.argv = argv
        self.returncode = returncode
        self._stderr = stderr
        self._timeout = timeout
        self.killed = False

    def communicate(self, timeout=None):
        if self._timeout and not self.killed:
            raise subprocess.TimeoutExpired(self.argv, timeout)
        return "", self._stderr

    def kill(self):
        self.killed = True


def make_executor(monkeypatch, procs, frontmost=None, home=None):
    if home is not None:
        (home / "Downloads").mkdir(exist_ok=True)
        monkeypatch.setattr(executor_mod.Path, "home", staticmethod(lambda: home))
    calls = []

    def popen(argv, **kwargs):
        calls.append(argv)
        return procs.pop(0)

    monkeypatch.setattr(executor_mod.subprocess, "Popen", popen)
    ex = Executor(DryRunBackend(), SessionClock(), live=True)
    ex.frontmost_name = lambda: frontmost
    ex.finder_windows_fn = lambda: []  # no real Finder windows in tests
    return ex, calls


def test_open_timeout_scales_with_load():
    assert open_timeout(0) == 10.0
    assert open_timeout(14) == 20.0
    assert open_timeout(194) == 30.0  # capped


def test_open_timeout_under_load_verifies_frontmost_instead_of_failing(monkeypatch, tmp_path):
    ex, calls = make_executor(monkeypatch, [FakeProc([], timeout=True)], frontmost="Finder", home=tmp_path)
    res = asyncio.run(ex.execute(parse_line('open "Downloads"'), None))
    assert res.error is None and res.opened_app == "Finder"  # folder -> Finder
    assert "frontmost" in res.note and "Do not open it again" in res.note
    assert calls == [["open", str(tmp_path / "Downloads")]]


def test_open_timeout_unverified_still_does_not_fail_run(monkeypatch):
    ex, _ = make_executor(monkeypatch, [FakeProc([], timeout=True)], frontmost="Safari")
    res = asyncio.run(ex.execute(parse_line('open "Calculator"'), None))
    assert res.error is None
    assert "may still be launching" in res.note and "Do not open it again" in res.note


def test_repeat_folder_open_focuses_finder_instead_of_new_window(monkeypatch, tmp_path):
    ex, calls = make_executor(monkeypatch, [FakeProc([]), FakeProc([])], frontmost="Finder", home=tmp_path)
    first = asyncio.run(ex.execute(parse_line('open "Downloads"'), None))
    second = asyncio.run(ex.execute(parse_line('open "Downloads"'), None))
    assert first.error is None and second.error is None
    assert calls[0] == ["open", str(tmp_path / "Downloads")]
    assert calls[1] == ["open", "-a", "Finder"]  # reuse, no new window
    assert "already opened this run" in second.note


def test_open_failure_still_errors(monkeypatch):
    ex, _ = make_executor(monkeypatch, [FakeProc([], returncode=1, stderr="no such app")])
    res = asyncio.run(ex.execute(parse_line('open "NoSuchAppXYZ"'), None))
    assert res.error and "no such app" in res.error


def test_calculator_expression_is_cleared_before_typing():
    backend = DryRunBackend()
    ex = Executor(backend, SessionClock(), live=True)
    ex.frontmost_name = lambda: "Calculator"
    res = asyncio.run(ex.execute(parse_line('type "123+456"'), None))
    assert res.error is None
    kinds = [(e.kind, e.key, e.text) for e in backend.posted]
    assert kinds[0] == ("key_down", "escape", None)
    assert kinds[1] == ("key_up", "escape", None)
    assert ("unicode", None, "123+456") in kinds
    assert "cleared (escape/AC)" in res.note


@pytest.mark.parametrize("frontmost,text", [("TextEdit", "123+456"), ("Calculator", "hello"), ("Calculator", "123456")])
def test_no_preclear_outside_calculator_arithmetic(frontmost, text):
    backend = DryRunBackend()
    ex = Executor(backend, SessionClock(), live=True)
    ex.frontmost_name = lambda: frontmost
    res = asyncio.run(ex.execute(parse_line(f'type "{text}"'), None))
    assert res.error is None and res.note is None
    assert all(e.key != "escape" for e in backend.posted)


# -------------------------------------------------------------------- loop


def test_repeat_open_gets_recovery_feedback_then_stuck():
    brain, provider, _, _ = _live('open "Calculator"\n', max_turns=6)
    result = asyncio.run(brain.run("open Calculator and compute 123+456"))
    assert result.status == "stuck" and result.turns == 3
    # Turn 3's context carries the recovery feedback from the skipped repeat.
    ctx = provider.calls[2]["messages"][1].content
    assert "already opened and is already open" in ctx
    assert "another display" in ctx and "Do not open it again" in ctx
    assert "proceed with the next step" in ctx


def test_planner_can_recover_after_repeat_open_skip():
    scripts = [
        'open "Calculator"\n',
        'open "Calculator"\n',
        'press escape\ntype "123+456"\npress return\n',
        'done "579"\n',
    ]
    brain, provider, backend, _ = _live(
        scripts, decider=FakeDecider({"risk": 0, "step_done": 0.9}), early_done_threshold=None
    )
    result = asyncio.run(brain.run("compute 123+456 in Calculator"))
    assert result.status == "done" and result.turns == 4
    assert any(e.kind == "unicode" and e.text == "123+456" for e in backend.posted)


def test_local_brain_reports_frontmost_app_to_planner():
    """CLI path: front_app reader (lsappinfo) feeds the context line, so a
    window on another display can still be confirmed as open."""
    brain, provider, _, _ = _live('done "ok"\n', max_turns=2)

    class Front:
        def front_pid(self):
            return 4242

        def app_name(self, pid):
            return "Finder" if pid == 4242 else None

    brain.front_app = Front()
    assert brain.frontmost_app() == "Finder"
    asyncio.run(brain.run("show Downloads"))
    ctx = provider.calls[0]["messages"][1].content
    assert "Frontmost app" in ctx and "Finder" in ctx


# ------------------------------------------- cross-run Finder reuse + _app_check

class FakeWin:
    def __init__(self, title, document, x=0):
        self.title, self.document, self.x = title, document, x
        self.y = self.w = self.h = 0
    @property
    def key(self):
        return (self.title, self.document, self.x)


def test_existing_downloads_window_reused_cross_run(monkeypatch, tmp_path):
    ex, calls = make_executor(monkeypatch, [FakeProc([])], frontmost="Finder", home=tmp_path)
    win = FakeWin("Downloads", str(tmp_path / "Downloads"))
    ex.finder_windows_fn = lambda: [win]
    raised = []
    ex.raise_window_fn = raised.append
    res = asyncio.run(ex.execute(parse_line('open "Downloads"'), None))
    assert res.error is None and res.opened_app == "Finder"
    assert calls == [["open", "-a", "Finder"]]  # raised, no new window
    assert raised == [win] and "already shows" in res.note


def test_extra_finder_windows_we_created_closed_preexisting_kept(monkeypatch, tmp_path):
    ex, calls = make_executor(monkeypatch, [FakeProc([])], frontmost="Finder", home=tmp_path)
    doc = str(tmp_path / "Downloads")
    pre = FakeWin("Documents", str(tmp_path / "Documents"))
    seq = [[pre], [pre, FakeWin("Downloads", doc, 1), FakeWin("Downloads", doc, 2)]]
    ex.finder_windows_fn = lambda: seq.pop(0)
    closed = []
    ex.close_window_fn = lambda w: closed.append(w) or True
    res = asyncio.run(ex.execute(parse_line('open "Downloads"'), None))
    assert res.error is None
    assert len(closed) == 1 and closed[0].x == 2  # extra duplicate only
    assert pre not in closed


def test_same_app_finder_only_for_folders():
    from freefall.brain.loop import same_app
    assert same_app("Downloads", "Finder")
    assert same_app("/Users/rh2/Downloads", "Finder")
    assert not same_app("Google Chrome", "Finder")  # Finder front != Chrome open


def test_app_check_refuses_once_then_frame_judges():
    import asyncio as aio
    from freefall.brain.loop import Brain
    # Unit-level: exercise _app_check/_verify_done refusal bound directly.
    brain = object.__new__(Brain)
    brain._opened = "Calculator"
    brain._app_check_refused = False
    brain.cfg = type("C", (), {"dry_run": False, "background": False})()
    brain.frontmost_app = lambda: "Safari"
    brain.print = lambda *a: None
    brain._log = lambda *a, **k: None
    brain.feedback = []
    brain._app_check_refused_front = None
    assert brain._app_check() is not None
    assert aio.run(brain._verify_done("done")) == 0.0
    assert brain._app_check() is not None  # same front app: still refused
    brain.frontmost_app = lambda: "Finder"  # focus moved on since refusal
    assert brain._app_check() is None  # no false-refusal loop
    # Document handler unknown + own overlay focus never refuse.
    brain._opened, brain._app_check_refused = "report.pdf", False
    brain.frontmost_app = lambda: "Preview"
    assert brain._app_check() is None
    brain._opened = "Calculator"
    brain.frontmost_app = lambda: "Freefall"
    assert brain._app_check() is None
