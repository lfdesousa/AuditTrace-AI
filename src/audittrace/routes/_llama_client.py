"""Shared httpx connection-pool config for llama-facing clients.

llama.cpp advertises ``Keep-Alive: timeout=5`` and FIN-closes an idle HTTP
connection after 5 s (confirmed live via tcpdump: the llama side sends FIN
first on idle connections). httpx's own default pool keepalive (~5 s) races
that close: on a slow upstream the gap between two llama calls (a tool-loop
turn, or slow generation) can exceed 5 s, so the app's connection pool
reuses a socket llama has already torn down and the next call raises
``httpx.RemoteProtocolError: Server disconnected without sending a
response``. Capping the client-side keepalive comfortably below llama's
means httpx discards the idle connection itself before llama can — pooling
still helps fast (MoE) turns, and the race is gone for slow ones.

Single source of truth (#371 lockstep) — every llama-facing
``httpx.AsyncClient`` in ``chat.py`` and ``_memory_tool_loop.py`` passes
this SAME object; no per-site literals. Kept in its own leaf module
(deliberately pure and side-effect free, same rationale as
``_model_route.py``) so ``chat.py`` and ``_memory_tool_loop.py`` can both
import it without a circular import — ``chat.py`` imports
``_memory_tool_loop.py`` at module scope, so ``_memory_tool_loop.py``
cannot import this constant back FROM ``chat.py`` without the result
depending on which module a caller (or a test) happens to import first.

LC-5 / M3-WU-4 (llama endpoint isolation locks) also puts the outbound
``Authorization`` header builder here for the same reason: one pure
helper, imported by every llama-facing call site (``chat.py``,
``_memory_tool_loop.py``, ``embedder.py``, ``session_summarizer.py``) so
none of them can drift on the header shape. ``services/decision/`` builds
its own header inline (a separate endpoint with its own key; owned by
WU-459-2) and is only pinned to this helper by an equality test.
"""

from __future__ import annotations

import httpx
from pydantic import SecretStr

LLAMA_HTTPX_LIMITS = httpx.Limits(keepalive_expiry=2.0)


def llama_auth_headers(api_key: str | SecretStr) -> dict[str, str]:
    """Build the ``Authorization`` header for one outbound llama-server call.

    Returns ``{}`` when ``api_key`` is empty (the default), so an environment
    that has not provisioned a key keeps talking to an unlocked llama-server
    exactly as before. Once ``AUDITTRACE_LLAMA_API_KEY`` /
    ``AUDITTRACE_EMBED_API_KEY`` / ``AUDITTRACE_SUMMARIZER_API_KEY`` carry
    the key, every request sent through this helper authenticates against a
    llama-server launched with ``--api-key-file``.

    A route key arrives as a ``SecretStr`` and is unwrapped HERE only.

    Call it PER REQUEST for process-resident clients (the embedder
    singleton, the summariser's client) so a key rotation (Vault re-render
    plus a unit restart) never needs a client rebuild. Never log the result.
    """
    if isinstance(api_key, SecretStr):
        api_key = api_key.get_secret_value()
    if not api_key:
        return {}
    return {"Authorization": f"Bearer {api_key}"}
