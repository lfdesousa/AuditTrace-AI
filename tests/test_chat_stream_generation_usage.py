"""F41 -- the streamed tools loop emits one Langfuse *generation* per upstream turn.

Defect (run #9, Tempo trace d9bbcfac1ffd6c9d257dca16cd5a708e): ``_stream_memory_tool_loop``
opened no ``langfuse.observation.type=generation`` span and no ``gen_ai.usage.*``, so the
Langfuse Input/Output/Total Tokens columns, filters and cost stayed empty for every console
turn (the console always streams in tools mode). The non-streamed loop already emits the
span (``_memory_tool_loop.py``); this mirrors that contract, additive telemetry only.

Langfuse maps ``gen_ai.usage.input_tokens`` / ``output_tokens`` (and the older
``prompt_tokens`` / ``completion_tokens``) to its ``input`` / ``output`` usage (measured in
``OtelIngestionProcessor.extractUsageDetails``); the streamed loop uses the former.

Each guard is falsifiable: see the neuter table in the F41 build record.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import NoOpTracer, StatusCode

from audittrace.routes import chat as chat_mod
from tests.test_chat_proxy import (
    _patch_async_client,
    _patch_tool_loop_client,
    _RaisingStreamClient,
    _SequencedStreamClient,
    _sse_content_lines,
    _sse_line,
    _sse_tool_call_lines,
)

GEN = "llm.chat.completions"


@pytest.fixture
def _tools_mode(monkeypatch):
    from audittrace import config as config_mod

    config_mod.get_settings.cache_clear()
    monkeypatch.setenv("AUDITTRACE_MEMORY_MODE", "tools")
    yield
    config_mod.get_settings.cache_clear()


@pytest.fixture
def exporter(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemorySpanExporter]:
    mem = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(mem))
    monkeypatch.setattr(chat_mod, "_tracer", provider.get_tracer("f41-test"))
    yield mem
    provider.shutdown()


def _stream(client, fake: Any) -> bytes:
    with _patch_tool_loop_client(fake), _patch_async_client(fake):
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "qwen3.5-35b",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
        )
    assert response.status_code == 200
    return response.content


def _generations(exporter: InMemorySpanExporter) -> list[ReadableSpan]:
    spans = [
        s
        for s in exporter.get_finished_spans()
        if (s.attributes or {}).get("langfuse.observation.type") == "generation"
    ]
    return sorted(spans, key=lambda s: (s.attributes or {})["gen_ai.iteration"])


def _no_usage_lines() -> list[str]:
    return [
        _sse_line(
            {
                "id": "cmpl-s",
                "created": 1,
                "model": "qwen3.5-35b",
                "choices": [{"index": 0, "delta": {"content": "hello"}}],
            }
        ),
        _sse_line(
            {
                "id": "cmpl-s",
                "created": 1,
                "model": "qwen3.5-35b",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
        ),
        "data: [DONE]",
    ]


def _timings_only_lines() -> list[str]:
    """llama.cpp without a ``usage`` block: counts only in ``timings``."""
    return [
        _sse_line(
            {
                "id": "cmpl-s",
                "created": 1,
                "model": "qwen3.5-35b",
                "choices": [{"index": 0, "delta": {"content": "hello"}}],
            }
        ),
        _sse_line(
            {
                "id": "cmpl-s",
                "created": 1,
                "model": "qwen3.5-35b",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "timings": {"cache_n": 4, "prompt_n": 6, "predicted_n": 3},
            }
        ),
        "data: [DONE]",
    ]


class TestStreamedLoopGenerations:
    def test_plain_answer_turn_emits_one_generation_with_usage(
        self, client, _tools_mode, exporter
    ) -> None:
        _stream(client, _SequencedStreamClient([_sse_content_lines(["Hi"])]))
        gens = _generations(exporter)
        assert len(gens) == 1
        a = gens[0].attributes or {}
        assert a["gen_ai.usage.input_tokens"] == 20
        assert a["gen_ai.usage.output_tokens"] == 8
        assert a["gen_ai.request.model"] == "qwen3.5-35b"
        assert a["gen_ai.response.model"] == "qwen3.5-35b"
        assert a["gen_ai.iteration"] == 0
        assert a["langfuse.user.id"]
        assert a["user.id"] == a["langfuse.user.id"]

    def test_memory_tool_then_answer_emits_two_generations_each_with_own_usage(
        self, client, _tools_mode, exporter
    ) -> None:
        fake = _SequencedStreamClient(
            [
                _sse_tool_call_lines("recall_decisions", '{"query": "x"}'),
                _sse_content_lines(["done"]),
            ]
        )
        _stream(client, fake)
        gens = _generations(exporter)
        assert [g.attributes["gen_ai.iteration"] for g in gens] == [0, 1]  # type: ignore[index]
        first, second = (g.attributes or {} for g in gens)
        assert (
            first["gen_ai.usage.input_tokens"],
            first["gen_ai.usage.output_tokens"],
        ) == (10, 5)
        assert (
            second["gen_ai.usage.input_tokens"],
            second["gen_ai.usage.output_tokens"],
        ) == (20, 8)

    def test_external_tool_call_turn_emits_one_generation(
        self, client, _tools_mode, exporter
    ) -> None:
        fake = _SequencedStreamClient(
            [_sse_tool_call_lines("read_file", '{"path": "/etc/hosts"}')]
        )
        _stream(client, fake)
        gens = _generations(exporter)
        assert len(gens) == 1
        assert (gens[0].attributes or {})["gen_ai.usage.input_tokens"] == 10

    def test_turn_without_a_usage_chunk_has_no_usage_attributes_not_zero(
        self, client, _tools_mode, exporter
    ) -> None:
        _stream(client, _SequencedStreamClient([_no_usage_lines()]))
        gens = _generations(exporter)
        assert len(gens) == 1
        a = gens[0].attributes or {}
        assert "gen_ai.usage.input_tokens" not in a
        assert "gen_ai.usage.output_tokens" not in a
        assert a["gen_ai.request.model"] == "qwen3.5-35b"

    def test_timings_only_usage_is_reported_as_the_turn_usage(
        self, client, _tools_mode, exporter
    ) -> None:
        _stream(client, _SequencedStreamClient([_timings_only_lines()]))
        a = _generations(exporter)[0].attributes or {}
        assert a["gen_ai.usage.input_tokens"] == 10  # cache_n + prompt_n
        assert a["gen_ai.usage.output_tokens"] == 3

    def test_upstream_error_still_closes_the_span_with_error_status(
        self, client, _tools_mode, exporter
    ) -> None:
        _stream(client, _RaisingStreamClient(httpx.ConnectError("down")))
        # InMemorySpanExporter holds FINISHED spans only: presence == closed.
        gens = _generations(exporter)
        assert len(gens) == 1
        assert gens[0].status.status_code == StatusCode.ERROR
        assert "gen_ai.usage.input_tokens" not in (gens[0].attributes or {})

    def test_sse_bytes_are_unchanged_by_the_telemetry(
        self, client, _tools_mode, exporter, monkeypatch
    ) -> None:
        with_tracer = _stream(
            client, _SequencedStreamClient([_sse_content_lines(["Hi"])])
        )
        exporter.clear()
        monkeypatch.setattr(chat_mod, "_tracer", NoOpTracer())
        without = _stream(client, _SequencedStreamClient([_sse_content_lines(["Hi"])]))
        assert _generations(exporter) == []
        assert _strip_ids(with_tracer) == _strip_ids(without)


def _strip_ids(raw: bytes) -> list[str]:
    return [ln for ln in raw.decode().splitlines() if ln.startswith("data: ")]
