"""Scopes of the web search proxy's token exchange (B6 WEB-SEARCH-AUDITED).

Constants only, like the ``bff/*_scopes.py`` siblings. ``WEB_SEARCH_SCOPES`` is exactly
what the memory server's ``POST /v1/web/search`` requires of the caller's token:
``audittrace:web_search``, and nothing else (no ``audittrace:query``, no memory scope, no
admin). The tests pin this tuple by equality, and pin the realm client that mints it
(``audittrace-librechat-search``, whose DEFAULT scopes are exactly this tuple).

``WEB_SEARCH_SCOPE_CEILING`` is the allow-list passed to ``exchange_token``: the search
scope plus the OIDC protocol scopes Keycloak adds by its own rules
(``bff.chat_scopes.OIDC_PROTOCOL_SCOPES``). A minted token whose scope set is not a subset
of it is refused before the ``granted=`` line is logged, whatever the extra scope is called.
"""

from __future__ import annotations

from bff.chat_scopes import OIDC_PROTOCOL_SCOPES

WEB_SEARCH_SCOPES: tuple[str, ...] = ("audittrace:web_search",)
WEB_SEARCH_SCOPE_STRING = " ".join(WEB_SEARCH_SCOPES)
WEB_SEARCH_SCOPE_CEILING = frozenset(WEB_SEARCH_SCOPES) | OIDC_PROTOCOL_SCOPES
