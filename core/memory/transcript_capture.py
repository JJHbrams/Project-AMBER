"""
Claude Code JSONL transcript를 LLM 호출 없이 tail하여 STM에 자동 반영하기 위한 순수 함수 모듈.

설계 배경: MCP 경유 대화(Claude Code/Copilot)에서는 engram_save_message가 모델의
자발적 tool-call에 의존해 불안정하다(docs/memory-tiering.md 참고). Claude Code가
디스크에 남기는 세션 transcript(.jsonl)는 매 턴마다 append되므로, 이를 incremental하게
읽어 user/assistant의 "최종 텍스트"만 룰 기반으로 추출하면 LLM 호출 없이 채울 수 있다.

주의: 여기서 하는 건 의미 요약이 아니라 노이즈 제거(툴 호출/thinking/시스템 알림 배제)다.
"""

import json
import os
import re
from pathlib import Path
from typing import List, NamedTuple, Optional, Tuple

# ── transcript 파일 경로 ─────────────────────────────────────────────


def claude_project_dir(cwd: str, claude_home: Optional[Path] = None) -> Path:
    """Claude Code가 세션을 기록하는 프로젝트 디렉터리 경로를 계산한다.

    Claude Code는 cwd의 구분자(':', '\\', '/')를 '-'로 치환한 이름의
    디렉터리 아래에 세션별 <sessionId>.jsonl을 남긴다.
    """
    home = claude_home or (Path.home() / ".claude")
    encoded = re.sub(r"[:\\/]", "-", cwd)
    return home / "projects" / encoded


def engram_oneshot_cwd() -> Path:
    """engram 내부 단발 LLM 호출(요약·일지·반성·말풍선 프레이징)의 전용 cwd.

    예전엔 홈을 cwd 로 써서 그 transcript 가 사용자의 홈 디렉터리 대화와 한
    폴더에 섞였고, 캡처 루프가 그걸 사용자 대화로 다시 적재했다 — 2026-11-20
    실측, 열린 세션 5,046개 중 약 3,660개가 이 내부 호출이었다(닫히지 않아 쌓임).
    전용 폴더로 분리해야 캡처가 이름 하나로 확실히 건너뛸 수 있다.
    """
    return Path.home() / ".engram" / "llm-oneshot"


def _claude_dir_name(cwd: "str | Path") -> str:
    # Claude Code 는 영숫자 외 문자를 전부 '-' 로 바꾼다('.engram' → '-engram').
    return re.sub(r"[^A-Za-z0-9]", "-", str(cwd))


def is_engram_internal_project_dir(project_dir: Path) -> bool:
    return project_dir.name.casefold() == _claude_dir_name(engram_oneshot_cwd()).casefold()


def find_active_transcript(project_dir: Path) -> Optional[Path]:
    """가장 최근에 수정된 .jsonl(현재 활성 세션으로 추정)을 반환한다."""
    if not project_dir.is_dir():
        return None
    candidates = list(project_dir.glob("*.jsonl"))
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


def find_active_transcript_any(claude_home: Optional[Path] = None) -> Optional[Path]:
    """모든 프로젝트를 통틀어 가장 최근에 수정된 transcript 를 반환한다.

    연속체의 기억은 프로젝트별로 나뉘지 않는다(scope 는 바구니 하나다). 그런데
    캡처는 overlay 가 실행된 cwd 의 프로젝트 디렉터리 하나만 보고 있어서, 다른
    프로젝트에서 한 대화가 통째로 안 잡혔다. 아카이브 재구축이 전체를 긁는 이상
    실시간 경로도 같은 범위를 봐야 둘이 어긋나지 않는다.
    """
    root = (claude_home or (Path.home() / ".claude")) / "projects"
    if not root.is_dir():
        return None
    latest: Optional[Path] = None
    latest_mtime = -1.0
    for project_dir in root.iterdir():
        if not project_dir.is_dir() or is_engram_internal_project_dir(project_dir):
            continue
        for f in project_dir.glob("*.jsonl"):
            try:
                mtime = f.stat().st_mtime
            except OSError:
                continue
            if mtime > latest_mtime:
                latest, latest_mtime = f, mtime
    return latest


# ── incremental tail ─────────────────────────────────────────────────


def read_new_lines(path: Path, offset: int) -> Tuple[int, List[str]]:
    """offset부터 이어 읽어 완전한 줄만 반환하고, 다음에 이어 읽을 offset을 함께 준다.

    파일 끝에 개행 없이 걸쳐있는 미완성 줄은 버리지 않고 offset을 그 줄 시작
    지점으로 되돌려 다음 poll에서 이어받는다(중간에 잘린 JSON 파싱 방지).
    파일이 offset보다 작아졌으면(로테이션/삭제) offset을 0으로 리셋한다.
    """
    size = path.stat().st_size
    if size < offset:
        offset = 0

    with path.open("r", encoding="utf-8", errors="replace") as f:
        f.seek(offset)
        chunk = f.read()

    if not chunk:
        return offset, []

    ends_with_newline = chunk.endswith("\n")
    lines = chunk.split("\n")
    if not ends_with_newline:
        # 마지막 조각은 미완성 줄일 수 있으니 보류
        incomplete = lines.pop()
        new_offset = offset + len(chunk.encode("utf-8")) - len(incomplete.encode("utf-8"))
    else:
        if lines and lines[-1] == "":
            lines.pop()
        new_offset = offset + len(chunk.encode("utf-8"))

    return new_offset, [ln for ln in lines if ln.strip()]


def read_new_lines_bin(path: "Path | str", offset: int, max_bytes: int = 4 * 1024 * 1024) -> Tuple[int, List[str]]:
    """바이너리로 offset 부터 이어 읽어 완전한 줄만 돌려주고, 바이트 정확한 다음 offset 을 준다.

    read_new_lines 는 텍스트 모드로 읽은 뒤 문자열 길이를 다시 encode 해서 offset 을
    계산한다. CRLF 변환이나 잘못된 바이트(errors=replace 로 U+FFFD 가 되면 3바이트로
    불어난다)가 섞이면 그 계산이 어긋난다. 여기서는 바이트로 읽어 개행(0x0A) 위치로 직접
    offset 을 잡고, 줄마다 따로 디코드한다.

    - 파일이 offset 보다 작으면 0 으로 리셋한다.
    - 개행이 없는 마지막 조각은 보류한다(offset 이 그 줄 시작에 머문다).
    - 한 줄이 max_bytes 보다 길면 개행이 나올 때까지 이어 읽는다(안 그러면 영원히 멈춘다).
    """
    new_offset, spans = read_new_line_spans(path, offset, max_bytes)
    return new_offset, [ln for ln, _end in spans]


def read_new_line_spans(
    path: "Path | str", offset: int, max_bytes: int = 4 * 1024 * 1024
) -> Tuple[int, List[Tuple[str, int]]]:
    """read_new_lines_bin 과 같되, 줄마다 (줄, 그 줄 끝 바이트 offset(개행 포함))을 준다."""
    max_bytes = max(1, int(max_bytes))
    with open(path, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        if size < offset:
            offset = 0
        f.seek(offset)
        chunk = f.read(max_bytes)
        if not chunk:
            return offset, []
        while b"\n" not in chunk and offset + len(chunk) < size:
            more = f.read(max_bytes)
            if not more:
                break
            chunk += more

    end = chunk.rfind(b"\n")
    if end < 0:
        return offset, []
    complete = chunk[: end + 1]
    lines: List[Tuple[str, int]] = []
    pos = offset
    for raw in complete.split(b"\n")[:-1]:  # complete 는 개행으로 끝나므로 마지막은 빈 조각
        pos += len(raw) + 1
        if raw.endswith(b"\r"):
            raw = raw[:-1]
        if not raw.strip():
            continue
        lines.append((raw.decode("utf-8", errors="replace"), pos))
    return offset + len(complete), lines


class TranscriptFile(NamedTuple):
    path: Path
    size: int
    mtime_ns: int


def scan_transcripts(claude_home: Optional[Path] = None) -> List[TranscriptFile]:
    """~/.claude/projects/<project>/*.jsonl (깊이 2) 를 os.scandir 로 훑는다.

    Path.glob + Path.stat 은 파일마다 객체를 만들고 stat 을 따로 부른다. scandir 의
    DirEntry.stat() 은 Windows 에서 디렉터리 열거 결과에 이미 크기·mtime 이 실려 있어
    추가 syscall 이 없다(대신 st_ino/st_dev 는 0 이다 — 필요하면 os.stat 을 다시 부른다).
    engram 내부 oneshot 프로젝트 폴더는 건너뛴다.
    """
    root = (claude_home or (Path.home() / ".claude")) / "projects"
    out: List[TranscriptFile] = []
    try:
        project_iter = os.scandir(root)
    except OSError:
        return out
    with project_iter:
        for pentry in project_iter:
            try:
                if not pentry.is_dir():
                    continue
            except OSError:
                continue
            if is_engram_internal_project_dir(Path(pentry.path)):
                continue
            try:
                files = os.scandir(pentry.path)
            except OSError:
                continue
            with files:
                for fentry in files:
                    if not fentry.name.endswith(".jsonl"):
                        continue
                    try:
                        if not fentry.is_file():
                            continue
                        st = fentry.stat()
                    except OSError:
                        continue
                    out.append(TranscriptFile(Path(fentry.path), st.st_size, st.st_mtime_ns))
    return out


# ── 라인 파싱: 노이즈 제거 후 (role, text)만 추출 ──────────────────────


# 사람이 실제로 보낸 프롬프트로 인정하는 promptSource 값.
# origin.kind == "human" 하나만 보던 옛 판정은 SDK 경유 턴(말풍선)에 그 필드가
# 아예 없어서 사용자 발화를 통째로 버렸다 — 2026-09-16 실측 140건 중 79건.
_HUMAN_PROMPT_SOURCES = {"typed", "queued", "paste", "sdk"}

# promptSource 가 사람이어도 내용이 시스템 주입인 경우. 사용자가 친 말이 아니다.
_SYSTEM_INJECTED_PREFIXES = (
    "The previous response failed to produce a valid tool call",
    "[Image: original ",
    "[Request interrupted",
    "Caveat: The messages below were generated by the user while running local commands",
)


def _user_text(content) -> Optional[str]:
    """user 줄의 message.content 에서 사람이 쓴 텍스트만 뽑는다.

    문자열(CLI typed)과 블록 목록(SDK/Orca/데스크톱 앱 — [{"type":"text",...}]) 둘 다
    사람 입력일 수 있다. 목록에 tool_result 가 하나라도 있으면 툴 응답 줄이라
    None. text 블록만 줄바꿈으로 잇고, 시스템 주입 접두 블록과 image/document 는 뺀다.
    아무 텍스트도 안 남으면 None.
    """
    if isinstance(content, str):
        text = content.strip()
        return text or None
    if not isinstance(content, list):
        return None
    parts: List[str] = []
    for block in content:
        if isinstance(block, str):
            block = {"type": "text", "text": block}
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "tool_result":
            return None
        if btype != "text":
            continue
        raw = block.get("text")
        if not isinstance(raw, str):
            continue
        if raw.lstrip().startswith(_SYSTEM_INJECTED_PREFIXES):
            continue
        if raw.strip():
            parts.append(raw.strip())
    text = "\n".join(parts).strip()
    return text or None


def _is_human_prompt(obj: dict, text: Optional[str] = None) -> bool:
    """사람이 직접 보낸 프롬프트인지 판정한다.

    origin 은 CLI 직접 입력(typed)에만 붙고 SDK 경유에는 없다. 그래서 origin 이
    있으면 그 값을 믿고, 없으면 promptSource 로 판정한다. 둘 다 없으면 버린다 —
    hook 주입이나 task-notification 이 그쪽이다. text 는 _user_text 로 정규화한
    값이다(없으면 content 에서 직접 만든다).
    """
    origin = obj.get("origin")
    if isinstance(origin, dict):
        return origin.get("kind") == "human"

    source = obj.get("promptSource")
    if source not in _HUMAN_PROMPT_SOURCES:
        return False

    if text is None:
        text = _user_text((obj.get("message") or {}).get("content"))
    if not text:
        return False
    return not text.lstrip().startswith(_SYSTEM_INJECTED_PREFIXES)


def extract_turn(line: str) -> Optional[Tuple[str, str]]:
    """transcript 한 줄에서 실제 human 입력 또는 assistant 최종 텍스트만 뽑는다.

    제외 대상: tool_use/tool_result/thinking 블록, task-notification,
    isMeta 리마인더, sidechain(서브에이전트) 라인, mode/system 메타 라인.
    """
    try:
        obj = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return None

    if not isinstance(obj, dict) or obj.get("isSidechain"):
        return None

    obj_type = obj.get("type")
    message = obj.get("message") or {}
    if not isinstance(message, dict):
        return None

    if obj_type == "user":
        if obj.get("isMeta"):
            return None
        text = _user_text(message.get("content"))
        if not text:
            return None  # tool_result 줄이거나 남는 텍스트가 없다
        if not _is_human_prompt(obj, text):
            return None
        return ("user", text)

    if obj_type == "assistant":
        content = message.get("content")
        if not isinstance(content, list):
            return None
        texts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        text = "".join(texts).strip()
        return ("assistant", text) if text else None

    return None


def extract_turns(lines: List[str]) -> List[Tuple[str, str]]:
    turns = []
    for line in lines:
        turn = extract_turn(line)
        if turn:
            turns.append(turn)
    return turns


def extract_turn_record(line: str) -> Optional[dict]:
    """extract_turn 과 같은 판정을 쓰되, 상류의 신원·시각까지 함께 돌려준다.

    transcript 는 줄마다 uuid 와 ISO timestamp 를 이미 갖고 있다. 아카이브는
    그 둘이 있어야 멱등 적재와 올바른 시간축이 된다. extract_turn 은 STM 용
    호출부가 그대로 쓰므로 시그니처를 바꾸지 않고 여기서 따로 뽑는다.
    """
    turn = extract_turn(line)
    if not turn:
        return None
    try:
        obj = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return None

    role, text = turn
    return {
        "role": role,
        "text": text,
        "uuid": obj.get("uuid") or None,
        "timestamp": obj.get("timestamp") or None,
        "session_uuid": obj.get("sessionId") or None,
        # 그 턴이 실제로 어느 디렉터리에서 일어났는지. 체크포인트의 프로젝트
        # 판정은 overlay 의 고정 workdir 을 쓰고 있어서, 하루에 여러 프로젝트를
        # 오가도 전부 한 프로젝트로 기록됐다(2026-09-17 실측: 30분 버킷 56개 중
        # 35개가 2개 이상 섞임). 사실은 여기 줄마다 남아 있다.
        "cwd": obj.get("cwd") or None,
    }


def extract_turn_records(lines: List[str]) -> List[dict]:
    records = []
    for line in lines:
        rec = extract_turn_record(line)
        if rec:
            records.append(rec)
    return records


def extract_turn_records_with_ends(spans: List[Tuple[str, int]]) -> List[Tuple[dict, int]]:
    """extract_turn_records 와 같은 판정. 각 레코드에 그 줄의 끝 바이트 offset 을 붙인다."""
    out = []
    for line, end in spans:
        rec = extract_turn_record(line)
        if rec:
            out.append((rec, end))
    return out


# ── 민감정보 마스킹 (규칙 기반 — 문맥 판단 아님, 알려진 패턴만) ─────────

_SECRET_PATTERNS = [
    (re.compile(r"sk-[A-Za-z0-9_-]{20,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._-]{20,}"), "Bearer [REDACTED_TOKEN]"),
    (re.compile(r"(?i)(api[_-]?key|token|secret|password|passwd)\s*[:=]\s*['\"]?[^\s'\",]{6,}"), r"\1=[REDACTED]"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "[REDACTED_EMAIL]"),
    (re.compile(r"\b01[016789]-?\d{3,4}-?\d{4}\b"), "[REDACTED_PHONE]"),
]

_SENSITIVE_PATH_MARKERS = (".env", "credentials.json", "id_rsa", ".pem", ".pfx")


def redact_secrets(text: str) -> str:
    """알려진 패턴(API 키/토큰/이메일/전화번호)만 마스킹한다.

    문맥적으로만 민감한 내용(예: '이건 회사 기밀이야')은 걸러내지 못한다 —
    이건 규칙 기반 필터의 근본적 한계이며 LLM 판단을 대체하지 않는다.
    """
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def looks_like_sensitive_file_reference(text: str) -> bool:
    return any(marker in text for marker in _SENSITIVE_PATH_MARKERS)
