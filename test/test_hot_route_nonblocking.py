"""[AC8] 핫 경로(/health 등 HTTP 핸들러)의 모듈 경계를 넘는 동기 블로킹 전이 검사.

test_async_blocking_ratchet 은 async 함수 본문과 같은 모듈 헬퍼까지만 본다. B3(11-27 04:56)는
/health 가 다른 모듈의 semantic_status_snapshot -> check_bundled_model 을 불러 매 요청 manifest
해시/stat 을 한 것인데, 그 경계를 래칫이 못 봤다. 여기서는 핸들러가 부르는 core/ 동기 함수를
import 를 따라 전이적으로 따라가 Path IO 등 블로킹 호출을 찾는다.

- to_thread(f) / run_in_executor(..., f) 처럼 함수 참조를 넘기는 것은 Call 이 아니라 따라가지 않는다.
- 중첩 def 는 직접 호출될 때만 따라간다(스레드 워커로 넘기는 경우는 제외).
- 핸들러 자신의 직접 호출은 래칫 몫이라 보고하지 않는다(깊이 1 이상만).
- 자체 검증: 수정 전 구조를 합성 소스로 재현해 실패, 수정 후 구조는 통과함을 보인다.
"""
from __future__ import annotations

import ast
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER = "mcp_server.py"
# 핫 경로 = 헬스/상태 류 HTTP 핸들러. 이름으로 고정한다(새 핸들러는 여기에 추가).
# _http_sync_status 는 래칫 기준선에 있는 기존 빚(_load_sync_status 동기 호출)이라 갚은 뒤 추가한다.
HOT_ROUTES = ("_http_health",)
MAX_DEPTH = 8

_PATH_IO_ATTRS = {
    "stat", "is_file", "is_dir", "exists", "lstat", "iterdir", "glob", "rglob",
    "read_text", "read_bytes", "write_text", "write_bytes", "open", "mkdir", "unlink",
    "touch", "rename", "replace", "samefile",
}
_EXACT_BLOCKING = {
    "sqlite3.connect", "time.sleep", "os.system", "os.stat", "os.listdir", "os.scandir",
    "os.path.exists", "os.path.isfile", "os.path.isdir", "os.path.getsize",
    "subprocess.run", "subprocess.call", "subprocess.check_output", "subprocess.check_call",
    "subprocess.Popen", "shutil.copyfile", "shutil.rmtree",
}
_PREFIX_BLOCKING = ("urllib.request.", "requests.", "http.client.")
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _dotted(node) -> str | None:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


class Project:
    """소스 제공자(dict 덮어쓰기 -> 디스크) 위의 얕은 모듈 인덱스."""

    def __init__(self, overrides: dict[str, str] | None = None):
        self.overrides = overrides or {}
        self._trees: dict[str, ast.Module | None] = {}

    def source(self, rel: str) -> str | None:
        if rel in self.overrides:
            return self.overrides[rel]
        path = ROOT / rel
        return path.read_text(encoding="utf-8") if path.is_file() else None

    def tree(self, rel: str):
        if rel not in self._trees:
            src = self.source(rel)
            self._trees[rel] = ast.parse(src) if src is not None else None
        return self._trees[rel]

    def module_rel(self, module: str) -> str | None:
        base = module.replace(".", "/")
        for rel in (f"{base}.py", f"{base}/__init__.py"):
            if self.source(rel) is not None:
                return rel
        return None

    def top_defs(self, rel: str) -> dict[str, ast.AST]:
        tree = self.tree(rel)
        out: dict[str, ast.AST] = {}
        for n in (tree.body if tree else []):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                out[n.name] = n
        return out

    @staticmethod
    def imports(scope_nodes) -> dict[str, tuple[str, str | None]]:
        """이름 -> (모듈, 속성|None). scope_nodes 안의 모든 import 문(함수 안 포함)."""
        out: dict[str, tuple[str, str | None]] = {}
        for root in scope_nodes:
            for n in ast.walk(root):
                if isinstance(n, ast.Import):
                    for a in n.names:
                        if a.asname:
                            out[a.asname] = (a.name, None)
                        else:
                            out[a.name.split(".")[0]] = (a.name.split(".")[0], None)
                elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
                    for a in n.names:
                        out[a.asname or a.name] = (n.module, a.name)
        return out

    def find_function(self, module: str, name: str, depth: int = 0):
        """(상대경로, 함수 노드)|None. 재수출(from x import name)은 3단계까지 따라간다."""
        rel = self.module_rel(module)
        if rel is None or not rel.startswith("core/"):
            return None
        node = self.top_defs(rel).get(name)
        if isinstance(node, ast.FunctionDef):
            return rel, node
        if node is None and depth < 3:
            target = self.imports([self.tree(rel)]).get(name)
            if target and target[1]:
                return self.find_function(target[0], target[1], depth + 1)
        return None


def _body_nodes(fn):
    nested: dict[str, ast.AST] = {}
    out = []
    stack = list(reversed(fn.body))
    while stack:
        n = stack.pop()
        if isinstance(n, _SCOPES):
            if isinstance(n, ast.FunctionDef):
                nested[n.name] = n
            continue
        out.append(n)
        stack.extend(reversed(list(ast.iter_child_nodes(n))))
    return out, nested


def _blocking_name(call: ast.Call, imports) -> str | None:
    func = call.func
    if isinstance(func, ast.Attribute) and func.attr in _PATH_IO_ATTRS:
        return "." + func.attr
    raw = _dotted(func)
    if raw is None:
        return None
    head, _, rest = raw.partition(".")
    if head in imports:
        mod, attr = imports[head]
        full = mod if attr is None else f"{mod}.{attr}"
        raw = f"{full}.{rest}" if rest else full
    if raw in _EXACT_BLOCKING or raw.startswith(_PREFIX_BLOCKING):
        return raw
    if raw == "open" and "open" not in imports:
        return "open"
    return None


def trace(project: Project, rel: str, fn, cls, chain, seen, found):
    """fn(동기)의 본문을 검사하고 호출을 따라 내려가며 블로킹 호출을 found 에 모은다."""
    if len(chain) > MAX_DEPTH:
        return
    nodes, nested = _body_nodes(fn)
    imports = project.imports([project.tree(rel), fn])
    methods = {}
    if cls is not None:
        methods = {m.name: m for m in cls.body if isinstance(m, ast.FunctionDef)}
    module_defs = project.top_defs(rel)
    by_method: dict[str, list] = {}
    for d in module_defs.values():
        if isinstance(d, ast.ClassDef):
            for m in d.body:
                if isinstance(m, ast.FunctionDef):
                    by_method.setdefault(m.name, []).append((d, m))

    def descend(target_rel, target_fn, target_cls, label):
        key = (target_rel, target_fn.name, target_fn.lineno)
        if key in seen:
            return
        seen.add(key)
        trace(project, target_rel, target_fn, target_cls, chain + [label], seen, found)

    for n in nodes:
        if not isinstance(n, ast.Call):
            continue
        name = _blocking_name(n, imports)
        if name:
            found.append((tuple(chain), name))
            continue
        f = n.func
        if isinstance(f, ast.Name):
            if f.id in nested:
                descend(rel, nested[f.id], cls, f"{rel}:{f.id}")
            elif f.id in imports and imports[f.id][1]:
                hit = project.find_function(imports[f.id][0], imports[f.id][1])
                if hit:
                    descend(hit[0], hit[1], None, f"{hit[0]}:{hit[1].name}")
            elif isinstance(module_defs.get(f.id), ast.FunctionDef):
                descend(rel, module_defs[f.id], None, f"{rel}:{f.id}")
        elif isinstance(f, ast.Attribute):
            recv = f.value
            if isinstance(recv, ast.Name) and recv.id in ("self", "cls") and f.attr in methods:
                descend(rel, methods[f.attr], cls, f"{rel}:{cls.name}.{f.attr}")
            elif isinstance(recv, ast.Name) and recv.id in imports:
                mod, attr = imports[recv.id]
                hit = project.find_function(mod if attr is None else f"{mod}.{attr}", f.attr)
                if hit:
                    descend(hit[0], hit[1], None, f"{hit[0]}:{f.attr}")
            elif f.attr in by_method:
                for c, m in by_method[f.attr]:
                    descend(rel, m, c, f"{rel}:{c.name}.{m.name}")


def hot_route_violations(project: Project, routes=HOT_ROUTES, server: str = SERVER):
    """[(핸들러, 호출 체인, 블로킹 호출)] — 핸들러가 부르는 core/ 동기 함수 안의 블로킹."""
    tree = project.tree(server)
    module_defs = project.top_defs(server)
    result = []
    for n in tree.body:
        if not (isinstance(n, ast.AsyncFunctionDef) and n.name in routes):
            continue
        found: list = []
        seen: set = set()
        imports = project.imports([tree, n])
        nodes, _ = _body_nodes(n)
        for call in nodes:
            if not isinstance(call, ast.Call):
                continue
            f = call.func
            hit = None
            if isinstance(f, ast.Name):
                if f.id in imports and imports[f.id][1]:
                    hit = project.find_function(imports[f.id][0], imports[f.id][1])
                elif isinstance(module_defs.get(f.id), ast.FunctionDef):
                    hit = (server, module_defs[f.id])
            elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in imports:
                mod, attr = imports[f.value.id]
                hit = project.find_function(mod if attr is None else f"{mod}.{attr}", f.attr)
            if hit:
                key = (hit[0], hit[1].name, hit[1].lineno)
                if key not in seen:
                    seen.add(key)
                    trace(project, hit[0], hit[1], None, [f"{hit[0]}:{hit[1].name}"], seen, found)
        result.extend((n.name, chain, name) for chain, name in found)
    return result


# -- 합성 소스: 수정 전/후 구조 재현 ---------------------------------------------
_SERVER = '''
import asyncio

@engramMCP.custom_route("/health", methods=["GET"])
async def _http_health(request):
    from core.graph.semantic.sg import semantic_status_snapshot
    return {"semantic": semantic_status_snapshot()}

@engramMCP.custom_route("/api/sync/status", methods=["GET"])
async def _http_sync_status(request):
    return await asyncio.to_thread(_load)
'''
_MANIFEST_BEFORE = '''
import json

def manifest_sha256(path):
    return path.read_bytes()

def check_bundled_model(model_dir, expected=None):
    check = json.loads((model_dir / "check.json").read_text(encoding="utf-8"))
    manifest_sha256(model_dir / "manifest.json")
    return (model_dir / "model.bin").stat().st_size == check["size"], ""
'''
_SG_BEFORE = '''
import sys
from pathlib import Path
from core.install.mm import check_bundled_model

def semantic_status_snapshot():
    model_dir = Path(sys._MEIPASS) / "resource"
    valid, reason = check_bundled_model(model_dir)
    return {"valid": valid}
'''
_MANIFEST_AFTER = _MANIFEST_BEFORE + '''
_CACHE = {}

def cached_bundled_model_check(model_dir, expected=None):
    return _CACHE.get((str(model_dir), expected))
'''
_SG_AFTER = '''
import sys
from pathlib import Path
from core.install.mm import cached_bundled_model_check

def semantic_status_snapshot():
    model_dir = Path(sys._MEIPASS) / "resource"
    return {"cached": cached_bundled_model_check(model_dir)}
'''


def _synthetic(sg: str, manifest: str) -> Project:
    return Project({SERVER: _SERVER, "core/graph/semantic/sg.py": sg, "core/install/mm.py": manifest})


class ScannerSelfTests(unittest.TestCase):
    def test_pre_fix_shape_is_flagged_across_module_boundaries(self):
        found = hot_route_violations(_synthetic(_SG_BEFORE, _MANIFEST_BEFORE))
        self.assertTrue(found)
        handlers = {h for h, _, _ in found}
        self.assertEqual(handlers, {"_http_health"})
        targets = {name for _, _, name in found}
        self.assertTrue({".read_text", ".stat", ".read_bytes"} <= targets, targets)
        chain = next(c for _, c, name in found if name == ".stat")
        self.assertEqual(chain[0], "core/graph/semantic/sg.py:semantic_status_snapshot")
        self.assertEqual(chain[-1], "core/install/mm.py:check_bundled_model")

    def test_cache_only_shape_passes(self):
        self.assertEqual(hot_route_violations(_synthetic(_SG_AFTER, _MANIFEST_AFTER)), [])

    def test_thread_worker_reference_is_not_followed(self):
        sg = _SG_AFTER + (
            "\ndef kick(m):\n    import threading\n    def _w():\n        m.read_text()\n"
            "    threading.Thread(target=_w).start()\n"
        )
        server = _SERVER.replace("semantic_status_snapshot()}", "semantic_status_snapshot(), 'k': kick(1)}")
        server = server.replace("import semantic_status_snapshot", "import semantic_status_snapshot, kick")
        project = Project({SERVER: server, "core/graph/semantic/sg.py": sg, "core/install/mm.py": _MANIFEST_AFTER})
        self.assertEqual(hot_route_violations(project), [])

    def test_pre_fix_commit_is_flagged_when_still_available(self):
        """수정 전 커밋의 실제 파일을 git show 로 읽어 같은 스캐너에 넣는다."""
        files = ("mcp_server.py", "core/graph/semantic/semantic_graph.py", "core/install/model_manifest.py")
        sources = {}
        for rel in files:
            done = subprocess.run(
                ["git", "show", f"HEAD:{rel}"], cwd=ROOT, capture_output=True, text=True,
                encoding="utf-8", timeout=60,
            )
            if done.returncode != 0:
                self.skipTest("git history unavailable")
            sources[rel] = done.stdout
        if "prime_bundled_model_check" in sources["core/install/model_manifest.py"]:
            self.skipTest("HEAD already contains the fix; the synthetic pre-fix test covers the shape")
        found = hot_route_violations(Project(sources))
        self.assertIn("check_bundled_model", " ".join(c for _, chain, _ in found for c in chain))


class HotRouteTests(unittest.TestCase):
    def test_hot_routes_exist_as_async_handlers(self):
        project = Project()
        names = {n.name for n in project.tree(SERVER).body if isinstance(n, ast.AsyncFunctionDef)}
        self.assertTrue(set(HOT_ROUTES) <= names, set(HOT_ROUTES) - names)

    def test_hot_routes_reach_no_blocking_core_function(self):
        found = hot_route_violations(Project())
        report = "\n".join(f"{h}: {' -> '.join(c)} :: {name}" for h, c, name in found)
        self.assertEqual(found, [], "핫 경로가 이벤트 루프에서 블로킹 호출에 닿는다:\n" + report)


if __name__ == "__main__":
    unittest.main()
