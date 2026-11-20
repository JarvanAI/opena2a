# Adapted from Agent Handoff (Apache-2.0) for OpenA2A.
"""Session-search: agentsview first, embedded SQLite FTS5 as the fallback."""

from opena2a.handoff.search.base import BaseSearchEngine, SearchEnvelope, SearchHit
from opena2a.handoff.search.router import search_sessions

__all__ = [
    "BaseSearchEngine",
    "SearchEnvelope",
    "SearchHit",
    "search_sessions",
]
