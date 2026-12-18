"""A URL that passed the rules of spec 5.1, split for the connection."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class UrlTarget:
    scheme: str
    host: str
    port: int
    request_target: str
