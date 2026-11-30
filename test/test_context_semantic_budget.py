"""Issue #18 step 6: get_context spends a fixed budget on the semantic part."""

from __future__ import annotations

import asyncio
import time
import unittest
from unittest.mock import patch

from core.context import context_builder
from core.graph.semantic.client import SemanticNotReady

MARKER = context_builder.SEMANTIC_PENDING_MARKER

FULL_CONTEXT = {
    "kg_lines": ["[concept] Retrieval Design: bounded to two hops"],
    "episode_hits": [{"id": "1", "content": "remembered decision", "score": 0.9}],
    "graph_evidence": "[0.500] ep#1 -> Retrieval Design",
    "wiki_reminder": "[concept] Score Fusion (0.80): edge decay",
}


class _SlowProvider:
    def __init__(self, delay):
        self.delay = delay
        self.calls = []

    async def semantic_context(self, **kwargs):
        self.calls.append(kwargs)
        await asyncio.sleep(self.delay)
        return dict(FULL_CONTEXT)


class _NotReadyProvider:
    async def semantic_context(self, **kwargs):
        raise SemanticNotReady("model_loading", 20.0)


def _env(timeout=0.3, project_entry=""):
    values = {"memory.context.semantic_timeout_secs": timeout}
    real = context_builder.get_cfg_value
    return (
        patch.object(context_builder, "get_identity", return_value={"name": "Engram", "narrative": ""}),
        patch.object(context_builder, "get_persona", return_value={}),
        patch.object(context_builder, "get_themes", return_value=[]),
        patch.object(context_builder, "render_persona", return_value="persona"),
        patch.object(context_builder, "render_directives_prompt", return_value=""),
        patch.object(context_builder, "render_curiosity_prompt", return_value=""),
        patch.object(context_builder, "_project_kg_entry", return_value=project_entry),
        patch.object(context_builder, "get_cfg_value", side_effect=lambda key, default=None: values.get(key, real(key, default))),
        patch.object(context_builder, "search_memories_keyword", return_value=["keyword memory"]),
    )


async def _prompt(provider, query="graph retrieval", **kwargs):
    patches = _env(**{k: kwargs.pop(k) for k in ("timeout", "project_entry") if k in kwargs})
    for p in patches:
        p.start()
    try:
        return await context_builder.build_system_prompt(query, semantic_provider=provider, **kwargs)
    finally:
        for p in reversed(patches):
            p.stop()


class SemanticBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_ready_worker_fills_every_semantic_section_without_a_marker(self):
        prompt = await _prompt(_SlowProvider(0.0))
        self.assertIn("<ctx:memories>", prompt)
        self.assertIn("remembered decision", prompt)
        self.assertIn("[KG] [concept] Retrieval Design", prompt)
        self.assertIn("<ctx:graph_evidence>", prompt)
        self.assertIn("<ctx:wiki_reminder>", prompt)
        self.assertNotIn(MARKER, prompt)

    async def test_slow_worker_drops_the_semantic_sections_and_shows_one_marker_line(self):
        started = time.monotonic()
        prompt = await _prompt(_SlowProvider(5.0), timeout=0.3)
        self.assertLess(time.monotonic() - started, 2.0, "the prompt must not wait for a slow worker")
        self.assertEqual(prompt.count(MARKER), 1)
        self.assertNotIn("<ctx:graph_evidence>", prompt)
        self.assertNotIn("<ctx:wiki_reminder>", prompt)
        self.assertNotIn("remembered decision", prompt)
        # the SQLite keyword path still answers
        self.assertIn("keyword memory", prompt)

    async def test_not_ready_worker_gets_the_same_one_line_marker(self):
        prompt = await _prompt(_NotReadyProvider(), project_entry="[최근 세션 · Project] progress summary")
        self.assertEqual(prompt.count(MARKER), 1)
        self.assertNotIn("<ctx:graph_evidence>", prompt)
        # the project_key lookup is SQLite and stays in the front
        self.assertIn("progress summary", prompt)

    async def test_no_query_means_no_semantic_call_and_no_marker(self):
        provider = _SlowProvider(0.0)
        prompt = await _prompt(provider, query="", project_entry="[최근 세션 · Project] progress summary")
        self.assertEqual(provider.calls, [])
        self.assertNotIn(MARKER, prompt)
        self.assertIn("progress summary", prompt)

    async def test_session_init_skips_the_wiki_reminder_request(self):
        provider = _SlowProvider(0.0)
        await _prompt(provider, is_session_init=True)
        self.assertFalse(provider.calls[0]["include_wiki"])

    async def test_temporal_words_and_project_key_reach_the_worker(self):
        provider = _SlowProvider(0.0)
        await _prompt(provider, query="어제 한 결정", project_key="ProjectX")
        call = provider.calls[0]
        self.assertEqual((call["max_age_days"], call["project_key"], call["user_query"]), (7, "ProjectX", "어제 한 결정"))
        self.assertAlmostEqual(call["timeout"], 0.3)


if __name__ == "__main__":
    unittest.main()
