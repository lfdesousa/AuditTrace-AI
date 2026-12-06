"""F32 -- every SSE ``delta`` the tools-mode streaming path SYNTHESISES carries
``"role": "assistant"``.

Root cause (run #9): in tools mode no upstream chunk is passed through, so the
client never saw a role. ``@langchain/openai`` turns a role-less delta into a
``ChatMessageChunk``, which has no ``tool_call_chunks`` and no ``usage_metadata``:
the console never ran ``audittrace_image``. OpenAI's chunk schema allows (and
clients expect) ``role`` on the delta; adding it is additive.

Synthesised frame sites audited (CODE-INDEX ``calls`` at e3b388a):

* ``_sse_content_frame``     -- called from ``_resolve_turn_buffered``,
  ``_stream_memory_tool_loop`` and ``_handle_tools_mode._iter_tools_stream_and_capture``
  (sources trailer);
* ``_sse_tool_calls_frame``  -- ``_resolve_turn_buffered``, ``_stream_memory_tool_loop``;
* ``_sse_finish_frame``      -- ``_handle_tools_mode._iter_tools_stream_and_capture``.

NOT delta frames (no ``delta``, deliberately untouched): ``_build_synthetic_usage_chunk``
(``choices: []``) and ``_emit_sse_error_frame`` (an error object). The pass-through
(non-tools / inject) path forwards upstream chunks verbatim and is not touched.

Each guard is falsifiable: removing ``role`` from that one builder turns the matching
test red (see the neuter table in the build record).
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from audittrace.identity import sentinel_user_context
from audittrace.routes.chat import (
    _resolve_turn_buffered,
    _sse_content_frame,
    _sse_finish_frame,
    _sse_tool_calls_frame,
    _ToolsStreamResult,
)
from tests.test_chat_proxy import (
    _FakeAsyncClient,
    _parse_sse_deltas,
    _patch_async_client,
    _patch_tool_loop_client,
    _SequencedStreamClient,
    _sse_content_lines,
    _sse_tool_call_lines,
)

TOOL_CALL = {
    "id": "call_1",
    "type": "function",
    "function": {"name": "audittrace_image", "arguments": '{"prompt": "a lake"}'},
}


def _only_chunk(frame: bytes) -> dict[str, Any]:
    text = frame.decode().strip()
    assert text.startswith("data: "), text
    chunk: dict[str, Any] = json.loads(text[6:])
    return chunk


def _delta(chunk: dict[str, Any]) -> dict[str, Any]:
    delta: dict[str, Any] = chunk["choices"][0]["delta"]
    return delta


# ----------------------------------------------------------------- unit: each builder
def test_content_frame_delta_carries_role_and_content_only() -> None:
    delta = _delta(_only_chunk(_sse_content_frame("r", 1, "m", "hello")))
    assert delta == {"role": "assistant", "content": "hello"}


def test_tool_calls_frame_delta_carries_role_and_indexed_calls() -> None:
    delta = _delta(_only_chunk(_sse_tool_calls_frame("r", 1, "m", [TOOL_CALL])))
    assert delta["role"] == "assistant"
    assert delta["tool_calls"] == [{**TOOL_CALL, "index": 0}]
    assert set(delta) == {"role", "tool_calls"}


def test_finish_frame_delta_carries_role_and_the_finish_reason_is_kept() -> None:
    chunk = _only_chunk(_sse_finish_frame("r", 1, "m", "tool_calls"))
    assert _delta(chunk) == {"role": "assistant"}
    assert chunk["choices"][0]["finish_reason"] == "tool_calls"


# ------------------------------------------------- end to end: _stream_memory_tool_loop
class TestStreamedFramesCarryRole:
    @pytest.fixture
    def _tools_mode(self, monkeypatch):
        from audittrace import config as config_mod

        config_mod.get_settings.cache_clear()
        monkeypatch.setenv("AUDITTRACE_MEMORY_MODE", "tools")
        yield
        config_mod.get_settings.cache_clear()

    def _stream(self, client, fake: _SequencedStreamClient) -> list[dict[str, Any]]:
        with _patch_tool_loop_client(fake), _patch_async_client(fake):
            response = client.post(
                "/v1/chat/completions",
                json={
                    "model": "qwen3.5-35b",
                    "messages": [{"role": "user", "content": "draw a lake"}],
                    "stream": True,
                },
            )
        assert response.status_code == 200
        return _parse_sse_deltas(response.content.decode())

    @staticmethod
    def _delta_chunks(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [c for c in chunks if c.get("choices")]

    def test_external_tool_call_turn_every_delta_frame_has_the_role(
        self, client, _tools_mode
    ) -> None:
        """(a) external tool_call turn: the tool_calls frame AND the finish frame
        carry the role (plus the content frame of the think text)."""
        fake = _SequencedStreamClient(
            [_sse_tool_call_lines("audittrace_image", '{"prompt": "a lake"}')]
        )
        chunks = self._delta_chunks(self._stream(client, fake))
        tool_frames = [c for c in chunks if "tool_calls" in _delta(c)]
        finish_frames = [c for c in chunks if c["choices"][0].get("finish_reason")]
        assert len(tool_frames) == 1
        assert len(finish_frames) == 1
        assert finish_frames[0]["choices"][0]["finish_reason"] == "tool_calls"
        assert _delta(tool_frames[0])["role"] == "assistant"
        assert _delta(finish_frames[0])["role"] == "assistant"
        assert [_delta(c).get("role") for c in chunks] == ["assistant"] * len(chunks)

    def test_content_then_tool_call_turn_every_content_frame_has_the_role(
        self, client, _tools_mode
    ) -> None:
        """(b) content first, then the tool call: each content frame has the role."""
        fake = _SequencedStreamClient(
            [_sse_tool_call_lines("read_file", '{"path": "/etc/hosts"}')]
        )
        chunks = self._delta_chunks(self._stream(client, fake))
        content = [c for c in chunks if "content" in _delta(c)]
        assert content, "control: the turn streams at least one content frame"
        assert all(_delta(c)["role"] == "assistant" for c in content)
        assert any("tool_calls" in _delta(c) for c in chunks)

    def test_plain_answer_turn_content_and_finish_frames_have_the_role(
        self, client, _tools_mode
    ) -> None:
        fake = _SequencedStreamClient([_sse_content_lines(["Hel", "lo"])])
        chunks = self._delta_chunks(self._stream(client, fake))
        assert [_delta(c).get("content") for c in chunks][:2] == ["Hel", "lo"]
        assert len(chunks) == 3  # two content frames + the finish frame
        assert all(_delta(c)["role"] == "assistant" for c in chunks)
        assert chunks[-1]["choices"][0]["finish_reason"] == "stop"

    def test_the_usage_chunk_is_unchanged_no_delta(self, client, _tools_mode) -> None:
        """Control: the synthetic usage chunk has no delta and is left alone."""
        fake = _SequencedStreamClient([_sse_content_lines(["x"])])
        chunks = self._stream(client, fake)
        usage = [c for c in chunks if c.get("usage") and not c.get("choices")]
        assert len(usage) == 1
        assert "choices" in usage[0] and usage[0]["choices"] == []


# ----------------------------------- end to end: the buffered fallback in the same loop
async def test_buffered_fallback_content_and_tool_calls_frames_have_the_role() -> None:
    """``_resolve_turn_buffered`` (tool-parse-500 recovery inside the stream) emits a
    content frame and a tool_calls frame into the same stream: both carry the role."""
    body = {
        "id": "cmpl-fb",
        "created": 5,
        "model": "qwen3.5-35b",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "I will draw it.",
                    "tool_calls": [TOOL_CALL],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2},
    }
    result = _ToolsStreamResult()
    frames, terminal = await _resolve_turn_buffered(
        _FakeAsyncClient(post_json=body),
        "http://llama.test/v1/chat/completions",
        {"model": "qwen3.5-35b", "messages": []},
        [],
        sentinel_user_context(),
        "sess-1",
        result,
    )
    assert terminal is True
    chunks = [_only_chunk(f) for f in frames]
    assert [sorted(_delta(c)) for c in chunks] == [
        ["content", "role"],
        ["role", "tool_calls"],
    ]
    assert all(_delta(c)["role"] == "assistant" for c in chunks)
