"""Semantic part of get_context, computed against a SemanticGraph (issue #18).

Everything here touches Kuzu or the embedding model, so it runs inside the
semantic worker (op ``context``) or, in tests, against an in-process graph through
``LocalSemanticProvider``. The MCP front only renders the returned data.
"""

from __future__ import annotations

from typing import Any

from core.config.runtime_config import get_cfg_value


def render_graph_path(path: list[dict]) -> str:
    parts: list[str] = []
    for step in path:
        kind = step.get("kind")
        if kind == "episode":
            parts.append(f"ep#{step.get('id', '')}")
        elif kind == "kg":
            parts.append(str(step.get("title") or step.get("id") or "KG"))
        elif step.get("type") == "EP_TO_KG":
            parts.append(f"-[{step.get('rel_type') or 'linked'}]->")
        elif step.get("type") == "KG_EDGE":
            rel_type = step.get("rel_type") or "linked"
            parts.append(
                f"<-[{rel_type}]-"
                if step.get("direction") == "in"
                else f"-[{rel_type}]->"
            )
    return " ".join(parts)


async def precompute_query_vec(sg: Any, user_query: str) -> "list[float] | None":
    """Embed the query once. None on failure so each search can retry on its own."""
    if not user_query:
        return None
    try:
        if not sg.enabled:
            return None
        vec = await sg.compute_query_embedding(user_query)
        return vec if vec else None
    except Exception:
        return None


async def graph_evidence_snippet(sg: Any, episode_hits: list[dict]) -> str:
    """Compact KG evidence paths reached from the episodes that passed the filters."""
    if not episode_hits:
        return ""
    try:
        if not sg.enabled:
            return ""
        graph_hits = await sg.graph_retrieve_from_episodes(episode_hits)
        if not graph_hits:
            return ""
        item_max = int(get_cfg_value("memory.graph_retrieval.item_max_chars", 140))
        path_max = int(get_cfg_value("memory.graph_retrieval.path_max_chars", 180))
        lines = []
        for hit in graph_hits:
            path = render_graph_path(hit.get("path", []))
            if len(path) > path_max:
                path = path[:path_max] + "..."
            summary = str(hit.get("summary", "") or "")
            if len(summary) > item_max:
                summary = summary[:item_max] + "..."
            line = f"[{float(hit.get('score', 0.0)):.3f}] {path}"
            if summary:
                line += f": {summary}"
            lines.append(line)
        return "\n".join(lines)
    except Exception:
        return ""


async def wiki_reminder_snippet(
    sg: Any,
    user_query: str,
    top_k: int = 3,
    threshold: float = 0.45,
    exclude_types: "set | None" = None,
    query_vec: "list[float] | None" = None,
) -> str:
    """Wiki notes similar to the query; ``project`` notes are excluded by default."""
    if not user_query:
        return ""
    if exclude_types is None:
        exclude_types = {"project"}
    try:
        if not sg.enabled:
            return ""
        hits = await sg.semantic_search(
            user_query, top_k=top_k + len(exclude_types), threshold=threshold, query_vec=query_vec
        )
        filtered = [h for h in hits if h.get("type", "") not in exclude_types][:top_k]
        if not filtered:
            return ""
        item_max = int(get_cfg_value("memory.wiki_reminder.item_max_chars", 120))
        lines = [
            f"[{h['type']}] {h['title']} ({h['score']:.2f}): {h['summary'][:item_max]}"
            for h in filtered
        ]
        return "\n".join(lines)
    except Exception:
        return ""


async def kg_semantic_lines(
    sg: Any,
    user_query: str,
    top_k: int = 3,
    query_vec: "list[float] | None" = None,
) -> list[str]:
    """``[type] title: summary`` lines for KG nodes similar to the query."""
    if not user_query:
        return []
    try:
        if not sg.enabled:
            return []
        threshold = float(get_cfg_value("memory.long_term.kg_threshold", 0.55))
        hits = await sg.semantic_search(user_query, top_k=top_k, threshold=threshold, query_vec=query_vec)
        return [f"[{h['type']}] {h['title']}: {h['summary'][:80]}" for h in hits]
    except Exception:
        return []


def empty_semantic_context() -> dict:
    return {"enabled": False, "kg_lines": [], "episode_hits": [], "graph_evidence": "", "wiki_reminder": ""}


async def build_semantic_context(
    sg: Any,
    *,
    user_query: str,
    project_key: str = "",
    max_age_days: int = 0,
    include_wiki: bool = True,
) -> dict:
    """The five semantic inputs of the prompt, from one query embedding."""
    out = empty_semantic_context()
    if not user_query or not sg.enabled:
        return out
    from core.memory.store import search_memory_hits

    out["enabled"] = True
    query_vec = await precompute_query_vec(sg, user_query)
    out["kg_lines"] = await kg_semantic_lines(sg, user_query, query_vec=query_vec)
    search_limit = int(get_cfg_value("memory.long_term.search_limit", 2))
    episode_hits = await search_memory_hits(
        user_query,
        limit=search_limit,
        max_age_days=max_age_days,
        project_key=project_key,
        query_vec=query_vec,
        semantic_graph=sg,
    )
    out["episode_hits"] = episode_hits
    if episode_hits:
        out["graph_evidence"] = await graph_evidence_snippet(sg, episode_hits)
    if include_wiki:
        out["wiki_reminder"] = await wiki_reminder_snippet(
            sg,
            user_query,
            top_k=int(get_cfg_value("memory.wiki_reminder.top_k", 3)),
            threshold=float(get_cfg_value("memory.wiki_reminder.threshold", 0.45)),
            query_vec=query_vec,
        )
    return out


class LocalSemanticProvider:
    """Runs the semantic context against an in-process graph (tests, tools)."""

    def __init__(self, sg: Any) -> None:
        self._sg = sg

    async def semantic_context(self, **kwargs: Any) -> dict:
        kwargs.pop("timeout", None)
        return await build_semantic_context(self._sg, **kwargs)
