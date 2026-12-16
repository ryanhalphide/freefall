"""Launcher flows and confirm_unknown_focus: benign open-app sequences
(Cmd+Space, type app name, Return) must not auto-deny non-interactively,
while unknown-focus Return outside a launcher still asks by default and
hard floors (risky targets) always ask."""

import asyncio

from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.safety.gate import SafetyGate

LOW = 0.1 * 4


def gate(**kw):
    return SafetyGate(FakeDecider({"risk": 0}), live=True, platform="macos", confirm=lambda c, v: _no(), **kw)


async def _no():
    return False


def run(g, *lines):
    async def go():
        out = []
        for line in lines:
            cmd = parse_line(line)
            v = await g.finalize(cmd, await g.assess(cmd, context="open the Calculator app"))
            out.append(v.action)
        return out

    return asyncio.run(go())


def test_spotlight_open_app_allowed():
    g = gate()
    assert run(g, "press cmd+space", 'type "Calculator"', "press return") == ["allow"] * 3
    assert g.launcher_open is False


def test_unknown_focus_return_still_asks_by_default():
    g = gate()
    assert run(g, "press return") == ["deny"]  # confirm callback says no


def test_confirm_unknown_focus_off_allows_low_risk():
    g = gate(confirm_unknown_focus=False)
    assert run(g, 'type "123 + 456"', "press return") == ["allow", "allow"]


def test_launcher_clears_on_escape():
    g = gate()
    assert run(g, "press cmd+space", "press escape", "press return") == [
        "allow",
        "allow",
        "deny",
    ]
