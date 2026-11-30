"""분석 보고서 ↔ 대응 보고서 추적 문서를 만든다.

원본은 ``docs/report-tracking/*.json`` (대응 보고서 하나당 파일 하나). 이 스크립트가
다음을 다시 생성한다.

- 위키: ``<wiki>/<id>.md`` (structured-reporting incident 형식) 와 ``<wiki>/report-index.md``
- 저장소: ``docs/<id>.html`` 와 ``docs/report-index.html``

상태를 바꿀 때는 JSON 만 고치고 이 스크립트를 다시 돌린다. 수치·커밋은 JSON 에만 적는다.

    python scripts/dev/build_report_tracking.py --wiki-dir D:/intel_engram/docs/projects/000_Project_Engram/report
"""
from __future__ import annotations

import argparse
import html
import json
import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SPEC_DIR = ROOT / "docs" / "report-tracking"
STYLE_SOURCE = ROOT / "docs" / "mcp-disconnect-root-cause.html"

# 상태 순서와 표시. 해결 계열이 앞, 남은 일이 뒤.
STATUSES = ["해결", "해결·재현 시험 없음", "부분 해결", "진행 중", "미착수", "범위 밖"]
# 색인에서 남은 일을 먼저 보이는 순서. 범위 밖은 남은 일이 아니므로 맨 뒤.
INDEX_ORDER = {"미착수": 0, "진행 중": 1, "부분 해결": 2, "해결·재현 시험 없음": 3, "해결": 4, "범위 밖": 5}
STATUS_TAG = {"해결": "t1", "해결·재현 시험 없음": "t1", "부분 해결": "t2", "진행 중": "t2", "미착수": "t3", "범위 밖": "t3"}
E = html.escape


def load_specs() -> list[dict]:
    specs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(SPEC_DIR.glob("*.json"))]
    for spec in specs:
        for item in spec["items"]:
            if item["status"] not in STATUSES:
                raise SystemExit(f"{spec['id']} {item['id']}: 알 수 없는 상태 {item['status']!r}")
    return specs


def status_counts(spec: dict) -> Counter:
    return Counter(item["status"] for item in spec["items"])


def commits_text(item: dict) -> str:
    return ", ".join(f"`{c}`" for c in item.get("commits", [])) or "—"


def md_cell(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


# ── 위키 Markdown ──────────────────────────────────────────────────────────
def build_md(spec: dict) -> str:
    counts = status_counts(spec)
    done = counts["해결"] + counts["해결·재현 시험 없음"]
    plan = {
        "document_type": "incident",
        "reader_questions": ["어떤 문제가 분석됐는가", "각각 어떻게 처리됐는가", "무엇으로 확인했는가", "무엇이 남았는가"],
        "section_plan": [
            {"section": "현상", "format": "bullets"},
            {"section": "영향", "format": "bullets"},
            {"section": "타임라인", "format": "table"},
            {"section": "근본원인", "format": "bullets"},
            {"section": "조치", "format": "diagram+table"},
            {"section": "검증", "format": "table"},
            {"section": "예방", "format": "bullets"},
        ],
        "visual_plan": [
            {"kind": "flowchart", "content": "분석 → 조치 → 릴리스 → 검증 추적 경로", "required": True},
            {"kind": "comparison_table", "content": "문제 ID 별 조치·커밋·릴리스·상태", "required": True},
        ],
        "visual_waiver": [
            {"kind": "bar_chart", "content": "상태별 문제 수", "reason": "상태 종류가 적어 한 줄 요약이 더 빠르다"}
        ],
    }
    status_line = " · ".join(f"{s} {counts[s]}" for s in STATUSES if counts[s])
    lines = [
        "---",
        f"created: '{spec['created']}'",
        f"id: {spec['id']}",
        "links:",
        f"- {spec['analysis_id']}",
        "- report-index",
        "note_type: project",
        "tags:",
        "- engram",
        "- response",
        f"title: {spec['id']}",
        f"updated: {spec['updated']}",
        f"summary: '{spec['summary']}'",
        "---",
        "<!-- 생성 파일: docs/report-tracking/" + spec["id"] + ".json 을 고치고 scripts/dev/build_report_tracking.py 를 다시 돌린다 -->",
        "<!-- sr:plan",
        json.dumps(plan, ensure_ascii=False, indent=2),
        "-->",
        "",
        f"# {spec['title']}",
        "",
        "## 한눈에 보기",
        "",
        f"- 목적: [[{spec['analysis_id']}]] 에서 분석한 문제의 처리 결과 추적",
        f"- 현재 상태: 문제 {len(spec['items'])}건 중 해결 {done} — {status_line}",
        f"- 핵심 결론: {spec['conclusion']}",
        f"- 원인 또는 판단 근거: {spec['basis']}",
        f"- 결정: {spec['decision']}",
        f"- 다음 행동: {spec['next']}",
        f"- 최종 갱신: {spec['updated']}",
        "",
        "## 현상",
        "",
        *[f"- {b}" for b in spec["phenomenon"]],
        "",
        "## 영향",
        "",
        *[f"- {b}" for b in spec["impact"]],
        f"- 근거: [[{spec['analysis_id']}]] 의 측정(저장소 `docs/{spec['analysis_html']}`)",
        "",
        "## 타임라인",
        "",
        "| 날짜 | 사건 |",
        "|---|---|",
        *[f"| {t['date']} | {md_cell(t['event'])} |" for t in spec["timeline"]],
        "",
        "## 근본원인",
        "",
        f"- 분석 원문: [[{spec['analysis_id']}]] (저장소 `docs/{spec['analysis_html']}`)",
        *[f"- {b}" for b in spec["root_cause"]],
        "",
        "## 조치",
        "",
        "```mermaid",
        "flowchart LR",
        f"    A[분석 보고서<br/>{spec['analysis_id']}] --> B[문제 ID 별 조치<br/>커밋]",
        "    B --> C[릴리스]",
        "    C --> D[설치본 검증]",
        "    D --> E[상태 갱신<br/>이 문서와 색인]",
        "```",
        "",
        "| ID | 문제 | 분석 위치 | 조치 | 커밋 | 릴리스 | 이슈 | 상태 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for item in spec["items"]:
        lines.append(
            f"| {item['id']} | {md_cell(item['problem'])} | {md_cell(item['analysis_section'])} | {md_cell(item['action'])} | "
            f"{commits_text(item)} | {md_cell(item.get('release') or '—')} | {md_cell(item.get('issue') or '—')} | **{item['status']}** |"
        )
    lines += [
        "",
        "## 검증",
        "",
        "| ID | 검증 증거 | 남은 것 |",
        "|---|---|---|",
        *[f"| {i['id']} | {md_cell(i.get('verification') or '—')} | {md_cell(i.get('remaining') or '—')} |" for i in spec["items"]],
        "",
        "## 예방",
        "",
        *[f"- {b}" for b in spec["prevention"]],
        "",
        "## 관련 노트",
        "",
        f"- [[{spec['analysis_id']}]] — 분석 보고서",
        "- [[report-index]] — 분석·대응 보고서 색인",
        "",
        "## 변경 이력",
        "",
        "| 날짜 | 변경 | 사유 |",
        "|---|---|---|",
        *[f"| {h['date']} | {md_cell(h['change'])} | {md_cell(h['reason'])} |" for h in spec["history"]],
        "",
    ]
    return "\n".join(lines)


def build_index_md(specs: list[dict], updated: str) -> str:
    total = Counter()
    for spec in specs:
        total.update(status_counts(spec))
    plan = {
        "document_type": "research",
        "reader_questions": ["어떤 분석 보고서가 있는가", "각 문제는 지금 어떤 상태인가"],
        "section_plan": [
            {"section": "질문", "format": "bullets"},
            {"section": "짧은 답", "format": "table"},
            {"section": "근거", "format": "table"},
            {"section": "상충 근거", "format": "bullets"},
            {"section": "한계", "format": "bullets"},
            {"section": "권고", "format": "bullets"},
        ],
        "visual_plan": [{"kind": "comparison_table", "content": "분석·대응 보고서 쌍과 상태", "required": True}],
        "visual_waiver": [],
    }
    lines = [
        "---", f"created: '2026-11-27'", "id: report-index", "note_type: project", "tags:", "- engram", "- index",
        "title: report-index", f"updated: {updated}",
        "summary: '분석 보고서와 대응 보고서의 쌍, 문제 ID 별 처리 상태를 한곳에서 추적한다.'", "---",
        "<!-- 생성 파일: scripts/dev/build_report_tracking.py -->",
        "<!-- sr:plan", json.dumps(plan, ensure_ascii=False, indent=2), "-->", "",
        "# 분석·대응 보고서 색인", "",
        "## 한눈에 보기", "",
        "- 목적: 어떤 문제가 어디서 분석됐고 어떻게 처리됐는지 한곳에서 추적",
        f"- 현재 상태: 분석 보고서 {len(specs)}건, 문제 {sum(total.values())}건 — " + " · ".join(f"{s} {total[s]}" for s in STATUSES if total[s]),
        "- 핵심 결론: 분석 보고서마다 대응 보고서가 짝으로 있고, 문제 ID 로 커밋·릴리스·검증까지 이어진다",
        "- 원인 또는 판단 근거: `docs/report-tracking/*.json` 에서 생성",
        "- 결정: 새 분석 보고서를 쓰면 같은 날 대응 보고서 JSON 을 만들고 상태를 갱신한다",
        "- 다음 행동: 남은 문제(미착수·진행 중) 처리 후 상태 갱신",
        f"- 최종 갱신: {updated}", "",
        "## 질문", "", "- 각 분석 보고서의 문제는 처리됐는가", "- 남은 문제는 무엇이고 어디서 다루는가", "",
        "## 짧은 답", "",
        "| 분석 보고서 | 대응 보고서 | 문제(건) | 해결(건) | 남음(건) | 최종 갱신 |", "|---|---|---|---|---|---|",
    ]
    for spec in specs:
        c = status_counts(spec)
        done = c["해결"] + c["해결·재현 시험 없음"]
        lines.append(f"| [[{spec['analysis_id']}]] | [[{spec['id']}]] | {len(spec['items'])} | {done} | {len(spec['items']) - done} | {spec['updated']} |")
    lines += ["", "## 근거", "", "- 전체 문제 상태(남은 것 먼저)", "",
              "| ID | 문제 | 상태 | 대응 보고서 |", "|---|---|---|---|"]
    rows = [(INDEX_ORDER[i["status"]], spec["id"], i) for spec in specs for i in spec["items"]]
    for _, sid, item in sorted(rows, key=lambda r: (r[0], r[1], r[2]["id"])):
        lines.append(f"| {item['id']} | {md_cell(item['problem'])} | {item['status']} | [[{sid}]] |")
    lines += ["", "## 상충 근거", "", "- 해당 없음 — 색인은 각 대응 보고서의 상태를 모은 것이다", "",
              "## 한계", "", "- 2026-11-25 이전 보고서(codex-hook-recovery 등)는 아직 대응 보고서가 없다", "",
              "## 권고", "", "- 문제를 처리하면 해당 JSON 의 상태·커밋·검증을 고치고 생성 스크립트를 다시 돌린다", ""]
    return "\n".join(lines)


# ── 저장소 HTML ──────────────────────────────────────────────────────────
def page(title: str, body: str) -> str:
    style = re.search(r"<style>.*?</style>", STYLE_SOURCE.read_text(encoding="utf-8"), re.S).group(0)
    return (
        '<!doctype html>\n<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">\n'
        f"<title>{E(title)}</title>\n{style}\n"
        "<script>try{const t=new URLSearchParams(location.search).get('theme');if(t)document.documentElement.dataset.theme=t;}catch(e){}</script>\n"
        f'</head><body class="viz-root"><main>\n{body}\n</main></body></html>\n'
    )


def tag(status: str) -> str:
    return f'<span class="tag {STATUS_TAG[status]}">{E(status)}</span>'


def code_list(items) -> str:
    return ", ".join(f"<code>{E(c)}</code>" for c in items) or "—"


def build_html(spec: dict) -> str:
    c = status_counts(spec)
    done = c["해결"] + c["해결·재현 시험 없음"]
    tiles = "".join(
        f'<div class="tile"><div class="v">{c[s]}건</div><div class="k">{E(s)}</div></div>' for s in STATUSES if c[s]
    )
    rows = "".join(
        f"<tr><td><b>{E(i['id'])}</b></td><td>{E(i['problem'])}</td><td>{E(i['analysis_section'])}</td><td>{E(i['action'])}</td>"
        f"<td>{code_list(i.get('commits', []))}</td><td>{E(i.get('release') or '—')}</td><td>{E(i.get('issue') or '—')}</td><td>{tag(i['status'])}</td></tr>"
        for i in spec["items"]
    )
    verify = "".join(
        f"<tr><td><b>{E(i['id'])}</b></td><td>{E(i.get('verification') or '—')}</td><td>{E(i.get('remaining') or '—')}</td></tr>"
        for i in spec["items"]
    )
    timeline = "".join(f"<tr><td>{E(t['date'])}</td><td>{E(t['event'])}</td></tr>" for t in spec["timeline"])
    ul = lambda xs: "<ul>" + "".join(f"<li>{E(x)}</li>" for x in xs) + "</ul>"
    body = f"""<h1>{E(spec['title'])}</h1>
<p class="meta">대응 보고서 · 최종 갱신 {E(spec['updated'])} · 분석 보고서: <a href="{E(spec['analysis_html'])}">{E(spec['analysis_id'])}</a> · <a href="report-index.html">보고서 색인</a> · 위키 판: projects/000_Project_Engram/report/{E(spec['id'])}</p>
<h2>한눈에 보기</h2>
<table class="kv"><tbody>
<tr><th>목적</th><td>{E(spec['analysis_id'])} 에서 분석한 문제의 처리 결과 추적</td></tr>
<tr><th>현재 상태</th><td>문제 {len(spec['items'])}건 중 해결 {done}</td></tr>
<tr><th>핵심 결론</th><td><b>{E(spec['conclusion'])}</b></td></tr>
<tr><th>판단 근거</th><td>{E(spec['basis'])}</td></tr>
<tr><th>결정</th><td>{E(spec['decision'])}</td></tr>
<tr><th>다음 행동</th><td>{E(spec['next'])}</td></tr>
<tr><th>최종 갱신</th><td>{E(spec['updated'])}</td></tr>
</tbody></table>
<div class="tiles">{tiles}</div>
<h2>추적 경로</h2>
<div class="flow">
<div class="st"><div class="sn">1</div><div class="sh">분석 보고서</div><div class="sd">문제 ID 부여</div></div><div class="ar">→</div>
<div class="st"><div class="sn">2</div><div class="sh">조치</div><div class="sd">커밋</div></div><div class="ar">→</div>
<div class="st"><div class="sn">3</div><div class="sh">릴리스</div><div class="sd">설치본 반영</div></div><div class="ar">→</div>
<div class="st hot"><div class="sn">4</div><div class="sh">검증</div><div class="sd">런타임 증거</div></div><div class="ar">→</div>
<div class="st res"><div class="sn">5</div><div class="sh">상태 갱신</div><div class="sd">이 문서 · 색인</div></div>
</div>
<h2>문제별 조치</h2>
<div class="tw"><table><thead><tr><th>ID</th><th>문제</th><th>분석 위치</th><th>조치</th><th>커밋</th><th>릴리스</th><th>이슈</th><th>상태</th></tr></thead><tbody>{rows}</tbody></table></div>
<h2>검증</h2>
<div class="tw"><table><thead><tr><th>ID</th><th>검증 증거</th><th>남은 것</th></tr></thead><tbody>{verify}</tbody></table></div>
<h2>현상 · 영향</h2>
<div class="three"><div class="col"><div class="ch t2">현상</div>{ul(spec['phenomenon'])}</div><div class="col"><div class="ch t2">영향</div>{ul(spec['impact'])}</div><div class="col"><div class="ch t1">근본원인 (요약)</div>{ul(spec['root_cause'])}</div></div>
<h2>타임라인</h2>
<table><thead><tr><th>날짜</th><th>사건</th></tr></thead><tbody>{timeline}</tbody></table>
<h2>예방</h2>
{ul(spec['prevention'])}
"""
    return page(spec["title"], body)


def build_index_html(specs: list[dict], updated: str) -> str:
    pairs = ""
    for spec in specs:
        c = status_counts(spec)
        done = c["해결"] + c["해결·재현 시험 없음"]
        pairs += (f"<tr><td><a href=\"{E(spec['analysis_html'])}\">{E(spec['analysis_id'])}</a></td>"
                  f"<td><a href=\"{E(spec['id'])}.html\">{E(spec['id'])}</a></td><td class='n'>{len(spec['items'])}</td>"
                  f"<td class='n'>{done}</td><td class='n'>{len(spec['items']) - done}</td><td>{E(spec['updated'])}</td></tr>")
    rows = [(INDEX_ORDER[i["status"]], spec, i) for spec in specs for i in spec["items"]]
    items = "".join(
        f"<tr><td><b>{E(i['id'])}</b></td><td>{E(i['problem'])}</td><td>{tag(i['status'])}</td><td><a href=\"{E(s['id'])}.html\">{E(s['id'])}</a></td></tr>"
        for _, s, i in sorted(rows, key=lambda r: (r[0], r[1]["id"], r[2]["id"]))
    )
    body = f"""<h1>분석·대응 보고서 색인</h1>
<p class="meta">최종 갱신 {E(updated)} · 원본 <code>docs/report-tracking/*.json</code> · 생성 <code>scripts/dev/build_report_tracking.py</code></p>
<h2>보고서 쌍</h2>
<table><thead><tr><th>분석 보고서</th><th>대응 보고서</th><th>문제(건)</th><th>해결(건)</th><th>남음(건)</th><th>최종 갱신</th></tr></thead><tbody>{pairs}</tbody></table>
<h2>전체 문제 상태 (남은 것 먼저)</h2>
<div class="tw"><table><thead><tr><th>ID</th><th>문제</th><th>상태</th><th>대응 보고서</th></tr></thead><tbody>{items}</tbody></table></div>
"""
    return page("분석·대응 보고서 색인", body)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--wiki-dir", type=Path, required=True, help="위키 report 폴더")
    args = parser.parse_args()
    specs = load_specs()
    updated = max(spec["updated"] for spec in specs)
    for spec in specs:
        (args.wiki_dir / f"{spec['id']}.md").write_text(build_md(spec), encoding="utf-8")
        (ROOT / "docs" / f"{spec['id']}.html").write_text(build_html(spec), encoding="utf-8")
        print("written", spec["id"])
    (args.wiki_dir / "report-index.md").write_text(build_index_md(specs, updated), encoding="utf-8")
    (ROOT / "docs" / "report-index.html").write_text(build_index_html(specs, updated), encoding="utf-8")
    print("written report-index")


if __name__ == "__main__":
    main()
