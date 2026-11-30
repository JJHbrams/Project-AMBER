"""Operations served by the semantic worker (issue #18).

Each handler receives the graph, the JSON request body and an optional cancel
event, and returns a JSON-serialisable value. OPS is the whitelist: the
worker never exposes arbitrary graph methods.

kind:
  call    answered in the HTTP response
  queued  accepted with 202 and executed by the worker single upsert consumer
  sync    long-running; honours the cancel token and has its own stuck deadline
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from core.graph.semantic import context_ops, sync_ops

Handler = Callable[[Any, dict, "threading.Event | None"], Awaitable[Any]]


@dataclass(frozen=True)
class OpSpec:
    name: str
    handler: Handler
    needs_model: bool = True
    kind: str = "call"


# -- search / read ---------------------------------------------------------------


async def _semantic_search(sg, body, cancel):
    return await sg.semantic_search(
        str(body.get("query", "")),
        top_k=int(body.get("top_k", 5)),
        threshold=float(body.get("threshold", 0.30)),
    )


async def _semantic_neighbors(sg, body, cancel):
    return await sg.semantic_neighbors(str(body.get("node_id", "")), top_k=int(body.get("top_k", 5)))


async def _cypher(sg, body, cancel):
    return await sg.cypher_query(str(body.get("cypher", "")))


async def _count(sg, body, cancel):
    return await sg.count(str(body.get("cypher", "")))


async def _search_memory_hits(sg, body, cancel):
    from core.memory.store import search_memory_hits

    return await search_memory_hits(
        str(body.get("query", "")),
        limit=int(body.get("limit", 5)),
        max_age_days=int(body.get("max_age_days", 0)),
        project_key=str(body.get("project_key", "")),
        query_vec=body.get("query_vec") or None,
        min_score=body.get("min_score"),
        semantic_threshold=body.get("semantic_threshold"),
        semantic_graph=sg,
    )


async def _context(sg, body, cancel):
    return await context_ops.build_semantic_context(
        sg,
        user_query=str(body.get("user_query", "")),
        project_key=str(body.get("project_key", "")),
        max_age_days=int(body.get("max_age_days", 0)),
        include_wiki=bool(body.get("include_wiki", True)),
    )


async def _wiki_reminder(sg, body, cancel):
    """Body of the kg_wiki_reminder tool: similar KG notes plus similar episodes."""
    from core.memory.store import search_memory_hits

    query = str(body.get("query", ""))
    top_k = int(body.get("top_k", 5))
    threshold = float(body.get("threshold", 0.35))
    if not sg.enabled:
        return {"status": "disabled", "wiki_hits": [], "episode_hits": []}
    query_vec = await sg.compute_query_embedding(query)
    if not query_vec:
        return {"status": "embedding_failed", "wiki_hits": [], "episode_hits": []}
    wiki_hits = await sg.semantic_search(query, top_k=top_k, threshold=threshold, query_vec=query_vec)
    episode_hits = await search_memory_hits(
        query,
        limit=top_k,
        project_key="",
        query_vec=query_vec,
        min_score=threshold,
        semantic_threshold=threshold,
        semantic_graph=sg,
    )
    return {
        "status": "ok",
        "query": query,
        "wiki_hits": [
            {"id": h["id"], "title": h["title"], "type": h["type"], "summary": h["summary"][:150], "score": h["score"]}
            for h in wiki_hits
        ],
        "episode_hits": [
            {"content": h["content"][:150], "score": h["score"], "created_at": h["created_at"]}
            for h in episode_hits
        ],
    }


async def _episode_novelty(sg, body, cancel):
    """Similarity of a conversation to existing episodes, for STM promotion."""
    text = str(body.get("text", ""))
    if not sg.enabled or not text:
        return {"max_sim": None, "distance": None}
    vec = await sg.compute_query_embedding(text)
    results = await sg.episode_semantic_search(query_vec=vec, top_k=3)
    if not results:
        return {"max_sim": None, "distance": None}
    max_sim = max(r.get("score", 0.0) for r in results)
    return {"max_sim": max_sim, "distance": sg.novelty_distance(max_sim)}


async def _sg_stats(sg, body, cancel):
    if not sg.enabled:
        return {"enabled": False, "kg_nodes": 0, "episode_nodes": 0, "ep_to_kg": 0}
    return {
        "enabled": True,
        "kg_nodes": await sg.count("MATCH (n:KGNode) RETURN count(n)"),
        "episode_nodes": await sg.count("MATCH (e:EpisodeNode) RETURN count(e)"),
        "ep_to_kg": await sg.count("MATCH ()-[r:EP_TO_KG]->() RETURN count(r)"),
        "kg_edges": await sg.count("MATCH ()-[r:KG_EDGE]->() RETURN count(r)"),
    }


async def _sg_graph(sg, body, cancel):
    if not sg.enabled:
        return {"enabled": False, "kg_nodes": [], "kg_edges": [], "ep_nodes": [], "ep_edges": []}
    # cypher_query uses the column names as dict keys, so AS names the keys explicitly.
    kg_nodes = await sg.cypher_query(
        "MATCH (n:KGNode) RETURN n.id AS id, n.title AS title, n.type AS type, "
        "n.tags AS tags, n.summary AS summary"
    )
    kg_edges_raw = await sg.cypher_query(
        "MATCH (a:KGNode)-[r:KG_EDGE]->(b:KGNode) "
        "RETURN a.id AS from_id, b.id AS to_id, r.rel_type AS rel_type, r.weight AS weight"
    )
    kg_edges = [
        {"from": r.get("from_id"), "to": r.get("to_id"), "rel_type": r.get("rel_type"), "weight": r.get("weight")}
        for r in kg_edges_raw
    ]
    ep_nodes = await sg.cypher_query(
        "MATCH (e:EpisodeNode) RETURN e.id AS id, e.content AS content, e.keywords AS keywords, "
        "e.session_id AS session_id, e.created_at AS created_at"
    )
    ep_edges_raw = await sg.cypher_query(
        "MATCH (e:EpisodeNode)-[r:EP_TO_KG]->(k:KGNode) "
        "RETURN e.id AS from_id, k.id AS to_id, r.rel_type AS rel_type, "
        "r.weight AS weight, r.keywords AS keywords, r.score AS score, "
        "r.method AS method, r.model AS model, r.version AS version, "
        "r.created_at AS created_at"
    )
    ep_edges = [
        {
            "from": r.get("from_id"),
            "to": r.get("to_id"),
            "rel_type": r.get("rel_type"),
            "weight": r.get("weight"),
            "keywords": r.get("keywords"),
            "score": r.get("score"),
            "method": r.get("method"),
            "model": r.get("model"),
            "version": r.get("version"),
            "created_at": r.get("created_at"),
        }
        for r in ep_edges_raw
    ]
    return {"enabled": True, "kg_nodes": kg_nodes, "kg_edges": kg_edges, "ep_nodes": ep_nodes, "ep_edges": ep_edges}


# -- writes (queued) -------------------------------------------------------------


async def _upsert_node(sg, body, cancel):
    return await sg.upsert_node(
        node_id=str(body["node_id"]),
        title=str(body.get("title", "")),
        node_type=str(body.get("node_type", "")),
        tags=body.get("tags", []),
        summary=str(body.get("summary", "")),
        force_reembed=bool(body.get("force_reembed", False)),
    )


async def _upsert_episode(sg, body, cancel):
    return await sg.upsert_episode(
        episode_id=str(body["episode_id"]),
        content=str(body.get("content", "")),
        keywords=str(body.get("keywords", "")),
        session_id=str(body.get("session_id", "")),
        created_at=str(body.get("created_at", "")),
    )


# -- sync (long running, cancellable) --------------------------------------------


async def _sync_kg(sg, body, cancel):
    return await sg.sync_from_kg(cancel_event=cancel)


async def _memories_scan(sg, body, cancel):
    return await sync_ops.scan_memory_drift(sg)


async def _episode_sync(sg, body, cancel):
    return await sync_ops.episode_sync_stage(sg, cancel, body.get("scan_result"))


async def _manual_memories_sync(sg, body, cancel):
    threshold = body.get("threshold")
    return await sync_ops.manual_memories_sync(
        sg, threshold=None if threshold is None else float(threshold), top_k=int(body.get("top_k", 3))
    )


async def _reconcile(sg, body, cancel):
    return await sync_ops.reconcile_memories(sg, apply=bool(body.get("apply", False)))


OPS: dict[str, OpSpec] = {
    spec.name: spec
    for spec in (
        OpSpec("semantic_search", _semantic_search),
        OpSpec("semantic_neighbors", _semantic_neighbors),
        OpSpec("cypher", _cypher, needs_model=False),
        OpSpec("count", _count, needs_model=False),
        OpSpec("search_memory_hits", _search_memory_hits),
        OpSpec("context", _context),
        OpSpec("wiki_reminder", _wiki_reminder),
        OpSpec("episode_novelty", _episode_novelty),
        OpSpec("sg_stats", _sg_stats, needs_model=False),
        OpSpec("sg_graph", _sg_graph, needs_model=False),
        OpSpec("upsert_node", _upsert_node, kind="queued"),
        OpSpec("upsert_episode", _upsert_episode, kind="queued"),
        OpSpec("sync_kg", _sync_kg, kind="sync"),
        OpSpec("memories_scan", _memories_scan, needs_model=False, kind="sync"),
        OpSpec("episode_sync", _episode_sync, kind="sync"),
        OpSpec("manual_memories_sync", _manual_memories_sync, kind="sync"),
        OpSpec("reconcile", _reconcile, needs_model=False, kind="sync"),
    )
}
