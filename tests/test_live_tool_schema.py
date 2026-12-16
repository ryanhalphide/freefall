"""Gemini Live setup must serialize the real TOOLS as parametersJsonSchema
(plain JSON Schema), not `parameters` (OpenAPI-subset Schema). Sending
lowercase JSON Schema under `parameters` risks dropped declarations:
Live talks, never acts (upstream #1359)."""

from freefall.live.agent import TOOLS
from freefall.providers.gemini_live import LiveSessionConfig, build_setup_message


def test_real_tools_use_parameters_json_schema():
    msg = build_setup_message("gemini-4-live", LiveSessionConfig(), tools=TOOLS)
    decls = msg["setup"]["tools"][0]["functionDeclarations"]
    assert [d["name"] for d in decls] == [t.name for t in TOOLS]
    for d in decls:
        assert "parameters" not in d
        assert d["parametersJsonSchema"]["type"] == "object"
