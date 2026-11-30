"""wiki_reminder 기능 단독 테스트 스크립트"""
import os
import sys

# CUDA 비활성화 (cudnnGetVersion 충돌 방지)
os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
os.environ["TOKENIZERS_PARALLELISM"] = "false"
# 단독 실행 도구는 스스로 시맨틱 소유자를 선언한다(워커가 DB 를 쥐고 있으면 소유 락이 거부한다).
os.environ["ENGRAM_SEMANTIC_OWNER"] = "1"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from core.context.context_builder import build_system_prompt
from core.graph.semantic.context_ops import wiki_reminder_snippet

print("=" * 50)
print("1. SemanticGraph 상태")
print("=" * 50)
from core.graph.semantic import get_semantic_graph, run_sg_coro
sg = get_semantic_graph()
print(f"  enabled: {sg.enabled}")
if sg.enabled:
    run_sg_coro(sg._ensure_cache())
    print(f"  KGNode 캐시: {len(sg._cache_ids)}개")

print()
print("=" * 50)
print("2. _wiki_reminder_snippet 테스트")
print("=" * 50)

queries = [
    "GUI 설정창 구현",
    "Tauri 창 분기 GUI 옵션",
    "메모리 저장 경험 회상",
]
for q in queries:
    result = run_sg_coro(wiki_reminder_snippet(sg, q, top_k=3, threshold=0.35))
    print(f"  [{q}]")
    if result:
        for line in result.split("\n"):
            print(f"    {line}")
    else:
        print("    (결과 없음 — threshold 미달)")
    print()

print("=" * 50)
print("3. build_system_prompt wiki_reminder 섹션 확인")
print("=" * 50)
from core.graph.semantic.context_ops import LocalSemanticProvider
prompt = run_sg_coro(build_system_prompt(user_query="Tauri GUI 창 구현", semantic_provider=LocalSemanticProvider(sg)))
if "wiki_reminder" in prompt:
    start = prompt.index("<ctx:wiki_reminder>")
    end = prompt.index("</ctx:wiki_reminder>") + len("</ctx:wiki_reminder>")
    print(prompt[start:end])
else:
    print("  wiki_reminder 섹션 없음 (threshold 미달)")


