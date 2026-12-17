"""A dropped app-brain session must say why in brain.log, and one bad
message must not drop it. Stub socket: no TCP, no real session."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

import freefall.server as server
from freefall.brain.prompt import system_prompt
from freefall.config import Config
from freefall.server import Hub


class FakeSession:
    """Stands in for Session: records emits, fails on cue."""

    fail_on = None  # message text that makes receive() raise RuntimeError

    def __init__(self, cfg, ws, task_ids=None):
        self.id = "s_test"
        self.mode = "drive"
        self.owner = False
        self.owner_proof = None
        self.consent = True
        self.emitted = []
        self.received = []
        self.closed = False

    async def create(self, data):
        pass

    async def receive(self, msg):
        self.received.append(msg)
        if msg == self.fail_on:
            raise RuntimeError("boom")

    async def emit(self, kind, **data):
        self.emitted.append((kind, data))

    async def close(self):
        self.closed = True


class FakeWS:
    def __init__(self, first, rest=(), path="/v1/session", drop=None):
        self.request = SimpleNamespace(path=path)
        self._first = first
        self._rest = list(rest)
        self._drop = drop  # exception raised after the rest are yielded
        self.close_code = None
        self.close_reason = ""
        self.sent_close = None

    async def recv(self):
        return self._first

    async def close(self, code=1000, reason=""):
        self.sent_close = (code, reason)
        self.close_code = code
        self.close_reason = reason

    def __aiter__(self):
        async def gen():
            for msg in self._rest:
                yield msg
            if self._drop is not None:
                raise self._drop
            self.close_code = 1000
            self.close_reason = "bye"

        return gen()


def create_msg(**data):
    return json.dumps({"type": "session.create", "data": data})


@pytest.fixture(autouse=True)
def fake_session(monkeypatch):
    FakeSession.fail_on = None
    monkeypatch.setattr(server, "Session", FakeSession)


def run(hub, ws):
    asyncio.run(hub.websocket(ws))


def test_wrong_path_is_logged(capsys):
    ws = FakeWS(create_msg(), path="/nope")
    run(Hub(Config()), ws)
    assert ws.sent_close[0] == 1008
    assert "rejected path '/nope'" in capsys.readouterr().err


def test_invalid_create_is_logged_with_reason(capsys):
    ws = FakeWS(json.dumps({"type": "hello", "data": {}}))
    run(Hub(Config()), ws)
    assert ws.sent_close[0] == 1008
    err = capsys.readouterr().err
    assert "invalid session.create" in err and "not session.create" in err


def test_owner_reject_is_logged(capsys):
    ws = FakeWS(create_msg())
    run(Hub(Config(), owner_token="x" * 40), ws)
    assert ws.sent_close[0] == 1008
    assert "rejected, no owner proof" in capsys.readouterr().err


def test_one_bad_message_does_not_drop_the_session(capsys):
    FakeSession.fail_on = "bad"
    ws = FakeWS(create_msg(), rest=["bad", "good"])
    hub = Hub(Config())
    run(hub, ws)
    err = capsys.readouterr().err
    assert "connected mode=drive" in err
    assert "receive failed: RuntimeError: boom" in err
    assert "closed by client code=1000" in err
    assert ws.sent_close is None  # never closed by the brain


def test_connection_lost_is_logged_with_code(capsys):
    drop = ConnectionClosedError(Close(1006, ""), None)
    ws = FakeWS(create_msg(), rest=["one"], drop=drop)
    run(Hub(Config()), ws)
    assert "connection lost code=1006" in capsys.readouterr().err


def test_prompt_verify_recover_and_never_empty():
    for prompt in (system_prompt(platform="macos"), system_prompt(platform="macos", app_client=True)):
        assert "Never reply with prose only, and never reply empty" in prompt
        assert "do not repeat it or the sequence around it" in prompt
        assert "Write done only when the screenshot, the element list, or Feedback (frontmost app / opened target) confirms the task's result" in prompt
    app = system_prompt(platform="macos", app_client=True)
    assert 'open "Name"' in app and "cmd+space opens Spotlight" not in app
