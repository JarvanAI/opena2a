# Adapted from Agent Handoff (Apache-2.0) for OpenA2A.
"""Dispatch a search to agentsview, then to the embedded engine."""

from __future__ import annotations

from pathlib import Path
from typing import Optional, Sequence

from opena2a.handoff.search.agentsview import AgentsViewAdapter, AgentsViewUnavailable
from opena2a.handoff.search.base import SearchEnvelope
from opena2a.handoff.search.embedded import EmbeddedSearchEngine, search_grok_agent_host


def search_sessions(
    query: str,
    project: Optional[str] = None,
    *,
    limit: int = 10,
    paths: Optional[Sequence[Path | str]] = None,
    db_path: Optional[Path | str] = None,
    engine: str = "auto",
    discover: Optional[bool] = None,
    vector_source: object = None,
) -> SearchEnvelope:
    """Search sessions, preferring Tier 1 and falling back to Tier 2.

    ``engine`` is ``auto`` (Tier 1, then Tier 2), ``agentsview``, or
    ``embedded``. Tier 1 failures are silent in ``auto`` mode.
    """

    if engine not in {"auto", "agentsview", "embedded"}:
        raise ValueError("engine must be auto, agentsview, or embedded")
    explicit_inputs = paths is not None or db_path is not None
    if explicit_inputs and engine == "agentsview":
        raise ValueError("engine agentsview cannot be combined with --path or --db")
    if engine != "embedded" and not explicit_inputs:
        adapter = AgentsViewAdapter()
        try:
            if adapter.available():
                envelope = adapter.search(query, project=project, limit=limit)
                if engine == "auto":
                    grok_hits = search_grok_agent_host(query, project=project, limit=limit)
                    if grok_hits:
                        seen = {hit.session_id for hit in envelope.results}
                        extra = [hit for hit in grok_hits if hit.session_id not in seen]
                        if extra:
                            merged = [*envelope.results, *extra][:max(1, min(int(limit), 100))]
                            return SearchEnvelope(
                                query=envelope.query,
                                engine=envelope.engine if envelope.results else "grok_agent_host",
                                project=project,
                                results=merged,
                            )
                return envelope
            if engine == "agentsview":
                raise AgentsViewUnavailable("agentsview CLI and service are not available")
        except Exception:
            if engine == "agentsview":
                raise
    embedded = EmbeddedSearchEngine(db_path=db_path, vector_source=vector_source)
    if paths:
        for path in paths:
            embedded.index_path(path, project=project)
    elif discover is None or discover:
        roots = [Path.cwd()]
        grok_host_projects = Path("~/.grok/agent-host/projects").expanduser()
        if grok_host_projects.is_dir():
            roots.append(grok_host_projects)
        embedded.index_tree(roots, project=project)
    return embedded.search(query, project=project, limit=limit)
