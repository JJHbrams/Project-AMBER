"""
Knowledge Graph — Zettelkasten + GraphDB 레이어
D:\\intel_engram\\docs\\ 의 마크다운 파일을 노드/엣지로 관리.

노드 타입: concept | project | research | reference | fleeting | moc | person | tool
엣지 타입: links | supports | contradicts | part_of | follows | inspired_by | implements | references
"""

from __future__ import annotations

import re
import json
import logging
import os
import sqlite3
import threading
from pathlib import Path
from datetime import datetime
from collections import deque
from typing import Optional

import yaml  # PyYAML (requirements.txt에 있음)

from core.storage.db import get_connection

# ── 타입 정의 ─────────────────────────────────────────────

NODE_TYPES = {"concept", "project", "research", "reference", "fleeting", "moc", "person", "tool"}
EDGE_TYPES = {"links", "supports", "contradicts", "part_of", "follows", "inspired_by", "implements", "references"}

_SYNC_VAULT_LOCK = threading.Lock()

logger = logging.getLogger(__name__)


def _same_file(a: Path, b: Path) -> bool:
    """대소문자만 바뀐 이름 변경(Windows)도 같은 파일로 본다."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(str(a)) == os.path.normcase(str(b))


def _same_rel_path(a: str | None, b: str | None) -> bool:
    return bool(a and b) and os.path.normcase(a) == os.path.normcase(b)

NODE_TYPE_DIRS = {
    "concept":   "concepts",
    "project":   "projects",
    "research":  "research",
    "reference": "references",
    "moc":       "moc",
    "person":    "people",
    "tool":      "tools",
    "fleeting":  "_inbox",
}

NODE_COLORS = {
    "concept":   "#7c6af7",
    "project":   "#4ecdc4",
    "research":  "#f9ca24",
    "reference": "#95a5a6",
    "fleeting":  "#a29bfe",
    "moc":       "#f0932b",
    "person":    "#fd79a8",
    "tool":      "#00b894",
}

# 위키 콘텐츠가 아닌 경로 — sync/lint 스캔에서 공통으로 제외
IGNORE_DIR_NAMES = {
    "_templates",
    "$RECYCLE.BIN",
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
}


def iter_wiki_md_files(vault_path: Path):
    """vault_path 하위 .md 파일 중 위키 콘텐츠가 아닌 경로(IGNORE_DIR_NAMES)를 제외하고 순회."""
    for p in vault_path.rglob("*.md"):
        if IGNORE_DIR_NAMES & set(p.parts):
            continue
        yield p


def vault_key(vault_path) -> str:
    """kg_nodes.vault_path 에 저장·비교할 정규화 키.

    같은 볼트를 가리키는 서로 다른 표기(대소문자, 상대경로, 끝 구분자, 심볼릭)가
    다른 볼트로 취급되면 sync 가 서로의 노드를 지운다. 저장 시점과 조회 시점이
    반드시 같은 함수를 거치게 해서 그걸 막는다."""
    try:
        return str(Path(vault_path).resolve())
    except OSError:
        return str(vault_path)


# ── 스키마 초기화 ─────────────────────────────────────────

KG_SCHEMA = """
CREATE TABLE IF NOT EXISTS kg_nodes (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    path        TEXT,
    type        TEXT NOT NULL DEFAULT 'concept'
                CHECK (type IN ('concept','project','research','reference','fleeting','moc','person','tool')),
    tags        TEXT NOT NULL DEFAULT '[]',
    summary     TEXT NOT NULL DEFAULT '',
    vault_path  TEXT NOT NULL DEFAULT '',
    source_mtime REAL NOT NULL DEFAULT 0,
    created_at  TEXT DEFAULT (datetime('now','localtime')),
    updated_at  TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS kg_edges (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    from_id     TEXT NOT NULL REFERENCES kg_nodes(id) ON DELETE CASCADE,
    to_id       TEXT NOT NULL REFERENCES kg_nodes(id) ON DELETE CASCADE,
    rel_type    TEXT NOT NULL DEFAULT 'links'
                CHECK (rel_type IN ('links','supports','contradicts','part_of','follows','inspired_by','implements','references')),
    context     TEXT NOT NULL DEFAULT '',
    weight      REAL NOT NULL DEFAULT 1.0,
    created_at  TEXT DEFAULT (datetime('now','localtime')),
    UNIQUE (from_id, to_id, rel_type)
);

CREATE INDEX IF NOT EXISTS idx_kg_nodes_type ON kg_nodes(type);
CREATE INDEX IF NOT EXISTS idx_kg_nodes_title ON kg_nodes(title);
CREATE INDEX IF NOT EXISTS idx_kg_nodes_vault_path ON kg_nodes(vault_path, path);
CREATE INDEX IF NOT EXISTS idx_kg_edges_from ON kg_edges(from_id);
CREATE INDEX IF NOT EXISTS idx_kg_edges_to ON kg_edges(to_id);
"""


def initialize_kg_tables():
    conn = get_connection()
    with conn:
        conn.executescript(KG_SCHEMA)
        # 마이그레이션: kg_nodes.source_mtime 컬럼이 없으면 추가 (증분 sync용)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(kg_nodes)").fetchall()]
        if "source_mtime" not in cols:
            conn.execute("ALTER TABLE kg_nodes ADD COLUMN source_mtime REAL NOT NULL DEFAULT 0")

        # 마이그레이션: vault_path 정규화 + 빈 값 backfill.
        # 다중 볼트에서 prune/증분판단이 vault_path 로 필터링되므로, 표기가 어긋난
        # 값이나 빈 값이 남아 있으면 그 노드는 영구히 어느 볼트에도 속하지 않게 된다.
        raw_vaults = [
            r[0] for r in conn.execute(
                "SELECT DISTINCT vault_path FROM kg_nodes WHERE vault_path != ''"
            ).fetchall()
        ]
        for raw in raw_vaults:
            norm = vault_key(raw)
            if norm != raw:
                conn.execute(
                    "UPDATE kg_nodes SET vault_path=? WHERE vault_path=?", (norm, raw)
                )
        # 볼트가 하나뿐인 기존 DB 라면 vault_path 가 비어 있는 노드는 그 볼트 소속이다.
        # 볼트가 여럿이면 판별할 수 없으므로 손대지 않는다.
        normalized = {vault_key(r) for r in raw_vaults}
        if len(normalized) == 1:
            conn.execute(
                "UPDATE kg_nodes SET vault_path=? WHERE vault_path=''",
                (next(iter(normalized)),),
            )
    conn.close()


# ── 슬러그 생성 ───────────────────────────────────────────

def _slugify(title: str) -> str:
    slug = title.lower()
    slug = re.sub(r"[^\w\s가-힣-]", "", slug)
    slug = re.sub(r"[\s_]+", "-", slug.strip())
    return slug[:80]


# ── 마크다운 파싱 ─────────────────────────────────────────

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+?)(?:#[^\]|]*)?(?:\|[^\]]+)?\]\]")
_HASHTAG_RE = re.compile(r"(?<!\w)#([a-zA-Z가-힣][a-zA-Z0-9가-힣_-]*)")
_FIRST_PARA_RE = re.compile(r"^#+\s.*?\n+([\s\S]*?)(?:\n\n|\Z)", re.MULTILINE)


def parse_markdown(text: str, filepath: Path | None = None) -> dict:
    """마크다운에서 frontmatter, wikilinks, tags, summary 추출"""
    fm = {}
    body = text

    m = _FRONTMATTER_RE.match(text)
    if m:
        try:
            fm = yaml.safe_load(m.group(1)) or {}
        except yaml.YAMLError:
            fm = {}
        body = text[m.end():]

    # wikilinks
    wikilinks = list(dict.fromkeys(_WIKILINK_RE.findall(body)))

    # tags: frontmatter 우선, body에서 보완
    tags = list(fm.get("tags", []))
    body_tags = _HASHTAG_RE.findall(body)
    for t in body_tags:
        if t not in tags:
            tags.append(t)

    # summary: frontmatter summary > 첫 비어있지 않은 텍스트 문단
    summary = fm.get("summary", "")
    if not summary:
        mp = _FIRST_PARA_RE.search(body)
        if mp:
            summary = mp.group(1).strip()[:200]
        else:
            # 첫 200자
            clean = re.sub(r"[#*`>\[\]\(\)_]", "", body).strip()
            summary = clean[:200]

    title = fm.get("title", "")
    if not title and filepath:
        title = filepath.stem.replace("-", " ").replace("_", " ").title()

    return {
        "id": fm.get("id", _slugify(title) if title else None),
        "title": title,
        "type": fm.get("type") or fm.get("note_type", "concept"),
        "tags": tags,
        "summary": summary,
        "links": list(fm.get("links", [])) + wikilinks,
        "relations": _parse_relations(fm.get("relations")),
        "frontmatter": fm,
    }


# frontmatter relations 로 만든 엣지 표식 — 재sync 때 이것만 지우고 다시 만든다.
# kg_link_nodes 로 넣은 수동 엣지는 이 표식이 없으므로 보존된다.
FM_EDGE_MARK = "[fm]"


def _parse_relations(raw) -> list[dict]:
    """frontmatter `relations: [{to, rel, context?}]` → 타입 엣지 명세. links 는 wikilink 경로가 담당."""
    out = []
    if not isinstance(raw, list):
        return out
    for r in raw:
        if not isinstance(r, dict):
            continue
        to = str(r.get("to") or "").strip()
        rel = str(r.get("rel") or "").strip()
        if not to or rel not in EDGE_TYPES or rel == "links":
            continue
        out.append({"to": to, "rel": rel, "context": str(r.get("context") or "").strip()})
    return out


def build_frontmatter(title: str, note_type: str, tags: list, links: list, summary: str = "", extra: dict | None = None) -> str:
    """노트 생성 시 frontmatter YAML 빌드"""
    today = datetime.now().strftime("%Y-%m-%d")
    fm: dict = {
        "id": _slugify(title),
        "title": title,
        "note_type": note_type,
        "created": today,
        "updated": today,
    }
    if tags:
        fm["tags"] = tags
    if links:
        fm["links"] = links
    if summary:
        fm["summary"] = summary
    if extra:
        fm.update(extra)
    return "---\n" + yaml.dump(fm, allow_unicode=True, default_flow_style=False) + "---\n\n"


_FM_BLOCK_RE = re.compile(r"\A(---[ \t]*\n)(.*?)(\n---[ \t]*\n)", re.DOTALL)
_FM_UPDATED_RE = re.compile(r"^updated:.*$", re.MULTILINE)


def touch_frontmatter_updated(text: str, today: str | None = None) -> str:
    """frontmatter의 updated를 오늘 날짜로 갱신한다. 없으면 추가한다.

    frontmatter 블록이 아예 없는 문서는 손대지 않는다 — 본문에 우연히 있는
    'updated:' 라인을 건드리지 않기 위해 치환 범위를 블록 안으로 제한한다.
    """
    today = today or datetime.now().strftime("%Y-%m-%d")
    m = _FM_BLOCK_RE.match(text)
    if not m:
        return text

    head, body, tail = m.group(1), m.group(2), m.group(3)
    if _FM_UPDATED_RE.search(body):
        body = _FM_UPDATED_RE.sub(f"updated: {today}", body, count=1)
    else:
        body = body.rstrip("\n") + f"\nupdated: {today}"
    return head + body + tail + text[m.end():]


# ── KnowledgeGraph 클래스 ────────────────────────────────

class KnowledgeGraph:
    """Zettelkasten 지식 그래프 — SQLite 기반"""

    def __init__(self):
        initialize_kg_tables()

    # ── 노드 ──────────────────────────────────────────────

    def add_node(self, title: str, note_type: str = "concept", tags: list | None = None,
                 summary: str = "", path: str = "", vault_path: str = "",
                 node_id: str | None = None, source_mtime: float = 0.0) -> str:
        nid = node_id or _slugify(title)
        conn = get_connection()
        with conn:
            conn.execute(
                """
                INSERT INTO kg_nodes (id, title, path, type, tags, summary, vault_path, source_mtime)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title=excluded.title, path=excluded.path, type=excluded.type,
                    tags=excluded.tags, summary=excluded.summary, vault_path=excluded.vault_path,
                    source_mtime=excluded.source_mtime,
                    updated_at=datetime('now','localtime')
                """,
                (nid, title, path, note_type, json.dumps(tags or [], ensure_ascii=False),
                 summary, vault_path, source_mtime),
            )
        conn.close()
        return nid

    def get_path_mtimes(self, vault_path: Path) -> dict[str, float]:
        """rel_path -> source_mtime 매핑을 한 번의 쿼리로 반환한다 (증분 sync 판단용).

        vault_path 로 범위를 좁힌다 — 볼트가 여럿일 때 상대경로는 볼트 간에 겹칠 수
        있어서, 섞으면 다른 볼트의 mtime 을 보고 "안 바뀐 파일"로 오판해 sync 를 건너뛴다."""
        conn = get_connection()
        rows = conn.execute(
            "SELECT path, source_mtime FROM kg_nodes WHERE path != '' AND vault_path = ?",
            (vault_key(vault_path),),
        ).fetchall()
        conn.close()
        return {r[0]: (r[1] or 0.0) for r in rows}

    def get_node(self, identifier: str) -> dict | None:
        """id 또는 title로 노드 조회"""
        conn = get_connection()
        row = conn.execute(
            "SELECT * FROM kg_nodes WHERE id=? OR lower(title)=lower(?)",
            (identifier, identifier),
        ).fetchone()
        conn.close()
        if not row:
            return None
        return self._row_to_dict(row)

    def delete_node(self, node_id: str) -> bool:
        conn = get_connection()
        with conn:
            cur = conn.execute("DELETE FROM kg_nodes WHERE id=?", (node_id,))
        conn.close()
        return cur.rowcount > 0

    def prune_missing(self, vault_path: Path) -> list[str]:
        """path가 더 이상 디스크에 없는 노드를 DB에서 제거 (파일 이동/삭제 후 고아 노드 정리).
        vault_path는 sync_file에 넘긴 것과 동일한 루트(보통 docs/)여야 한다.

        해당 볼트에 속한 노드만 검사한다 — 필터가 없으면 볼트 A 를 sync 할 때 볼트 B
        노드의 상대경로를 A 기준으로 확인하고 없다는 이유로 전부 지워버린다."""
        conn = get_connection()
        rows = conn.execute(
            "SELECT id, path FROM kg_nodes WHERE vault_path = ?", (vault_key(vault_path),)
        ).fetchall()
        conn.close()
        pruned = []
        for row in rows:
            rel_path = row["path"]
            node_id = row["id"]
            if not rel_path:
                continue
            if not (vault_path / rel_path).exists():
                self.delete_node(node_id)
                pruned.append(node_id)
        return pruned

    def list_nodes(self, note_type: str | None = None, tag: str | None = None,
                   limit: int = 50) -> list[dict]:
        conn = get_connection()
        if note_type and tag:
            rows = conn.execute(
                "SELECT * FROM kg_nodes WHERE type=? AND tags LIKE ? ORDER BY updated_at DESC LIMIT ?",
                (note_type, f'%"{tag}"%', limit),
            ).fetchall()
        elif note_type:
            rows = conn.execute(
                "SELECT * FROM kg_nodes WHERE type=? ORDER BY updated_at DESC LIMIT ?",
                (note_type, limit),
            ).fetchall()
        elif tag:
            rows = conn.execute(
                "SELECT * FROM kg_nodes WHERE tags LIKE ? ORDER BY updated_at DESC LIMIT ?",
                (f'%"{tag}"%', limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM kg_nodes ORDER BY updated_at DESC LIMIT ?", (limit,)
            ).fetchall()
        conn.close()
        return [self._row_to_dict(r) for r in rows]

    def search_nodes(self, query: str, limit: int = 10) -> list[dict]:
        """제목/요약/태그 전문 검색"""
        q = f"%{query}%"
        conn = get_connection()
        rows = conn.execute(
            """
            SELECT * FROM kg_nodes
            WHERE title LIKE ? OR summary LIKE ? OR tags LIKE ?
            ORDER BY
                CASE WHEN lower(title) LIKE lower(?) THEN 0 ELSE 1 END,
                updated_at DESC
            LIMIT ?
            """,
            (q, q, q, q, limit),
        ).fetchall()
        conn.close()
        return [self._row_to_dict(r) for r in rows]

    # ── 엣지 ──────────────────────────────────────────────

    def add_edge(self, from_id: str, to_id: str, rel_type: str = "links",
                 context: str = "", weight: float = 1.0) -> bool:
        if from_id == to_id:
            return False
        conn = get_connection()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO kg_edges (from_id, to_id, rel_type, context, weight)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (from_id, to_id, rel_type, context, weight),
                )
            return True
        except Exception:
            return False
        finally:
            conn.close()

    def remove_edge(self, from_id: str, to_id: str, rel_type: str | None = None) -> bool:
        conn = get_connection()
        with conn:
            if rel_type:
                cur = conn.execute(
                    "DELETE FROM kg_edges WHERE from_id=? AND to_id=? AND rel_type=?",
                    (from_id, to_id, rel_type),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM kg_edges WHERE from_id=? AND to_id=?",
                    (from_id, to_id),
                )
        conn.close()
        return cur.rowcount > 0

    def get_edges(self, node_id: str) -> dict:
        """노드의 모든 엣지 (outgoing + incoming)"""
        conn = get_connection()
        out_rows = conn.execute(
            """
            SELECT e.*, n.title as to_title, n.type as to_type
            FROM kg_edges e JOIN kg_nodes n ON e.to_id=n.id
            WHERE e.from_id=?
            """,
            (node_id,),
        ).fetchall()
        in_rows = conn.execute(
            """
            SELECT e.*, n.title as from_title, n.type as from_type
            FROM kg_edges e JOIN kg_nodes n ON e.from_id=n.id
            WHERE e.to_id=?
            """,
            (node_id,),
        ).fetchall()
        conn.close()
        return {
            "outgoing": [dict(r) for r in out_rows],
            "incoming": [dict(r) for r in in_rows],
        }

    def get_neighbors(self, identifier: str, hops: int = 1, direction: str = "both") -> list[dict]:
        """BFS로 N홉 이내 이웃 노드 반환"""
        node = self.get_node(identifier)
        if not node:
            return []
        start_id = node["id"]

        visited = {start_id}
        queue = deque([(start_id, 0)])
        results = []

        conn = get_connection()
        while queue:
            cur_id, depth = queue.popleft()
            if depth >= hops:
                continue

            neighbors = []
            if direction in ("out", "both"):
                rows = conn.execute(
                    "SELECT to_id, rel_type FROM kg_edges WHERE from_id=?", (cur_id,)
                ).fetchall()
                neighbors += [(r["to_id"], r["rel_type"], "→") for r in rows]
            if direction in ("in", "both"):
                rows = conn.execute(
                    "SELECT from_id, rel_type FROM kg_edges WHERE to_id=?", (cur_id,)
                ).fetchall()
                neighbors += [(r["from_id"], r["rel_type"], "←") for r in rows]

            for nid, rel_type, direction_sym in neighbors:
                if nid not in visited:
                    visited.add(nid)
                    row = conn.execute("SELECT * FROM kg_nodes WHERE id=?", (nid,)).fetchone()
                    if row:
                        d = self._row_to_dict(row)
                        d["rel_type"] = rel_type
                        d["direction"] = direction_sym
                        d["hop"] = depth + 1
                        results.append(d)
                    queue.append((nid, depth + 1))
        conn.close()
        return results

    # ── 전체 그래프 덤프 (시각화용) ───────────────────────

    def dump_graph(self) -> tuple[list[dict], list[dict]]:
        conn = get_connection()
        nodes = [self._row_to_dict(r) for r in conn.execute("SELECT * FROM kg_nodes").fetchall()]
        edges = [dict(r) for r in conn.execute("SELECT * FROM kg_edges").fetchall()]
        conn.close()
        return nodes, edges

    # ── 마크다운 파일 → 노드 동기화 ──────────────────────

    def sync_file(self, filepath: Path, vault_path: Path, source_mtime: float | None = None) -> str | None:
        """단일 마크다운 파일을 DB에 동기화. 노드 id 반환.

        source_mtime을 호출자가 이미 stat()했다면 그대로 전달해 중복 stat을 피할 수 있다.
        """
        try:
            text = filepath.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            return None

        parsed = parse_markdown(text, filepath)
        title = parsed["title"]
        if not title:
            return None

        if source_mtime is None:
            try:
                source_mtime = filepath.stat().st_mtime
            except OSError:
                source_mtime = 0.0

        rel_path = str(filepath.relative_to(vault_path))
        vkey = vault_key(vault_path)
        nid_wanted = parsed["id"]
        conn = get_connection()
        # kg_nodes.id 는 볼트를 가리지 않고 유일하다 — 주인도 볼트 구분 없이 찾는다.
        owner = conn.execute(
            "SELECT path, vault_path FROM kg_nodes WHERE id=?", (nid_wanted,)
        ).fetchone()
        conn.close()
        if owner and owner["path"]:
            owner_file = Path(owner["vault_path"] or vkey) / owner["path"]
            if not _same_file(owner_file, filepath) and self._file_declares_id(owner_file, nid_wanted):
                # 같은 id 를 다른 살아있는 파일이 이미 쥐고 있다. 덮어쓰면 두 파일이 sync 마다
                # 노드를 번갈아 빼앗고, 매번 "새 파일"로 잡혀 전체 링크 해석·재임베딩이 돈다.
                logger.warning(
                    "kg sync: id '%s' 중복 — %s 는 건너뜀 (노드 주인: %s)", nid_wanted, filepath, owner_file
                )
                # 이 파일이 예전에 다른 id 로 갖던 행은 정리한다 — 남으면 옛 내용이 노드로 남는다.
                self._drop_other_rows_for_path(rel_path, vkey, keep_id=None)
                return None

        nid = self.add_node(
            title=title,
            note_type=parsed["type"] if parsed["type"] in NODE_TYPES else "concept",
            tags=parsed["tags"],
            summary=parsed["summary"],
            path=rel_path,
            vault_path=vkey,
            node_id=nid_wanted,
            source_mtime=source_mtime,
        )
        # 파일 하나엔 노드 하나. frontmatter id 가 바뀌면 옛 id 행이 같은 경로로 남아
        # get_path_mtimes 가 옛 mtime 을 보고 이 파일을 sync 마다 다시 읽었다.
        self._drop_other_rows_for_path(rel_path, vkey, keep_id=nid)
        return nid

    @staticmethod
    def _drop_other_rows_for_path(rel_path: str, vkey: str, keep_id: str | None) -> None:
        conn = get_connection()
        try:
            stale = [
                r[0]
                for r in conn.execute(
                    "SELECT id FROM kg_nodes WHERE path=? AND vault_path=?", (rel_path, vkey)
                ).fetchall()
                if r[0] != keep_id
            ]
            if not stale:
                return
            with conn:
                for old_id in stale:
                    if keep_id:
                        # id 가 바뀐 파일 — 사람이 단 엣지는 새 id 로 옮기고 지운다(CASCADE 로 사라지지 않게).
                        conn.execute("UPDATE OR IGNORE kg_edges SET from_id=? WHERE from_id=?", (keep_id, old_id))
                        conn.execute("UPDATE OR IGNORE kg_edges SET to_id=? WHERE to_id=?", (keep_id, old_id))
                    conn.execute("DELETE FROM kg_nodes WHERE id=?", (old_id,))
        finally:
            conn.close()

    @staticmethod
    def _file_declares_id(filepath: Path, node_id: str) -> bool:
        try:
            text = filepath.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return False
        parsed = parse_markdown(text, filepath)
        return bool(parsed["title"]) and parsed["id"] == node_id

    def sync_vault(self, docs_dir: Path, lock_timeout: float = 240.0, should_cancel=None) -> dict:
        """볼트를 mtime 증분으로 SQLite 에 동기화한다. MCP kg_sync·watcher·세션 후 sync 의 공용 경로.

        한 프로세스 안에서는 한 번에 하나만 돈다 — 겹친 전체 sync 들이 서로의 쓰기 락을
        기다리며 한 시간씩 늘어졌다(2026-10-19 kg-watcher). 앞선 sync 가 lock_timeout 안에
        안 끝나면 기다리던 스레드를 쌓지 않고 busy 로 돌려준다.

        should_cancel 이 True 를 돌려주면 파일 사이에서 멈추고 cancelled=True 로 돌려준다.
        파일별 mtime 이 그때까지 기록되므로 다음 실행은 멈춘 곳부터 이어진다. 이미 반영한
        파일의 링크는 멈춰도 해석한다 — 건너뛰면 mtime 은 최신이라 다음 실행이 그 파일을
        다시 보지 않아 엣지가 영영 빠진다."""
        if not _SYNC_VAULT_LOCK.acquire(timeout=lock_timeout):
            return {"synced": 0, "skipped": 0, "unchanged": 0, "pruned": [], "busy": True}
        try:
            existing_mtimes = self.get_path_mtimes(docs_dir)

            synced = skipped = unchanged = 0
            added_new = False
            cancelled = False
            changed_paths: set[str] = set()
            for f in iter_wiki_md_files(docs_dir):
                if should_cancel is not None and should_cancel():
                    cancelled = True
                    break
                rel_path = str(f.relative_to(docs_dir))
                try:
                    mtime = f.stat().st_mtime
                except OSError:
                    continue

                if existing_mtimes.get(rel_path, 0.0) >= mtime:
                    unchanged += 1
                    continue

                nid = self.sync_file(f, docs_dir, source_mtime=mtime)
                if nid:
                    synced += 1
                    changed_paths.add(rel_path)
                    added_new = added_new or rel_path not in existing_mtimes
                else:
                    skipped += 1

            # 새 노드가 생기면 그 노드를 가리키던 기존 파일의 링크가 이제야 풀린다.
            # 바뀐 파일만 재해석하면 대상보다 먼저 sync 된 링크는 영영 엣지가 되지 않는다.
            if changed_paths:
                self.resolve_links(docs_dir, restrict_to_paths=None if added_new else changed_paths)
            if cancelled:
                # 볼트를 끝까지 보지 않았으니 "없는 파일" 판정은 하지 않는다.
                return {"synced": synced, "skipped": skipped, "unchanged": unchanged, "pruned": [], "cancelled": True}
            pruned = self.prune_missing(docs_dir)
            return {"synced": synced, "skipped": skipped, "unchanged": unchanged, "pruned": pruned}
        finally:
            _SYNC_VAULT_LOCK.release()

    def resolve_links(self, vault_path: Path, restrict_to_paths: set[str] | None = None):
        """마크다운 wikilinks를 파싱해 kg_edges에 반영.

        restrict_to_paths가 주어지면 그 상대경로에 해당하는 파일들의 outgoing 'links'
        엣지만 제거·재생성한다(증분 sync용, 나머지 노드의 기존 엣지는 그대로 유지).
        None이면 기존처럼 전체 재생성(하위호환)."""
        if restrict_to_paths is not None:
            md_files = [
                f for f in iter_wiki_md_files(vault_path)
                if str(f.relative_to(vault_path)) in restrict_to_paths
            ]
        else:
            md_files = list(iter_wiki_md_files(vault_path))

        parsed_by_from_id: dict = {}
        source_paths: dict[str, str] = {}
        for f in md_files:
            try:
                text = f.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            parsed = parse_markdown(text, f)
            from_id = parsed["id"]
            if from_id:
                parsed_by_from_id.setdefault(from_id, []).append((parsed, str(f.relative_to(vault_path))))

        conn = get_connection()
        node_paths = {
            r[0]: (r[1], r[2]) for r in conn.execute("SELECT id, path, vault_path FROM kg_nodes").fetchall()
        }
        conn.close()
        known_ids = set(node_paths)
        vkey_here = vault_key(vault_path)
        # 같은 id 를 선언한 파일이 여럿이면 노드의 주인 파일 링크만 쓴다 — 아니면 건너뛴
        # 중복 파일의 링크가 주인 노드의 엣지를 덮는다.
        for from_id, cands in list(parsed_by_from_id.items()):
            owner_path, owner_vault = node_paths.get(from_id, (None, None))
            pick = next(
                (c for c in cands if owner_vault == vkey_here and _same_rel_path(c[1], owner_path)),
                None,
            )
            if pick is None:
                del parsed_by_from_id[from_id]
                continue
            parsed_by_from_id[from_id] = pick[0]
            source_paths[from_id] = pick[1]

        # 원하는 자동 엣지 집합을 먼저 계산한다. 키는 UNIQUE 제약과 같은 (from, to, rel).
        cache: dict[tuple[str, str], str | None] = {}
        desired: dict[tuple[str, str, str], str] = {}
        for from_id, parsed in parsed_by_from_id.items():
            if from_id not in known_ids:
                continue
            src = source_paths[from_id]
            for link_title in parsed["links"]:
                to_id = self._resolve_target(str(link_title), src, vault_path, cache)
                if to_id and to_id != from_id:
                    desired.setdefault((from_id, to_id, "links"), "")
            for r in parsed.get("relations", []):
                to_id = self._resolve_target(r["to"], src, vault_path, cache)
                if to_id and to_id != from_id:
                    desired.setdefault((from_id, to_id, r["rel"]), f"{FM_EDGE_MARK} {r['context']}".rstrip())

        # 지우고 다시 넣지 않고 차이만 반영한다. 전체 삭제·재삽입은 엣지마다 커밋이 생겨
        # 노드가 천 개를 넘자 sync 한 번이 쓰기 락을 수십 분 쥐었다(2026-10-19).
        is_auto = f"(rel_type='links' OR context LIKE '{FM_EDGE_MARK}%')"
        conn = get_connection()
        try:
            if restrict_to_paths is not None:
                scope_ids = tuple(parsed_by_from_id.keys())
                if not scope_ids:
                    return
                placeholders = ",".join("?" * len(scope_ids))
                rows = conn.execute(
                    f"SELECT from_id, to_id, rel_type, context, {is_auto} FROM kg_edges "
                    f"WHERE from_id IN ({placeholders})",
                    scope_ids,
                ).fetchall()
            else:
                # 이 볼트에 속한 노드에서 나가는 엣지만 대상 — 다른 볼트의 링크는 건드리지 않는다.
                rows = conn.execute(
                    f"""SELECT from_id, to_id, rel_type, context, {is_auto} FROM kg_edges
                        WHERE from_id IN (SELECT id FROM kg_nodes WHERE vault_path = ?)""",
                    (vault_key(vault_path),),
                ).fetchall()
            # 수동 엣지는 지우지 않고, 같은 키의 자동 엣지를 다시 넣으려 하지도 않는다(UNIQUE).
            auto = {(r[0], r[1], r[2]): r[3] for r in rows if r[4]}
            manual = {(r[0], r[1], r[2]) for r in rows if not r[4]}

            stale = [k for k, ctx in auto.items() if desired.get(k) != ctx]
            missing = [
                (k, ctx) for k, ctx in desired.items() if k not in manual and auto.get(k) != ctx
            ]
            if not stale and not missing:
                return
            insert_sql = (
                "INSERT OR IGNORE INTO kg_edges (from_id, to_id, rel_type, context, weight) "
                "VALUES (?, ?, ?, ?, 1.0)"
            )
            insert_rows = [(f, t, rel, ctx) for (f, t, rel), ctx in missing]
            try:
                with conn:
                    conn.executemany(
                        "DELETE FROM kg_edges WHERE from_id=? AND to_id=? AND rel_type=?", stale
                    )
                    conn.executemany(insert_sql, insert_rows)
            except sqlite3.IntegrityError:
                # 그 사이 prune 된 노드를 가리키는 엣지 하나 때문에 묶음 전체를 잃지 않는다.
                with conn:
                    conn.executemany(
                        "DELETE FROM kg_edges WHERE from_id=? AND to_id=? AND rel_type=?", stale
                    )
                    for row in insert_rows:
                        try:
                            conn.execute(insert_sql, row)
                        except sqlite3.IntegrityError:
                            pass
        finally:
            conn.close()

    def _resolve_target(self, target: str, source_rel_path: str, vault_path: Path,
                        cache: dict | None = None) -> str | None:
        """링크 대상 → 노드 id. id/title 우선, 없으면 Obsidian 식 파일명·경로로 찾는다.

        `[[2026-09-29#^event-iran]]` 처럼 파일명으로 거는 링크는 frontmatter id
        (`daily-news-2026-09-29`)와 달라 id 조회만으로는 엣지가 생기지 않는다."""
        target = target.strip()
        if not target:
            return None
        key = (target, str(Path(source_rel_path).parent))
        if cache is not None and key in cache:
            return cache[key]

        node = self.get_node(target) or self.get_node(_slugify(target))
        result = node["id"] if node else self._resolve_by_path(target, source_rel_path, vault_path)
        if cache is not None:
            cache[key] = result
        return result

    def _resolve_by_path(self, target: str, source_rel_path: str, vault_path: Path) -> str | None:
        norm = target.replace("\\", "/").lstrip("/")
        if norm.startswith(f"{vault_path.name}/"):
            norm = norm[len(vault_path.name) + 1:]
        if norm.lower().endswith(".md"):
            norm = norm[:-3]
        stem = norm.rsplit("/", 1)[-1]
        if not stem:
            return None

        conn = get_connection()
        rows = conn.execute(
            "SELECT id, path FROM kg_nodes WHERE vault_path = ? AND path LIKE ?",
            (vault_key(vault_path), f"%{stem}.md"),
        ).fetchall()
        conn.close()
        cands = [(r[0], r[1].replace("\\", "/")) for r in rows]
        cands = [(nid, p) for nid, p in cands if p == f"{stem}.md" or p.endswith(f"/{stem}.md")]
        if "/" in norm:
            exact = [nid for nid, p in cands if p == f"{norm}.md"]
            return exact[0] if exact else None
        if not cands:
            return None
        src_dir = str(Path(source_rel_path).parent).replace("\\", "/")
        same_dir = [nid for nid, p in cands
                    if (p.rsplit("/", 1)[0] if "/" in p else ".") == src_dir]
        if same_dir:
            return same_dir[0]
        # Obsidian 은 동명 파일이 여럿이면 가장 짧은 경로를 고른다.
        return min(cands, key=lambda c: (c[1].count("/"), len(c[1])))[0]

    # ── 노트 파일 생성 ────────────────────────────────────

    def create_note_file(self, title: str, content: str, note_type: str,
                         tags: list, links: list, vault_path: Path,
                         subdir: str = "") -> Path:
        """마크다운 파일 생성 후 DB 동기화. 파일 경로 반환

        subdir: note_type 기본 디렉토리(NODE_TYPE_DIRS) 아래에 붙는 추가 하위 경로.
        예: note_type="project", subdir="001_TruviewCADMOM/log" →
            docs/projects/001_TruviewCADMOM/log/<슬러그>.md
        title/note_type에 경로를 욱여넣는 옛 트릭과 달리, note_type은 그대로
        DB type으로 기록되므로 타입 분류가 깨지지 않는다.
        """
        base_dir = NODE_TYPE_DIRS.get(note_type, note_type)
        docs_root = (vault_path / "docs").resolve()
        target_dir = docs_root / base_dir
        if subdir:
            target_dir = (target_dir / subdir.strip("/\\")).resolve()
            if not target_dir.is_relative_to(docs_root):
                raise ValueError(f"subdir가 vault 밖을 가리킴: {subdir!r}")
        target_dir.mkdir(parents=True, exist_ok=True)

        slug = _slugify(title)
        filepath = target_dir / f"{slug}.md"

        fm_str = build_frontmatter(title, note_type, tags, links)
        # content가 자체 frontmatter 블록을 포함하면 제거 (이중 블록 방지)
        stripped = re.sub(r"^---\s*\n.*?\n---\s*\n", "", content, count=1, flags=re.DOTALL).lstrip()
        full_text = fm_str + stripped

        filepath.write_text(full_text, encoding="utf-8")
        self.sync_file(filepath, vault_path / "docs")
        return filepath

    # ── 프로젝트 상태 업데이트 ────────────────────────────

    def update_node_progress(
        self,
        node_id: str,
        summary: str,
        progress: str = "",
        open_intents: str = "",
    ) -> bool:
        """노드의 summary/progress를 업데이트하고 .md 파일도 동기화한다.

        - summary: 현재 상태 한두 문장
        - progress: 상세 진행 내용 (## Progress 섹션에 기록)
        - open_intents: 다음 세션에 이어할 작업
        """
        node = self.get_node(node_id)
        if not node:
            return False

        # 1) SQLite 업데이트
        conn = get_connection()
        with conn:
            conn.execute(
                "UPDATE kg_nodes SET summary=?, updated_at=datetime('now','localtime') WHERE id=?",
                (summary[:500], node_id),
            )
        conn.close()

        # 2) .md 파일 업데이트 (존재하는 경우)
        vault_root = node.get("vault_path", "")
        rel_path = node.get("path", "")
        if vault_root and rel_path:
            md_path = Path(vault_root) / rel_path
            if md_path.exists():
                self._patch_md_progress(md_path, summary=summary, progress=progress, open_intents=open_intents)

        return True

    @staticmethod
    def _replace_fm_summary(fm_text: str, summary: str) -> str:
        """frontmatter 본문에서 summary 키(연속 줄 포함)를 YAML 안전 직렬화 값으로 교체한다."""
        dumped = yaml.safe_dump(
            {"summary": summary},
            allow_unicode=True,
            default_flow_style=False,
            width=10**9,
        ).rstrip("\n")
        new_lines = dumped.split("\n")
        lines = fm_text.split("\n")
        start = next((i for i, ln in enumerate(lines) if ln.startswith("summary:")), None)
        if start is None:
            return "\n".join([*lines, *new_lines]) if fm_text.strip() else "\n".join(new_lines)
        end = start + 1
        while end < len(lines):
            ln = lines[end]
            if ln[:1] in (" ", "\t"):
                end += 1
                continue
            if ln.strip() == "":
                # 빈 줄은 뒤에 들여쓴 줄이 이어질 때만 summary 블록의 일부
                k = end
                while k < len(lines) and lines[k].strip() == "":
                    k += 1
                if k < len(lines) and lines[k][:1] in (" ", "\t"):
                    end = k
                    continue
            break
        return "\n".join([*lines[:start], *new_lines, *lines[end:]])

    def _patch_md_progress(self, md_path: Path, summary: str, progress: str, open_intents: str):
        """마크다운 파일의 frontmatter summary와 ## Progress 섹션을 갱신한다.

        실패해도 예외를 던지지 않고 파일은 그대로 둔다(DB는 이미 커밋된 상태)."""
        try:
            text = md_path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            return

        try:
            # frontmatter summary 교체 (callable 치환 — 백슬래시 해석 방지)
            def _replace_summary(m: re.Match) -> str:
                fm_text = self._replace_fm_summary(m.group(1), summary)
                return f"---\n{fm_text}\n---\n"

            text = _FRONTMATTER_RE.sub(_replace_summary, text, count=1)

            # ## Progress 섹션 갱신 또는 추가
            now = datetime.now().strftime("%Y-%m-%d %H:%M")
            progress_lines = [f"\n## Progress\n\n> 마지막 업데이트: {now}\n"]
            if progress:
                progress_lines.append(f"\n{progress.strip()}\n")
            if open_intents:
                progress_lines.append(f"\n### 다음 작업\n\n{open_intents.strip()}\n")
            new_progress_block = "".join(progress_lines)

            progress_pattern = re.compile(r"\n## Progress\b.*?(?=\n## |\Z)", re.DOTALL)
            if progress_pattern.search(text):
                text = progress_pattern.sub(lambda _m: new_progress_block, text)
            else:
                text = text.rstrip() + "\n" + new_progress_block

            text = touch_frontmatter_updated(text)
        except Exception:
            logger.exception("md 패치 실패 — 파일 변경 없음: %s", md_path)
            return

        try:
            md_path.write_text(text, encoding="utf-8")
        except Exception:
            logger.warning("md 쓰기 실패: %s", md_path, exc_info=True)

    def append_node_progress_checkpoint(
        self,
        node_id: str,
        *,
        checkpoint_id: str,
        timestamp: str,
        summary: str,
        open_intents: str = "",
        daily_node_id: str = "",
    ) -> bool:
        """프로젝트 Progress에 자동 체크포인트를 중복 없이 누적한다."""
        node = self.get_node(node_id)
        if not node:
            return False
        vault_root = node.get("vault_path", "")
        rel_path = node.get("path", "")
        if not (vault_root and rel_path):
            return False
        md_path = Path(vault_root) / rel_path
        if not md_path.exists():
            return False

        text = md_path.read_text(encoding="utf-8", errors="ignore")
        marker = f"engram-checkpoint:{checkpoint_id}"
        if marker in text:
            return False

        lines = [
            f"<!-- {marker} -->",
            f"### 자동 체크포인트 — {timestamp}",
            f"- {summary}",
        ]
        if open_intents:
            lines.append(f"- 다음 작업: {open_intents}")
        if daily_node_id:
            lines.append(f"- 일일노트: [[{daily_node_id}]]")
        entry = "\n".join(lines) + "\n"

        progress_pattern = re.compile(r"(\n## Progress\b[^\n]*\n)(.*?)(?=\n## |\Z)", re.DOTALL)
        match = progress_pattern.search(text)
        if match:
            body = match.group(2).rstrip()
            replacement = match.group(1) + (body + "\n\n" if body else "\n") + entry
            text = text[:match.start()] + replacement + text[match.end():]
        else:
            text = text.rstrip() + "\n\n## Progress\n\n" + entry

        text = touch_frontmatter_updated(text)

        md_path.write_text(text, encoding="utf-8")
        docs_root = Path(vault_root)
        self.sync_file(md_path, docs_root)
        self.resolve_links(
            docs_root,
            restrict_to_paths={str(md_path.relative_to(docs_root))},
        )
        return True

    # ── 임의 섹션 patch (summary/Progress 외 본문) ─────────

    def patch_section(
        self,
        node_id: str,
        heading: str,
        content: str,
        create_if_missing: bool = True,
    ) -> dict:
        """노드 파일의 특정 헤딩 섹션 본문을 교체(또는 없으면 추가)한다.

        update_node_progress/_patch_md_progress(summary·Progress·open_intents 전용)와는
        별개 경로 — 그쪽 hot path(engram_close_session에서도 호출됨)는 건드리지 않는다.

        - heading: 정확한 헤딩 라인 (예: '## 목표'). '#' 개수로 레벨을 판별해
          다음 동급 이상 헤딩 직전까지를 교체 범위로 삼는다(하위 헤딩은 섹션에 포함 유지).
        - content: 헤딩 아래 들어갈 본문 (헤딩 라인 자체는 제외)
        - create_if_missing: True면 헤딩이 없을 때 파일 끝에 새로 추가.
          False면 조용히 append하는 대신 에러 + 기존 헤딩 목록을 반환한다
          (오타로 인한 중복 헤딩 생성을 막기 위함).
        """
        node = self.get_node(node_id)
        if not node:
            return {"error": f"노드를 찾을 수 없음: {node_id}"}

        vault_root = node.get("vault_path", "")
        rel_path = node.get("path", "")
        if not (vault_root and rel_path):
            return {"error": "노드에 연결된 파일 경로가 없음"}

        md_path = Path(vault_root) / rel_path
        if not md_path.exists():
            return {"error": f"파일 없음: {md_path}"}

        heading = heading.strip()
        level_match = re.match(r"^(#{1,6})[ \t]+\S", heading)
        if not level_match:
            return {"error": "heading은 '#'로 시작하는 마크다운 헤딩 라인이어야 함 (예: '## 목표')"}
        level = len(level_match.group(1))

        try:
            text = md_path.read_text(encoding="utf-8", errors="ignore")
        except Exception as exc:
            return {"error": f"파일 읽기 실패: {exc}"}

        escaped = re.escape(heading)
        section_pattern = re.compile(
            rf"\n{escaped}[ \t]*\n.*?(?=\n#{{1,{level}}}[ \t]|\Z)", re.DOTALL
        )

        body = content.strip("\n")
        new_block = f"\n{heading}\n\n{body}\n"

        if section_pattern.search(text):
            text = section_pattern.sub(lambda _m: new_block, text, count=1)
        elif create_if_missing:
            text = text.rstrip("\n") + "\n" + new_block
        else:
            existing_headings = re.findall(r"^#{1,6}[ \t].+$", text, re.MULTILINE)
            return {"error": f"헤딩을 찾을 수 없음: {heading}", "existing_headings": existing_headings}

        text = touch_frontmatter_updated(text)

        try:
            md_path.write_text(text, encoding="utf-8")
        except Exception as exc:
            return {"error": f"파일 쓰기 실패: {exc}"}

        return {"status": "ok", "node_id": node_id, "heading": heading, "path": str(md_path)}

    # ── 내부 헬퍼 ─────────────────────────────────────────

    @staticmethod
    def _row_to_dict(row) -> dict:
        d = dict(row)
        try:
            d["tags"] = json.loads(d.get("tags", "[]"))
        except Exception:
            d["tags"] = []
        return d


# 싱글턴
_kg_instance: KnowledgeGraph | None = None
# 동기 도구가 워커 스레드에서 병렬로 돌므로 lazy 초기화(DDL 포함)를 한 번만 실행한다.
# import 시점 pre-warm 은 DB 에 쓰므로 하지 않는다.
_kg_instance_lock = threading.Lock()


def get_kg() -> KnowledgeGraph:
    global _kg_instance
    if _kg_instance is None:
        with _kg_instance_lock:
            if _kg_instance is None:
                _kg_instance = KnowledgeGraph()
    return _kg_instance
