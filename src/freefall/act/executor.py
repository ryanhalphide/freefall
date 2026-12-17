"""Executor: runs validated commands as OS input (live) or prints them (dry-run)."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
from pathlib import Path
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Callable

from ..clock import SessionClock
from ..commands import ELEMENT_VERBS, Command
from ..safety.killswitch import KillSwitch
from ..types import Frame
from .events import HeldState, OSEvent, plan_events, release_all
from .mapping import Mapping

INPUT_VERBS = {"move", "click", "double", "drag", "scroll", "type", "press", "hold", "release", "wait"}

# An arithmetic expression typed into Calculator: digits plus an operator,
# nothing else. Used for the pre-type all-clear below.
_ARITHMETIC = re.compile(r"^[0-9][0-9\s.+\-*/()%=]*[+\-*/][0-9\s.+\-*/()%=]*$")


def open_timeout(load1: float | None = None) -> float:
    """Seconds to wait for `open` before verifying instead of failing.

    Under heavy load (load avg ~194 observed) LaunchServices can take far
    longer than the old fixed 10 s; scale the wait with load, capped so a
    wedged `open` still hands control back to the planner."""
    if load1 is None:
        try:
            load1 = os.getloadavg()[0]
        except (AttributeError, OSError):
            load1 = 0.0
    return 10.0 + min(20.0, max(0.0, load1 - 4.0))


def _norm_target(name: str) -> str:
    return name.strip().lower().removesuffix(".app").rstrip("/").strip()


@dataclass
class ExecResult:
    command: Command
    events: list[OSEvent] = field(default_factory=list)
    posted_t: float | None = None  # session time the last OS event was posted
    # A remote client's own clock when it posted the input (its ack's `at`),
    # comparable with frames' `captured`; None for local input.
    posted_client_t: float | None = None
    injected: bool = False
    error: str | None = None
    opened_app: str | None = None
    note: str | None = None  # planner feedback that is not an error (dedupe, slow open, pre-clear)


class Executor:
    def __init__(self, backend, clock: SessionClock, killswitch: KillSwitch | None = None, live: bool = False):
        self.backend = backend
        self.clock = clock
        self.killswitch = killswitch or KillSwitch()
        self.live = live
        self.user_event_count: Callable[[], int] | None = None
        self.held = HeldState()
        # Where the last posted pointer event went, and where the held mouse
        # button went down: release_all lets go there.
        self.pointer: tuple[float, float] | None = None
        self.pressed_at: tuple[float, float] | None = None
        # Targets this run already opened: a repeat focuses the existing
        # app/window instead of creating another one (Finder windows piled
        # up when the planner could not confirm from another display).
        self._opened_targets: set[str] = set()
        # Cross-run Finder reuse: snapshot of Finder windows before this
        # run's first folder open, so extras we create can be told apart
        # from Ryan's pre-existing windows (never closed).
        self._finder_snapshot: set | None = None
        self._created_finder_keys: set = set()
        # Injectable for tests; None uses act/ax.py AX enumeration.
        self.finder_windows_fn = None
        self.raise_window_fn = None
        self.close_window_fn = None
        # Injectable for tests; None reads LaunchServices (act/focus.py).
        self.frontmost_name: Callable[[], str | None] | None = None

    async def execute(self, cmd: Command, frame: Frame | None) -> ExecResult:
        res = ExecResult(cmd)
        if cmd.verb in ELEMENT_VERBS:
            # Only a client that sent the element table can act on its ids.
            res.error = "element commands need a client with an element table"
            return res
        if cmd.verb == "open" and self.live:
            return await self._execute_open(cmd, res)
        if cmd.verb == "copy" and self.live:
            res.error = "copy needs the Freefall app client"
            return res
        if cmd.verb not in INPUT_VERBS:
            res.posted_t = self.clock.now()
            return res
        try:
            mapping = Mapping.for_frame(frame) if frame is not None else None
            res.events = plan_events(cmd, mapping, deepcopy(self.held))
            if self._calculator_preclear(cmd):
                # Calculator keeps its old entry and typing appends to it
                # (123+456 became a 15-digit accumulation). Escape is AC:
                # clear first, then the expression lands on a clean display.
                clear = Command("press", {"keys": ["escape"]}, "press escape", cmd.index)
                res.events = plan_events(clear, mapping, deepcopy(self.held)) + res.events
                res.note = (
                    "Calculator was cleared (escape/AC) before typing the expression; "
                    "verify the display shows the expected result before done."
                )
        except Exception as exc:
            res.error = str(exc)
            return res
        try:
            await self._post_events(res)
        except BaseException:
            self.release_all()
            raise
        if res.error:
            self.release_all()
        res.posted_t = self.clock.now()
        res.injected = self.live and res.error is None
        return res

    def _finder_windows(self) -> list:
        if self.finder_windows_fn is not None:
            try:
                return list(self.finder_windows_fn())
            except Exception:
                return []
        try:
            from .ax import finder_windows
            return finder_windows()
        except Exception:
            return []

    def _raise_finder(self, win) -> None:
        try:
            if self.raise_window_fn is not None:
                self.raise_window_fn(win)
            else:
                from .ax import raise_window
                raise_window(win)
        except Exception:
            pass

    def _close_finder(self, win) -> bool:
        try:
            if self.close_window_fn is not None:
                return bool(self.close_window_fn(win))
            from .ax import close_window
            return close_window(win)
        except Exception:
            return False

    @staticmethod
    def _finder_match(win, folder: Path) -> bool:
        doc = (getattr(win, "document", "") or "").rstrip("/")
        return doc == str(folder).rstrip("/") or (getattr(win, "title", "") or "") == folder.name

    def _frontmost(self) -> str | None:
        if self.frontmost_name is not None:
            try:
                return self.frontmost_name()
            except Exception:
                return None
        try:
            from .focus import MacFrontApp

            front = MacFrontApp()
            pid = front.front_pid()
            return front.app_name(pid) if pid else None
        except Exception:
            return None

    def _calculator_preclear(self, cmd: Command) -> bool:
        if cmd.verb != "type" or not self.live or sys.platform != "darwin":
            return False
        text = str(cmd.args.get("text") or "").strip()
        if not _ARITHMETIC.match(text):
            return False
        front = self._frontmost()
        return bool(front) and _norm_target(front) == "calculator"

    def _run_open(self, argv: list[str]) -> tuple[int | None, str]:
        """Run `open` detached; (returncode, stderr), returncode None on
        timeout. A timeout does not kill the launched app: the request is
        already with LaunchServices, so only the `open` CLI is stopped."""
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            _, stderr = proc.communicate(timeout=open_timeout())
            return proc.returncode, stderr or ""
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.communicate(timeout=2)
            except Exception:
                pass
            return None, ""

    async def _execute_open(self, cmd: Command, res: ExecResult) -> ExecResult:
        # Local runner: open the app/folder/URL directly instead of forcing
        # the planner through Spotlight (which races focus and toggles).
        # argv form, no shell; the safety gate already ran.
        name = str(cmd.args.get("text") or cmd.args.get("name") or "").strip()
        if sys.platform != "darwin" or not name:
            res.error = "open needs the Freefall app client"
            return res
        is_url = "://" in name or name.startswith("mailto:")
        folder = None
        if not is_url:
            candidate = Path(name).expanduser() if name.startswith(("/", "~")) else Path.home() / name
            if candidate.is_dir():
                folder = candidate
        key = f"folder:{folder}" if folder else f"app:{_norm_target(name)}"
        repeat = key in self._opened_targets and not is_url
        # Cross-run reuse: an existing Finder window for this folder (from
        # an earlier run or Ryan himself) is raised, never duplicated.
        reuse_win = None
        if folder and not repeat:
            wins = self._finder_windows()
            if self._finder_snapshot is None:
                self._finder_snapshot = {w.key for w in wins}
            reuse_win = next((w for w in wins if self._finder_match(w, folder)), None)
        if reuse_win is not None:
            argv = ["open", "-a", "Finder"]
        elif repeat:
            # Already opened this run: focus the existing app/window. For a
            # folder, activating Finder reuses its window; re-opening the
            # path is what piled up extra Finder windows.
            argv = ["open", "-a", "Finder"] if folder else ["open", "-a", name]
        elif is_url or name.startswith("/"):
            argv = ["open", name]
        elif folder:
            argv = ["open", str(folder)]
        else:
            argv = ["open", "-a", name]
        try:
            returncode, stderr = await asyncio.to_thread(self._run_open, argv)
        except Exception as exc:
            res.error = f"open failed: {exc}"
            return res
        if returncode is None:
            # Timed out under load: verify via the frontmost app instead of
            # failing the whole run. Even unverified, the launch may still
            # land, so report success with a do-not-reopen note; the next
            # turn sees the frontmost app in its context.
            front = self._frontmost()
            want = "finder" if folder else _norm_target(name)
            if front and (want in _norm_target(front) or _norm_target(front) in want):
                res.note = (
                    f"open {name!r} was slow but {front} is now frontmost; it is open. "
                    "Do not open it again; proceed or write done."
                )
            else:
                res.note = (
                    f"open {name!r} timed out under load and may still be launching. "
                    "Do not open it again; wait and check the frontmost app / element list, "
                    "which confirm it even if this display does not show the window."
                )
        elif returncode != 0:
            res.error = f"open {name!r} failed: {stderr.strip()[:160]}"
            return res
        elif reuse_win is not None:
            self._raise_finder(reuse_win)
            res.note = (
                f"A Finder window already shows {name!r}; raised that existing window "
                "instead of opening another. It is open even if this display does not "
                "show it. Proceed or write done; do not open it again."
            )
        elif repeat:
            res.note = (
                f"{name!r} was already opened this run; focused the existing app/window "
                "instead of opening another. Proceed with the next step or write done."
            )
        if folder and reuse_win is None and not repeat and returncode is not None:
            # Close duplicate windows for this folder that appeared with our
            # open and were not in the pre-run snapshot: keep the first new
            # one, close the rest. Ryan's pre-existing windows are untouched.
            matching = [w for w in self._finder_windows() if self._finder_match(w, folder)]
            new = [w for w in matching if w.key not in (self._finder_snapshot or set())]
            for extra in new[1:]:
                if self._close_finder(extra):
                    self._created_finder_keys.discard(extra.key)
            self._created_finder_keys.update(w.key for w in new[:1])
        self._opened_targets.add(key)
        # A folder opens in Finder: name the app that will be frontmost, so
        # the brain's done check compares Finder, not the folder name.
        res.opened_app = "Finder" if folder else name
        res.posted_t = self.clock.now()
        res.injected = True
        return res

    async def _post_events(self, res: ExecResult) -> None:
        prev: OSEvent | None = None
        count = self.user_event_count if self.live and res.command.verb == "type" else None
        before = count() if count is not None else 0
        posted = 0
        for index, ev in enumerate(res.events, 1):
            if self.killswitch.stopped:
                res.error = "stopped by kill switch"
                break
            if ev.kind == "sleep":
                await asyncio.sleep(ev.ms / 1000.0)
                continue
            if self.live and prev is not None and prev.kind == "mouse_move" and ev.kind == "mouse_down":
                await asyncio.sleep(0.015)  # let the target see hover before the press
            if self.killswitch.stopped:
                res.error = "stopped by kill switch"
                break
            self.backend.post(ev)
            posted = index
            if self.live and ev.kind == "unicode":
                # Backends pace each chunk synchronously. Let queued stops run
                # before the next chunk or a following command such as Enter.
                await asyncio.sleep(0)
                if self.killswitch.stopped:
                    res.error = "stopped by kill switch"
                    break
                if count is not None and count() != before:
                    res.error = "typing interrupted by user input"
                    break
            if ev.kind == "key_down" and ev.key not in self.held.keys:
                self.held.keys.append(ev.key)
            elif ev.kind == "key_up" and ev.key in self.held.keys:
                self.held.keys.remove(ev.key)
            elif ev.kind == "mouse_down":
                self.held.button = ev.button
                # `hold mouse` goes down where the last move left the pointer.
                self.pressed_at = (ev.x, ev.y) if ev.x is not None and ev.y is not None else self.pointer
            elif ev.kind == "mouse_up":
                self.held.button = None
                self.pressed_at = None
            if ev.x is not None and ev.y is not None:
                self.pointer = (ev.x, ev.y)
            prev = ev
        if self.live and res.error:
            # The CLI reports these events as posted. Omit the unsent tail.
            del res.events[posted:]

    def release_all(self) -> list[OSEvent]:
        """Let go of every held key and button: Esc twice, a stop, a failed
        line, a lost screen or the end of a run. A held mouse button is
        dragged back to where it went down and let go there, since a button
        fires where it is released. Posts even after the kill switch: it only
        lets go. A `release all` line from the planner is planned like any
        line and lets go where the pointer is."""
        back = self.pressed_at if self.held.button else None
        self.pressed_at = None
        evs = release_all(self.held)
        if back is not None:
            x, y = back
            evs = [OSEvent("mouse_drag", x, y, button=evs[0].button)] + [
                OSEvent("mouse_up", x, y, button=e.button) if e.kind == "mouse_up" else e for e in evs
            ]
            self.pointer = back
        for ev in evs:
            try:
                self.backend.post(ev)
            except Exception:
                pass
        return evs
