import unittest
from unittest.mock import AsyncMock, patch

from core.context import context_builder
from core.graph.semantic import context_ops
from core.graph.semantic.context_ops import LocalSemanticProvider


class _SemanticGraph:
    enabled = True

    def __init__(self, graph_hits=(), episode_hits=()):
        self.graph_hits = list(graph_hits)
        self.episode_hits = list(episode_hits)
        self.graph_retrieve = AsyncMock(side_effect=self._graph)

    async def _graph(self, episode_hits):
        return list(self.graph_hits)

    async def graph_retrieve_from_episodes(self, episode_hits):
        return await self.graph_retrieve(episode_hits)

    async def compute_query_embedding(self, text):
        return [1.0]

    async def semantic_search(self, *args, **kwargs):
        return []

    async def episode_semantic_search(self, *args, **kwargs):
        return list(self.episode_hits)


class _Provider:
    """Stands in for the semantic worker: returns the already computed semantic inputs."""

    def __init__(self, context):
        self.context = context

    async def semantic_context(self, **kwargs):
        return self.context


def _prompt_patches():
    return (
        patch.object(context_builder, "get_identity", return_value={"name": "Engram", "narrative": ""}),
        patch.object(context_builder, "get_persona", return_value={}),
        patch.object(context_builder, "get_themes", return_value=[]),
        patch.object(context_builder, "render_persona", return_value="persona"),
        patch.object(context_builder, "render_directives_prompt", return_value=""),
        patch.object(context_builder, "render_curiosity_prompt", return_value=""),
        patch.object(context_builder, "_project_kg_entry", return_value=""),
    )


class ContextGraphEvidenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_graph_evidence_renders_bounded_path_and_summary(self):
        graph_hits = [
            {
                "id": "related",
                "score": 0.432,
                "summary": "Graph-aware retrieval decision",
                "path": [
                    {"kind": "episode", "id": "77"},
                    {"kind": "edge", "type": "EP_TO_KG", "rel_type": "semantic"},
                    {"kind": "kg", "id": "anchor", "title": "Memory Roadmap"},
                    {
                        "kind": "edge",
                        "type": "KG_EDGE",
                        "rel_type": "supports",
                        "direction": "out",
                    },
                    {"kind": "kg", "id": "related", "title": "Retrieval Design"},
                ],
            }
        ]
        snippet = await context_ops.graph_evidence_snippet(
            _SemanticGraph(graph_hits), [{"id": "77", "content": "decision", "score": 0.8}]
        )

        self.assertIn("[0.432] ep#77 -[semantic]-> Memory Roadmap", snippet)
        self.assertIn("-[supports]-> Retrieval Design", snippet)
        self.assertIn("Graph-aware retrieval decision", snippet)

    async def test_build_prompt_injects_graph_evidence_after_filtered_episode(self):
        provider = _Provider(
            {
                "kg_lines": [],
                "episode_hits": [{"id": "77", "content": "remembered decision", "score": 0.8}],
                "graph_evidence": "[0.500] ep#77 -> Retrieval Design",
                "wiki_reminder": "",
            }
        )
        patches = _prompt_patches()
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
            prompt = await context_builder.build_system_prompt(
                "graph retrieval decision",
                project_key="ProjectIntelContunuum",
                semantic_provider=provider,
            )

        self.assertIn("<ctx:memories>\nremembered decision\n</ctx:memories>", prompt)
        self.assertIn(
            "<ctx:graph_evidence>\n[0.500] ep#77 -> Retrieval Design\n</ctx:graph_evidence>",
            prompt,
        )
        self.assertNotIn(context_builder.SEMANTIC_PENDING_MARKER, prompt)

    async def test_no_filtered_episode_means_no_graph_evidence(self):
        graph = _SemanticGraph(graph_hits=[{"id": "x", "score": 1.0, "summary": "unexpected", "path": []}])
        patches = _prompt_patches()
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], \
             patch.object(context_builder, "search_memories_keyword", return_value=[]):
            prompt = await context_builder.build_system_prompt(
                "medical emotional intelligence study",
                project_key="ProjectIntelContunuum",
                semantic_provider=LocalSemanticProvider(graph),
            )

        self.assertNotIn("<ctx:graph_evidence>", prompt)
        graph.graph_retrieve.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
