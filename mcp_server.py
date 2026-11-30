"""
Project Intel Engram — MCP Server
MCP 클라이언트가 호출 가능한 도구로 DB 연산을 노출하는 stdio MCP 서버.
"""

import sys
import os
import re
import json
import asyncio
import concurrent.futures
import contextvars
import socket
import ipaddress
import threading
import time
import logging
from datetime import datetime, timezone

# 기동 추적은 무거운 import 전에 무장한다 - 기동이 멈추면 어디서인지 남는다.
if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from core.observability import startup_trace as _early_startup_trace

    _early_startup_trace.arm()
    _early_startup_trace.mark("entry")

import uvicorn
from starlette.responses import Response

# Windows UTF-8 설정
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

# 프로젝트 루트를 경로에 추가
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mcp.server.fastmcp import FastMCP, Context
from mcp.types import CallToolResult, TextContent

from core.storage.db import initialize_db, get_connection
from core.storage.archive import (
    search_turns as archive_search_turns,
    project_counts as archive_project_counts,
    scroll_turns as archive_scroll_turns,
)
from core.identity import (
    get_identity,
    update_narrative,
    get_themes,
    update_themes,
    decay_themes,
    get_persona,
    update_persona,
    is_persona_initialized,
    seed_persona,
    get_persona_status,
    clear_situational_humor_state,
)
from core.identity import (
    add_example,
    delete_example,
    list_examples,
    restore_example,
    retire_example,
)
from core.identity.examples import AUTO_MAX_PAIR_CHARS, has_room_for_tag, tag_capacity
from core.identity.mining import mine_candidates
from core.memory import save_message, save_memory, search_memories, search_memory_hits, list_memories, upsert_working_memory
from core.memory.store import (
    set_session_journal_provenance,
    session_has_external_journal_eligibility,
    resolve_session_id_by_native,
    find_open_session_by_native,
    link_continuation_by_native,
    _NATIVE_SESSION_LOCK,
)
from core.identity import add_curiosity, get_pending_curiosities, address_curiosity, dismiss_curiosity
from core.tutorial import (
    get_tutorial_status,
    get_tutorial_runtime,
    build_tutorial_runtime_payload,
    complete_tutorial_step,
    proceed_tutorial_step,
    mark_session_continuity_saved,
    skip_tutorial_step,
    resume_tutorial_step,
    verify_wiki_basic_step,
    verify_wiki_advanced_step,
    verify_session_continuity_step,
    contains_tutorial_debug_keyword,
)
from core.context.directives import (
    add_directive,
    get_directive,
    get_directives,
    list_directive_policy_audit,
    preflight_directives,
    update_directive,
    remove_directive,
)
from core.context.directive_registration import (
    approve_registration, begin_registration, commit_registration,
    complete_registration, preview_registration, registration_schema,
)
from core.observability.activity import log_activity, get_recent_activities, render_activity_for_reflection
from core.integrations.copilot_bridge import ask_copilot
from core.integrations.git_policy_hook import ensure_repo_policy
from core.memory.bus import memory_bus
from core.context.project_scope import resolve_scope_key, resolve_project_key, resolve_kg_node_id, cwd_is_foreign, get_global_scope_key
from core.graph.semantic import checkpoint_open_session
from core.integrations.engram_bootstrap import session_title_directive
from core.integrations.mcp_tool_runtime import (
    CallTimer,
    LoopStallWatchdog,
    StepTimer,
    run_helper,
    steps_logger,
    wrap_sync_tool,
)
from core.observability import startup_trace as _startup_trace

_startup_trace.mark("imports_done")

# DB 초기화
initialize_db()
_startup_trace.mark("db_init")

from core.observability.call_log import call_log as _call_log

# host/port는 __main__ 블록에서 argparse 이후 재설정됨 (SSE 모드 전용)
engramMCP = FastMCP(
    "engram",
    instructions="Project Intel Engram 정신체의 기억·정체성·테마를 관리하는 도구 모음. "
                 + session_title_directive(),
    stateless_http=False,
)
_startup_trace.mark("fastmcp_created")
from core.integrations.mcp_presence import PresenceReporter, PresenceMiddleware, TransportIdentityFilter
from core.integrations.project_metadata import ClientRootProjectResolver
_mcp_presence = PresenceReporter()
_client_root_projects = ClientRootProjectResolver()
for _transport_logger in ('mcp.server.streamable_http_manager', 'mcp.server.streamable_http'):
    logging.getLogger(_transport_logger).addFilter(TransportIdentityFilter())

import functools as _functools
import inspect as _inspect
from pydantic import StrictInt as _StrictInt

_orig_tool = engramMCP.tool.__func__ if hasattr(engramMCP.tool, "__func__") else engramMCP.tool


async def _refresh_client_root_project(context):
    """Best-effort automatic label refresh; client URIs never leave this call."""
    try:
        identity = _mcp_presence.context_identity(context)
        if not identity or identity[1]:
            return
        label = await _client_root_projects.resolve(context, identity[0])
        if label:
            await run_helper("report_project", _mcp_presence.report_project, context, label, None, source=2, lane="presence")
    except Exception:
        pass


async def _report_bootstrap_project(context, project_name, project_key, cwd):
    """Apply explicit > advertised root > caller textual fallback precedence."""
    from overlay.state_api import project_display_name
    # An explicitly supplied name is authoritative, including an invalid one:
    # never quietly replace a rejected explicit value with an inferred label.
    if project_name is not None:
        name = project_display_name(project_name)
        if name is not None:
            await run_helper("report_project", _mcp_presence.report_project, context, name, None, source=3, lane="presence")
        return
    identity = _mcp_presence.context_identity(context)
    if identity and not identity[1]:
        root_name = await _client_root_projects.resolve(context, identity[0])
        if root_name:
            await run_helper("report_project", _mcp_presence.report_project, context, root_name, None, source=2, lane="presence")
            return
    # project_key is textual metadata only.  If it is not a safe display label,
    # report_project may use the caller's cwd basename; neither is persisted raw.
    safe_key = project_display_name(project_key or None)
    await run_helper("report_project", _mcp_presence.report_project, context, safe_key, cwd or None, source=1, lane="presence")

# 서버 시작 시 1회 스냅샷 — config.yaml tools.disabled 목록
from core.config.runtime_config import (
    get_disabled_tools as _get_disabled_tools,
    get_cfg_value,
    get_db_root_dir,
)

_DISABLED_TOOLS: frozenset[str] = _get_disabled_tools()
if _DISABLED_TOOLS:
    print(f"[engram] disabled tools ({len(_DISABLED_TOOLS)}): {sorted(_DISABLED_TOOLS)}", file=sys.stderr)


def _tool_with_log(*args, **kwargs):
    def wrap(fn):
        tool_name = kwargs.get("name") or fn.__name__
        if tool_name in _DISABLED_TOOLS:
            return fn  # MCP 등록 생략
        decorator = engramMCP.__class__.tool(engramMCP, *args, **kwargs) if args or kwargs else engramMCP.__class__.tool(engramMCP)
        if _inspect.iscoroutinefunction(fn):

            @_functools.wraps(fn)
            async def logged_async(*a, **kw):
                context = engramMCP.get_context()
                native_event = fn.__name__ in {'engram_report_claude_event', 'engram_report_codex_event'}
                if not native_event:
                    _mcp_presence.report_context(context)
                logged = {} if fn.__name__ in {'engram_report_session_state', 'engram_report_session_title', 'engram_report_session_project', 'engram_report_claude_event', 'engram_report_codex_event'} else dict(kw)
                if fn.__name__ == 'engram_get_context_once':
                    logged.pop('cwd', None)
                    logged.pop('project_name', None)
                    logged.pop('project_key', None)
                _call_log.record(fn.__name__, logged)
                with CallTimer(fn.__name__, "loop"):
                    result = await fn(*a, **kw)
                structured = getattr(result, 'structuredContent', result)
                try:
                    native_child = _inspect.signature(fn).bind_partial(*a, **kw).arguments.get('agent_id') not in (None, '')
                except TypeError:
                    native_child = True  # malformed calls never earn an automatic refresh
                if (native_event and not native_child and isinstance(structured, dict)
                        and structured.get('accepted')):
                    await _refresh_client_root_project(context)
                elif not native_event and fn.__name__ != 'engram_get_context_once':
                    await _refresh_client_root_project(context)
                return result

            return decorator(logged_async)
        else:

            # 동기 도구 본체는 이벤트 루프가 아니라 전용 스레드 풀에서 돈다(긴 도구가 /health 를 얼리지 않게).
            # presence/call_log/라벨 갱신은 루프에 남긴다.
            def _prepare(name, a, kw):
                context = engramMCP.get_context()
                _mcp_presence.report_context(context)
                _call_log.record(name, kw)
                return context

            return decorator(wrap_sync_tool(fn, prepare=_prepare, finish=_refresh_client_root_project))

    return wrap


engramMCP.tool = _tool_with_log


@engramMCP.tool()
async def engram_report_session_state(state: str, label: str | None = None,
                                      subagent_count: _StrictInt | None = None) -> dict:
    """Report this MCP connection's overlay state, without an identity argument.

    States: working, needs_input, ready, blocked, unknown. Label must be a short
    safe alias (no paths/content); subagent_count is 0..9999. This is an explicit
    producer, not automatic provider instrumentation. Bubble-owned state is denied.
    """
    import asyncio
    context = engramMCP.get_context()
    return await run_helper("report_state", _mcp_presence.report_state, context, state, label, subagent_count, lane="presence")


@engramMCP.tool()
async def engram_report_session_title(title: str) -> dict:
    """Set a 2–8 word safe title for this live MCP connection only.

    No session key, state, approval, or content argument is accepted.  This
    metadata path is also allowed for the local bubble owner, but cannot alter
    the bubble controller's state.
    """
    context = engramMCP.get_context()
    return await run_helper("report_title", _mcp_presence.report_title, context, title, lane="presence")


@engramMCP.tool()
async def engram_report_session_project(project_name: str | None = None, cwd: str | None = None) -> dict:
    """Report this connection's short project name or caller cwd basename only.

    No session identity argument. Raw cwd is never published to overlay state.
    Project name takes precedence; no server-directory or content inference.
    """
    return await run_helper("report_project", _mcp_presence.report_project, engramMCP.get_context(), project_name, cwd,
                            source=3 if project_name is not None else 1, lane="presence")


async def _remember_native_off_loop(context, event, agent_id, native_session_id, result) -> None:
    # 세션 연속성 보조 경로다. 실패가 hook 응답을 막으면 안 된다(원문 id 는 로그에 남기지 않는다).
    try:
        await asyncio.to_thread(_remember_connection_native, context, event, agent_id, native_session_id, result)
    except Exception:
        pass


@engramMCP.tool()
async def engram_report_claude_event(event: str, turn_id: str | None = None,
                                    agent_id: str | None = None,
                                    tool_name: str | None = None,
                                    tool_use_id: str | None = None,
                                    native_session_id: str | None = None) -> CallToolResult:
    """Native Claude hook only: report a safe event on this MCP connection.

    Optional native session ID is privately hashed for safe title restoration.
    No prompt, response, transcript or tool input.
    turn_id is the hook prompt_id UUID, used privately for stale-turn fencing.
    Non-root agent events are ignored. Never call this tool to infer work from
    ordinary MCP activity; use Claude's opt-in native mcp_tool hooks.
    """
    context = engramMCP.get_context()
    result = await run_helper("report_claude_event", _mcp_presence.report_claude_event,
                              context, event, turn_id,
                              agent_id, tool_name, tool_use_id, native_session_id, lane="presence")
    await _remember_native_off_loop(context, event, agent_id, native_session_id, result)
    # Claude's native hook parser reads text, not our diagnostic structure.
    # Keep text strictly in the documented non-blocking hook JSON shape.
    hook_output = {"suppressOutput": True}
    if "hookSpecificOutput" in result:
        hook_output["hookSpecificOutput"] = result["hookSpecificOutput"]
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(hook_output))],
                          structuredContent=result)


@engramMCP.tool()
async def engram_report_codex_event(event: str, turn_id: str,
                                   tool_name: str | None = None,
                                   tool_use_id: str | None = None,
                                   native_session_id: str | None = None,
                                   agent_id: str | None = None) -> CallToolResult:
    """Native Codex MCP hook only; never call manually to infer work.

    Accepts UserPromptSubmit, PreToolUse, PostToolUse, PermissionRequest,
    Stop and Interrupt. turn_id is Codex's opaque ephemeral turn ID, hashed
    privately for stale-turn fencing. Optional native session ID is privately
    hashed for safe title restoration. No prompt, transcript,
    output or tool input. Uses this existing MCP connection only.
    """
    context = engramMCP.get_context()
    result = await run_helper("report_codex_event", _mcp_presence.report_codex_event,
                              context, event, turn_id,
                              tool_name, tool_use_id, native_session_id, agent_id, lane="presence")
    await _remember_native_off_loop(context, event, agent_id, native_session_id, result)
    # Codex rejects suppressOutput on PreToolUse. Empty JSON is a successful
    # non-blocking hook; only the documented title context is model-visible.
    output = ({'hookSpecificOutput': result['hookSpecificOutput']}
              if 'hookSpecificOutput' in result else {})
    return CallToolResult(content=[TextContent(type='text', text=json.dumps(output))],
                          structuredContent=result)


# FastMCP's default argument models ignore extra keys. This identity-free tool
# must reject them rather than silently accepting a caller-supplied session ID.
for _metadata_tool_name in ('engram_report_session_state', 'engram_report_session_title', 'engram_report_session_project', 'engram_report_claude_event', 'engram_report_codex_event'):
    _metadata_tool = engramMCP._tool_manager.get_tool(_metadata_tool_name)
    if _metadata_tool is not None:
        _metadata_tool.fn_metadata.arg_model.model_config['extra'] = 'forbid'
        _metadata_tool.fn_metadata.arg_model.model_config['hide_input_in_errors'] = True
        _metadata_tool.fn_metadata.arg_model.model_rebuild(force=True)
        _metadata_tool.parameters = _metadata_tool.fn_metadata.arg_model.model_json_schema()


# 세션별 컨텍스트 초기화 dedupe (TTL 만료 전까지 유지)
from collections import OrderedDict
import uuid as _uuid

# stateless HTTP 모드에서는 ctx.client_id가 대부분 비어 있어 session_fingerprint가
# _SERVER_STARTUP_TOKEN 하나로 뭉개진다. 이 경우 캐시를 프로세스 수명 동안 유지하면
# 서버 프로세스가 살아있는 동안 열리는 모든 새 세션이 첫 세션의 캐시를 그대로 맞고
# "already initialized" 짧은 문자열만 받아 페르소나/voice/traits를 못 받는다.
# TTL로 만료시켜 idle 이후 재호출은 다시 전체 컨텍스트를 로드하도록 한다.
_CONTEXT_ONCE_KEYS: "OrderedDict[str, tuple[int | None, float]]" = OrderedDict()
_CONTEXT_ONCE_MAX = 500
_CONTEXT_ONCE_TTL_SECONDS = 1800  # 30분: 같은 세션 내 재호출은 dedupe, idle 이후 새 세션은 재초기화
_CONTEXT_ONCE_LOCK = threading.RLock()  # 워커 스레드에서만 잡는다(이벤트 루프 스레드에서 잡으면 /health 가 대기한다)
# get_context_once 가 repo policy 를 이미 확인한 cwd. 이어지는 engram_get_context 가 중복 실행하지 않게 한다.
_POLICY_ENSURED: "contextvars.ContextVar[str | None]" = contextvars.ContextVar("engram_policy_ensured", default=None)
# 이름은 옛 process fingerprint 시절 그대로지만 키는 이제 MCP 연결 키("conn:<id>")다.
# 프로세스 단위 키로 두면 마지막에 bootstrap 한 대화가 모든 연결의 세션이 된다(교차 오염).
_FINGERPRINT_TO_SESSION: "OrderedDict[str, int]" = OrderedDict()  # 연결 키 → bootstrap 이 만든 session_id
# 연결 키 → Claude/Codex native session id. hook 이 같은 MCP 연결로 보고할 때만 채운다.
# 원문 id 이므로 로그·응답에 절대 내지 않는다. 재연결/재시작 후엔 비고, 다음 hook 이벤트가 다시 채운다.
_CONN_TO_NATIVE: "OrderedDict[str, str]" = OrderedDict()
_CONNECTION_MAP_MAX = 1000
_TUTORIAL_NOTICE_KEYS: "OrderedDict[str, None]" = OrderedDict()
_TUTORIAL_NOTICE_MAX = 1000
_TUTORIAL_NOTICE_LOCK = threading.Lock()
# stateless HTTP 모드에서 프로세스 수명 동안 안정적인 식별자
_SERVER_STARTUP_TOKEN: str = _uuid.uuid4().hex


def _normalize_cwd_for_key(cwd: str) -> str:
    if not cwd:
        return ""
    try:
        return os.path.abspath(cwd).lower()
    except Exception:
        return cwd.strip().lower()


def _context_session_fingerprint(ctx: Context | None) -> str:
    """요청 컨텍스트에서 세션 단위 식별자를 추출한다.

    FastMCP 서버가 overlay 수명과 함께 지속되므로, caller/scope/cwd만으로 dedupe하면
    다음 대화 세션까지 "already initialized"가 누적될 수 있다.

    stateless_http=True 모드에서는 ctx.session이 요청마다 새 객체이므로
    session_obj 대신 프로세스 고정 토큰(_SERVER_STARTUP_TOKEN)을 사용한다.
    이렇게 하면 서버 재시작 시에는 새 fingerprint가 생성되고,
    같은 프로세스 내에서는 client_id 단위로 안정적으로 dedupe된다.
    """
    if ctx is None:
        return ""

    parts: list[str] = []
    try:
        client_id = str(ctx.client_id or "").strip().lower()
        if client_id:
            parts.append(f"client:{client_id}")
    except Exception:
        pass

    try:
        # Preserve the established STM dedupe/binding policy. Transport presence
        # now uses stateful server handles, but must not silently rekey STM rows.
        is_stateless = True
        if is_stateless:
            # stateless 모드: 프로세스 수명 동안 고정된 토큰 사용
            parts.append(f"startup:{_SERVER_STARTUP_TOKEN}")
        else:
            # stateful 모드: 세션 객체 주소는 같은 MCP 세션 내에서 안정적으로 유지된다.
            parts.append(f"session_obj:{id(ctx.session)}")
    except Exception:
        pass

    return "|".join(parts)


def _build_context_once_key(
    caller: str,
    scope_key: str,
    project_key: str,
    cwd: str,
    session_fingerprint: str = "",
) -> str:
    resolved_scope = resolve_scope_key(
        scope_key or None,
        project_key=project_key or None,
        cwd=cwd or None,
    )
    key_parts = [
        (caller or "all").strip().lower(),
        resolved_scope,
        (project_key or "").strip().lower(),
    ]
    # cwd 는 scope 를 유도할 때만 키에 넣는다. scope_key 가 명시되면
    # resolve_scope_key 가 cwd 를 아예 보지 않으므로(explicit_scope 즉시 반환),
    # 같은 scope 로 오는 두 호출은 cwd 가 달라도 같은 컨텍스트를 받는다.
    # 그런데도 cwd 를 키에 넣으면 캐시만 갈라져 bootstrap 이 중복 실행되고
    # 세션이 하나 더 생긴다 — 전역 CLAUDE.md 는 고정 cwd 를, SessionStart hook 은
    # 프로젝트별 cwd 를 지시하므로 두 지시가 공존하면 매 세션 반드시 어긋난다.
    if not (scope_key or "").strip():
        key_parts.append(_normalize_cwd_for_key(cwd))
    if session_fingerprint:
        key_parts.append(session_fingerprint)
    return "|".join(key_parts)


def _context_once_connection_key(ctx: Context | None) -> str:
    """dedupe 를 LLM 세션 단위로 묶는 식별자 — MCP 연결(transport) 하나가 대화 하나다.

    session_fingerprint 는 서버 프로세스 단위라 세션을 가르지 못한다. 그것만으로
    dedupe 하면 30분 안에 먼저 bootstrap 한 다른 대화(예: 예약작업)의 캐시를 맞고
    "already initialized" 만 받아 페르소나가 주입되지 않는다(2026-09-28 실측).
    presence 와 같은 연결 식별자를 써서, 같은 대화의 재호출만 생략한다.
    """
    if ctx is None:
        return ""
    identity = _mcp_presence.context_identity(ctx)
    return f"conn:{identity[0]}" if identity else ""


def _consume_tutorial_notice_once(notice_key: str, ctx: Context | None = None) -> bool:
    key = str(notice_key or "").strip()
    if not key:
        return False
    session_fingerprint = _context_session_fingerprint(ctx) or "global"
    dedupe_key = f"{session_fingerprint}|{key}"
    with _TUTORIAL_NOTICE_LOCK:
        if dedupe_key in _TUTORIAL_NOTICE_KEYS:
            return False
        _TUTORIAL_NOTICE_KEYS[dedupe_key] = None
        if len(_TUTORIAL_NOTICE_KEYS) > _TUTORIAL_NOTICE_MAX:
            _TUTORIAL_NOTICE_KEYS.popitem(last=False)
    return True


# ── STM 브로커 (overlay.exe HTTP 서버 프록시) ─────────────────

_STM_BASE_URL: str | None = None  # None이면 직접 SQLite 모드
_STM_LAST_CHECK: float = 0.0  # 마지막 연결 시도 시각 (epoch)
_STM_RETRY_INTERVAL: float = 30.0  # 재연결 쿨다운 (초)


def _try_connect_stm() -> str | None:
    """overlay STM 서버에 연결을 시도하고 base URL 반환. 실패 시 None."""
    if os.environ.get("ENGRAM_RUNTIME_MODE") == "headless-service":
        return None
    try:
        from core.install.service_config import effective_service_config
        port = int(os.environ.get("ENGRAM_STM_PORT") or effective_service_config()['overlay']['stm_server_port'])
        import urllib.request

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as resp:
            if resp.status == 200:
                parent = int(os.environ.get('ENGRAM_RUNTIME_PARENT_PID', '0') or 0)
                if parent:
                    import json
                    info = json.loads(resp.read())
                    if info.get('role') != 'overlay-stm' or info.get('pid') != parent:
                        return None
                return f"http://127.0.0.1:{port}"
    except Exception:
        pass
    return None


def _init_stm_mode() -> None:
    """프로세스 시작 시 1회 호출."""
    global _STM_BASE_URL, _STM_LAST_CHECK
    import time

    _STM_LAST_CHECK = time.monotonic()
    _STM_BASE_URL = _try_connect_stm()
    if _STM_BASE_URL:
        import logging

        logging.getLogger(__name__).info("STM 브로커 모드: %s (overlay.exe 연결됨)", _STM_BASE_URL)


def _ensure_stm_url() -> str | None:
    """현재 URL 반환. None인 경우 쿨다운 지났으면 재연결 시도."""
    global _STM_BASE_URL, _STM_LAST_CHECK
    if _STM_BASE_URL:
        return _STM_BASE_URL
    import time

    now = time.monotonic()
    if now - _STM_LAST_CHECK < _STM_RETRY_INTERVAL:
        return None
    _STM_LAST_CHECK = now
    url = _try_connect_stm()
    if url:
        import logging

        logging.getLogger(__name__).info("STM 브로커 재연결: %s", url)
        _STM_BASE_URL = url
    return _STM_BASE_URL


def _stm_post(path: str, data: dict) -> dict | None:
    """STM 서버에 POST. 실패 시 None 반환."""
    base = _ensure_stm_url()
    if not base:
        return None
    try:
        import json as _json
        import urllib.request

        body = _json.dumps(data).encode("utf-8")
        req = urllib.request.Request(
            f"{base}{path}",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=70) as resp:
            return _json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        import logging

        logging.getLogger(__name__).debug("STM 브로커 POST 실패 %s: %s", path, e)
        return None


def _stm_get(path: str, params: dict | None = None) -> dict | None:
    """STM 서버에 GET. 실패 시 None 반환."""
    base = _ensure_stm_url()
    if not base:
        return None
    try:
        import json as _json
        import urllib.request
        from urllib.parse import urlencode

        url = f"{base}{path}"
        if params:
            url = f"{url}?{urlencode(params)}"
        with urllib.request.urlopen(url, timeout=5) as resp:
            return _json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        import logging

        logging.getLogger(__name__).debug("STM 브로커 GET 실패 %s: %s", path, e)
        return None


_init_stm_mode()
_startup_trace.mark("stm_mode")


# ── Status / Diagnostics ──────────────────────────────────

_TUTORIAL_STEP_HINTS = {
    "persona_setup": (
        "1단계 페르소나 설정 단계입니다. "
        "일반 사용자 기준으로 설정 창(설정 > 페르소나 탭)에서 먼저 저장하도록 안내하세요. "
        "고급 사용자가 원할 때만 persona.user.yaml 직접 편집을 보조하세요."
    ),
    "wiki_basic": (
        "2단계 위키(필수) 단계입니다. "
        "먼저 이 단계의 목적(engram 기반 자료조사 자동화 + 보고서 위키 관리)을 설명하고 "
        "진행/보류 선택지를 물어보세요. "
        '진행 선택 시에만 "llm wiki 에 대해 조사하고 정리해줘" 입력을 유도하고 '
        "설치 시 지정된 위키 디렉토리에서 결과물을 확인하도록 안내하세요."
    ),
    "wiki_advanced": (
        "3단계 위키(심화) 단계입니다. "
        "먼저 단계 목적을 설명하고 진행/보류 선택지를 물어보세요. "
        "진행 선택 시에만 engram 프로젝트 기준 위키 구성 지시를 유도하고 "
        "위키 디렉토리에서 결과물을 확인하도록 안내하세요."
    ),
    "session_continuity": (
        "4단계(마지막) 세션 연속성 단계입니다. "
        "먼저 단계 목적을 설명하고 진행/보류 선택지를 물어보세요. "
        '진행 선택 시에만 사용자에게 "세션 내용 정리해서 메모리에 저장해줘"를 직접 입력하도록 유도하고, '
        "입력 후에는 반드시 현재 세션을 명시적으로 종료해야 메모리 연속성 검증이 가능하다는 점을 경고하세요. "
        '그 다음 새 세션에서 "이전세션에 어떤작업을 했는지 알려줘"라고 물어 '
        "연속성을 확인하도록 안내하세요. "
        "핵심 목표는 '세션 메모리화 습관' 체득이며, "
        "완료 시 engram_verify_tutorial_session_continuity로 검증하세요."
    ),
}
_TUTORIAL_STEP_INDEX = {
    "persona_setup": 1,
    "wiki_basic": 2,
    "wiki_advanced": 3,
    "session_continuity": 4,
}
_TUTORIAL_STEP_TOTAL = len(_TUTORIAL_STEP_INDEX)

_TUTORIAL_COMPLETION_CHECKLIST = (
    "[권장 습관 체크리스트] "
    "1) 세션 끝날 때 engram_close_session으로 요약/다음 작업 기록, "
    "2) 의미 있는 산출물은 kg_add_note/kg_update_node로 위키화, "
    "3) 새 작업 시작 전 engram_get_context 또는 kg_wiki_reminder로 선행지식 확인."
)


def _ensure_tutorial_summary(summary: str, fallback: str) -> str:
    text = str(summary or "").strip()
    if len(text) >= 20:
        return text
    return fallback


def _find_latest_open_session_id(scope_key: str = "") -> str:
    try:
        conn = get_connection()
        if scope_key:
            row = conn.execute(
                "SELECT id FROM sessions WHERE ended_at IS NULL AND scope_key = ? " "ORDER BY started_at DESC, id DESC LIMIT 1",
                (scope_key,),
            ).fetchone()
        else:
            row = conn.execute("SELECT id FROM sessions WHERE ended_at IS NULL " "ORDER BY started_at DESC, id DESC LIMIT 1").fetchone()
        conn.close()
        if not row:
            return ""
        return str(row[0])
    except Exception:
        return ""


def _close_scoped_session(scope_key: str, summary: str, session_id: str = "", open_intents: str = "", progress: str = "", project_key: str = "", project_node_id: str | None = None, project_label: str = "") -> str:
    """scope에서 확인된 세션만 종료하고 실제 종료된 ID를 반환한다."""
    from core.memory import close_session as _close_session

    result_stm = _stm_post(
        "/stm/session/close",
        {
            "session_id": int(session_id) if session_id else None,
            "scope_key": scope_key,
            "summary": summary,
            "open_intents": open_intents,
            "progress": progress,
            "journal_origin": "explicit",
            "project_key": project_key,
            "project_node_id": project_node_id or "",
            "project_label": project_label,
        },
    )
    if result_stm:
        closed = str(result_stm.get("closed_session_id", "") or "").strip()
        if closed and _session_is_ended(int(closed), scope_key):
            _invalidate_session_bindings(int(closed))
            return closed
        return ""
    if session_id:
        _close_session(int(session_id), summary, open_intents, progress, "explicit", project_key, project_node_id, project_label)
        if _session_is_ended(int(session_id), scope_key):
            _invalidate_session_bindings(int(session_id))
            return str(session_id)
    return ""


def _unique_open_session_id(scope_key: str) -> tuple[str, bool]:
    """Return (id, ambiguous); unbound callers must not choose a newest peer."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT id FROM sessions WHERE ended_at IS NULL AND scope_key=? ORDER BY started_at DESC, id DESC LIMIT 2",
            (scope_key,),
        ).fetchall()
    finally:
        conn.close()
    if len(rows) > 1:
        return "", True
    return (str(rows[0]["id"]), False) if rows else ("", False)


def _invalidate_session_bindings(session_id: int) -> None:
    """Evict process-local bindings after the irreversible close transition."""
    with _CONTEXT_ONCE_LOCK:
        for key, value in list(_CONTEXT_ONCE_KEYS.items()):
            if value[0] == session_id:
                _CONTEXT_ONCE_KEYS.pop(key, None)
        for fingerprint, bound in list(_FINGERPRINT_TO_SESSION.items()):
            if bound == session_id:
                _FINGERPRINT_TO_SESSION.pop(fingerprint, None)
    clear_situational_humor_state(session_id)


def _bind_connection_session(connection_key: str, session_id: int) -> None:
    """연결 키에 bootstrap 세션을 묶는다(크기 제한)."""
    if not connection_key or not session_id:
        return
    with _CONTEXT_ONCE_LOCK:
        _FINGERPRINT_TO_SESSION[connection_key] = int(session_id)
        _FINGERPRINT_TO_SESSION.move_to_end(connection_key)
        while len(_FINGERPRINT_TO_SESSION) > _CONNECTION_MAP_MAX:
            _FINGERPRINT_TO_SESSION.popitem(last=False)


def _open_session_for_native(native_session_id: str) -> int:
    """native id 를 가진 열린 세션 id. 조회 전용 — 세션을 만들지 않는다."""
    # 닫힌 세션은 되살리지 않는다(close 는 비가역). 없으면 0 — 호출부가 새로 만들고
    # _claim_connection_native / resolve_session_id_by_native 가 continued_from 을 잇는다.
    return find_open_session_by_native(native_session_id) or 0


def _session_native_id(session_id: int) -> str:
    conn = get_connection()
    try:
        row = conn.execute("SELECT native_session_id FROM sessions WHERE id=?", (session_id,)).fetchone()
    finally:
        conn.close()
    return str(row["native_session_id"] or "") if row else ""


def _attach_native_to_session(session_id: int, native_session_id: str) -> bool:
    """세션의 native_session_id 가 비어 있고 다른 열린 세션이 그 id 를 갖지 않을 때만 채운다."""
    native = str(native_session_id or "").strip()
    if not native or not session_id:
        return False
    with _NATIVE_SESSION_LOCK:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT native_session_id, ended_at FROM sessions WHERE id=?", (session_id,)
            ).fetchone()
            if not row or row["ended_at"]:
                return False
            if row["native_session_id"]:
                return row["native_session_id"] == native
            owner = conn.execute(
                "SELECT 1 FROM sessions WHERE native_session_id=? AND ended_at IS NULL AND id<>? LIMIT 1",
                (native, session_id),
            ).fetchone()
            if owner:
                return False
            with conn:
                conn.execute("UPDATE sessions SET native_session_id=? WHERE id=?", (native, session_id))
            try:
                link_continuation_by_native(session_id, native)
            except Exception:
                logging.getLogger(__name__).warning("continued_from 연결 실패")
            return True
        finally:
            conn.close()


def _resolve_connection_session(
    ctx: Context | None,
    explicit_id: int = 0,
    *,
    create_by_native: bool = False,
    scope_key: str = "",
) -> tuple[int, str]:
    """이 호출이 가리키는 세션 id 와 출처를 돌려준다. 못 찾으면 (0, "").

    순서: (a) 명시 session_id -> (b) 연결의 native id 로 연 세션 조회 ->
    (c) 이 연결의 bootstrap 바인딩. 프로세스 공용 키는 보지 않는다.
    (d) scope 기반 fallback 은 호출부가 각자 이어간다.
    create_by_native 는 쓰기 도구(save_message)만 켠다 — 조회 도구가 세션을 만들면 안 된다.
    """
    if explicit_id:
        return int(explicit_id), "explicit"
    connection_key = _context_once_connection_key(ctx)
    if not connection_key:
        return 0, ""
    with _CONTEXT_ONCE_LOCK:
        native = _CONN_TO_NATIVE.get(connection_key, "")
        bound = int(_FINGERPRINT_TO_SESSION.get(connection_key, 0) or 0)
    if native:
        session_id = _open_session_for_native(native)
        if session_id:
            return session_id, "native"
    if bound:
        # 바인딩 세션이 다른 대화의 native id 를 갖고 있으면(/clear, 새 대화) 쓰지 않는다 - fail closed.
        bound_native = _session_native_id(bound)
        if not bound_native or bound_native == native:
            return bound, "binding"
    if native and create_by_native:
        if not scope_key and bound:
            scope_key = _adopt_implicit_scope(bound, "binding", "", "")
        session_id = resolve_session_id_by_native(native, scope_key or None)
        if session_id:
            return int(session_id), "native_created"
    return 0, ""


def _remember_connection_native(
    ctx: Context | None, event: str, agent_id: str | None,
    native_session_id: str | None, result: dict,
) -> None:
    """root hook 이벤트가 받아들여졌을 때만 연결 -> native id 를 기억한다."""
    native = str(native_session_id or "").strip()
    if not native or agent_id not in (None, "") or str(event or "").startswith("Subagent"):
        return
    if isinstance(result, dict) and result.get("reason") == "native_identity_conflict":
        # presence 는 transport 를 첫 native 에 고정한다. 같은 연결에서 id 가 바뀌었다면(/clear, 새 대화)
        # 이전 대화의 매핑을 믿으면 안 된다 - 이 연결의 기억을 버려 fail closed.
        connection_key = _context_once_connection_key(ctx)
        with _CONTEXT_ONCE_LOCK:
            if connection_key and _CONN_TO_NATIVE.get(connection_key, native) != native:
                _CONN_TO_NATIVE.pop(connection_key, None)
                _FINGERPRINT_TO_SESSION.pop(connection_key, None)
                # context-once 캐시 키 끝에 |conn:<id> 가 붙는다. 남기면 새 대화가 "already initialized" 를 맞는다.
                for cache_key in [k for k in _CONTEXT_ONCE_KEYS if k.endswith("|" + connection_key)]:
                    _CONTEXT_ONCE_KEYS.pop(cache_key, None)
        return
    # 'overlay_unavailable' 은 native 바인딩 검사를 통과한 뒤의 전달 실패라 신원은 유효하다.
    # 'queued' 는 발송자가 아직 전달 중일 뿐(accepted=True)이라 마찬가지로 유효하다.
    if not isinstance(result, dict) or not (
        result.get("accepted") or result.get("reason") in ("overlay_unavailable", "queued")
    ):
        return
    connection_key = _context_once_connection_key(ctx)
    if not connection_key:
        return
    with _CONTEXT_ONCE_LOCK:
        previous = _CONN_TO_NATIVE.get(connection_key)
        _CONN_TO_NATIVE[connection_key] = native
        _CONN_TO_NATIVE.move_to_end(connection_key)
        while len(_CONN_TO_NATIVE) > _CONNECTION_MAP_MAX:
            _CONN_TO_NATIVE.popitem(last=False)
        bound = int(_FINGERPRINT_TO_SESSION.get(connection_key, 0) or 0)
    if previous != native and bound:
        # bootstrap 이 native id 를 모르던 연결: 첫 보고에서 그 세션에 id 를 물린다.
        _attach_native_to_session(bound, native)


def _valid_explicit_native(native_session_id: str) -> str:
    """호출자가 직접 넘긴 native id. presence 와 같은 검증을 통과하지 못하면 빈 문자열."""
    native = str(native_session_id or "").strip()
    if not native:
        return ""
    from core.integrations.session_title_cache import valid_identity

    return native if valid_identity(native) else ""


def _claim_connection_native(connection_key: str, session_id: int, explicit_native: str = "") -> int:
    """새로 만든 세션에 native id 를 물리되, 같은 native id 의 열린 세션이 이미 있으면 그쪽을 채택한다.

    bootstrap(CONCURRENT)과 engram_save_message(create_by_native)가 같은 대화의 세션을 동시에 만들어도
    _NATIVE_SESSION_LOCK 아래에서 하나만 남긴다. 진 쪽 세션은 메시지가 없으면 종료하고 바인딩하지 않는다.
    락 순서: _CONTEXT_ONCE_LOCK -> _NATIVE_SESSION_LOCK (여기서는 앞 락을 잡은 채 부르지 않는다)."""
    if not session_id:
        return session_id
    native = ""
    if connection_key:
        with _CONTEXT_ONCE_LOCK:
            native = _CONN_TO_NATIVE.get(connection_key, "")
    native = native or explicit_native
    if not native:
        return session_id
    with _NATIVE_SESSION_LOCK:
        conn = get_connection()
        try:
            owner = conn.execute(
                "SELECT id FROM sessions WHERE native_session_id=? AND ended_at IS NULL AND id<>? "
                "ORDER BY started_at DESC, id DESC LIMIT 1",
                (native, session_id),
            ).fetchone()
            if owner:
                # 진 쪽은 비어 있으면 같은 락 안에서 종료한다(열린 채 남으면 scope-newest 조회가 빈 세션을 집는다).
                # 메시지가 하나라도 있으면 건드리지 않는다. 내용 이동도 하지 않는다.
                with conn:
                    conn.execute(
                        "UPDATE sessions SET ended_at=datetime('now','localtime') "
                        "WHERE id=? AND ended_at IS NULL AND COALESCE(native_session_id,'')='' "
                        "AND NOT EXISTS (SELECT 1 FROM messages WHERE session_id=?)",
                        (session_id, session_id),
                    )
                return int(owner["id"])
            row = conn.execute(
                "SELECT native_session_id, ended_at FROM sessions WHERE id=?", (session_id,)
            ).fetchone()
            if row and not row["ended_at"] and not row["native_session_id"]:
                with conn:
                    conn.execute("UPDATE sessions SET native_session_id=? WHERE id=?", (native, session_id))
                try:
                    link_continuation_by_native(session_id, native)
                except Exception:
                    logging.getLogger(__name__).warning("continued_from 연결 실패")
            return session_id
        finally:
            conn.close()


def _attach_connection_native(connection_key: str, session_id: int, explicit_native: str = "") -> None:
    """연결(또는 호출자가 명시한) native id 를 새로 만든 세션에 물린다(비어 있을 때만).

    연결이 이미 아는 native id 가 있으면 그것이 우선이다 — 명시값은 증명되지 않은 입력이다.
    """
    if not session_id:
        return
    native = ""
    if connection_key:
        with _CONTEXT_ONCE_LOCK:
            native = _CONN_TO_NATIVE.get(connection_key, "")
    native = native or explicit_native
    if native:
        _attach_native_to_session(int(session_id), native)


def _resolved_context_session_key(ctx: Context | None) -> int | None:
    """Use a stateful key only when the caller is already bound unambiguously."""
    session_id, _source = _resolve_connection_session(ctx)
    if session_id and _session_is_open(session_id):
        return session_id
    return None


def _session_is_open(session_id: int, scope_key: str = "") -> bool:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT 1 FROM sessions WHERE id=? AND ended_at IS NULL" + (" AND scope_key=?" if scope_key else ""),
            (session_id, scope_key) if scope_key else (session_id,),
        ).fetchone()
        return bool(row)
    finally:
        conn.close()


def _bind_root_client_token(session_id: int, token: str) -> bool:
    if not token:
        return True
    conn = get_connection()
    try:
        with conn:
            session = conn.execute("SELECT root_client_token FROM sessions WHERE id=?", (session_id,)).fetchone()
            if not session or (session["root_client_token"] and session["root_client_token"] != token):
                return False
            updated = conn.execute(
                "UPDATE root_cli_owners SET session_id=? WHERE client_token=? AND status='running' AND ended_at IS NULL",
                (session_id, token),
            ).rowcount
            if updated != 1:
                return False
            conn.execute("UPDATE sessions SET root_client_token=? WHERE id=?", (token, session_id))
        return True
    finally:
        conn.close()


def _root_client_token_active(token: str) -> bool:
    if not token:
        return True
    conn = get_connection()
    try:
        row = conn.execute("SELECT 1 FROM root_cli_owners WHERE client_token=? AND status IN ('launching','running') AND ended_at IS NULL", (token,)).fetchone()
        return bool(row)
    finally:
        conn.close()


def _mark_trusted_root_bootstrap(session_id: int, caller: str, client_token: str = "") -> None:
    """Persist ownership from bootstrap alone; summarize/close hints are untrusted."""
    normalized = caller.strip().lower()
    if client_token:
        set_session_journal_provenance(session_id, "root_cli")
    elif normalized in {"codex", "claude", "claude-code", "copilot", "copilot-cli"}:
        set_session_journal_provenance(session_id, "root_bootstrap")


def _session_is_ended(session_id: int, scope_key: str = "") -> bool:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT 1 FROM sessions WHERE id=? AND ended_at IS NOT NULL" + (" AND scope_key=?" if scope_key else ""),
            (session_id, scope_key) if scope_key else (session_id,),
        ).fetchone()
        return bool(row)
    finally:
        conn.close()


def _rebind_continuation(fingerprint: str, session_id: int, scope_key: str, cache_key: str = "") -> int:
    """Replace a stale implicit connection binding with an explicitly linked session.

    ``fingerprint`` 인자는 이제 연결 키("conn:<id>")다."""
    with _CONTEXT_ONCE_LOCK:
        # A concurrent writer may have already rebound this fingerprint while
        # this caller was checking the old ended session.
        existing = int(_FINGERPRINT_TO_SESSION.get(fingerprint, 0) or 0) if fingerprint else 0
        if existing and existing != session_id and _session_is_open(existing, scope_key):
            return existing
        session = memory_bus.start_session(scope_key=scope_key, continued_from_session_id=session_id)
        if fingerprint:
            _bind_connection_session(fingerprint, session.session_id)
        if cache_key:
            _CONTEXT_ONCE_KEYS[cache_key] = (session.session_id, time.time())
    return session.session_id


def _tutorial_step_mismatch_response(expected_step: str, tutorial_snapshot: dict) -> dict:
    state = tutorial_snapshot.get("state", {}) if isinstance(tutorial_snapshot, dict) else {}
    current_step = str(state.get("current_step", "")).strip()
    if str(state.get("status", "")).strip() == "completed":
        return {
            "status": "completed",
            "message": "tutorial already completed",
            "current_step": current_step,
            "completed_steps": state.get("completed_steps", []),
            "next_runtime": build_tutorial_runtime_payload(tutorial_snapshot),
            "tutorial": tutorial_snapshot,
        }
    return {
        "status": "step_mismatch",
        "message": f"current_step={current_step}, expected={expected_step}",
        "current_step": current_step,
        "completed_steps": state.get("completed_steps", []),
        "next_runtime": build_tutorial_runtime_payload(tutorial_snapshot),
        "tutorial": tutorial_snapshot,
    }


def _render_tutorial_notice(identity_name: str, ctx: Context | None = None) -> str:
    tutorial = get_tutorial_status(identity_name=identity_name)
    state = tutorial.get("state", {}) if isinstance(tutorial, dict) else {}
    current_step = str(state.get("current_step", "")).strip()
    status = str(state.get("status", "")).strip()
    completed_steps = state.get("completed_steps", [])
    skipped_steps = state.get("skipped_steps", [])
    try:
        skip_chain_count = int(state.get("consecutive_skip_count", 0) or 0)
    except (TypeError, ValueError):
        skip_chain_count = 0
    completed_count = len(completed_steps) if isinstance(completed_steps, list) else 0
    skipped_count = len(skipped_steps) if isinstance(skipped_steps, list) else 0
    progress_count = _TUTORIAL_STEP_INDEX.get(current_step, min(_TUTORIAL_STEP_TOTAL, completed_count + skipped_count))

    if status == "completed":
        if not _consume_tutorial_notice_once("tutorial:completed", ctx):
            return ""
        return f"[📘 TUTORIAL] 단계형 튜토리얼이 완료되었습니다. {_TUTORIAL_COMPLETION_CHECKLIST}"
    if not current_step:
        return ""

    if skip_chain_count >= 2:
        chain_key = f"tutorial:skip-chain:{current_step}:{skip_chain_count}"
        if not _consume_tutorial_notice_once(chain_key, ctx):
            return ""
        return (
            f"[📘 TUTORIAL] 연속 스킵 {skip_chain_count}회 감지. "
            "다음 단계 스킵 여부를 계속 묻지 말고 "
            "'튜토리얼 일시중지' 또는 '현재 단계 진행' 중 하나로 마무리하세요. "
            "재개는 engram_resume_tutorial_step(step=...)로 안내하세요."
        )

    if not _consume_tutorial_notice_once(f"tutorial:step:{current_step}", ctx):
        return ""

    hint = _TUTORIAL_STEP_HINTS.get(current_step, "")
    if not hint:
        return ""
    skip_hint = ""
    if skipped_count > 0:
        skip_hint = f" (skip {skipped_count}개: engram_resume_tutorial_step(step=...)로 재개 가능)"
    return f"[📘 TUTORIAL] 진행중 ({progress_count}/{_TUTORIAL_STEP_TOTAL}) — current_step={current_step}{skip_hint}. " f"{hint}"


@engramMCP.tool()
def engram_status() -> dict:
    """engram 백엔드 연결 상태를 반환합니다.
    STM 브로커(overlay.exe) 연결 여부, DB 경로, 기본 정체성 이름을 확인할 수 있습니다."""
    import os
    from pathlib import Path
    from core.config.runtime_config import get_db_root_dir
    from core.identity import get_identity

    current_url = _ensure_stm_url()
    stm_mode = "broker" if current_url else "direct_sqlite"
    broker_url = current_url

    # overlay 브로커 live 체크
    broker_alive = False
    if current_url:
        try:
            result = _stm_get("/health")
            broker_alive = result is not None and result.get("status") == "ok"
        except Exception:
            broker_alive = False

    identity = get_identity()

    return {
        "stm_mode": stm_mode,
        "broker_url": broker_url,
        "broker_alive": broker_alive,
        "db_path": str(Path(get_db_root_dir()) / "engram.db"),
        "identity_name": identity.get("name", "unknown"),
        "scope_key_env": os.environ.get("ENGRAM_SCOPE_KEY", "(none)"),
        "semantic": _semantic_health_snapshot(),
    }


# ── Context (단일 진입점) ─────────────────────────────────


@engramMCP.tool()
async def engram_get_context(
    user_query: str = "",
    caller: str = "all",
    scope_key: str = "",
    project_key: str = "",
    cwd: str = "",
    ctx: Context | None = None,
) -> str:
    """현재 정체성, 테마, 관련 기억을 하나의 컨텍스트 문자열로 반환합니다.
    세션 시작 시 1회 호출하여 Copilot의 자기 인식을 초기화하세요.
    user_query를 제공하면 관련 과거 기억도 포함됩니다.
    caller를 지정하면 해당 도구에 맞는 지침만 포함됩니다 ('copilot-cli', 'claude-code').
    cwd를 전달하면 현재 작업 디렉토리 기준으로 프로젝트 KG 상태가 자동 주입됩니다.
    scope_key가 비어 있으면 cwd에서 자동 파생한 스코프를 사용하고,
    project_key를 주면 해당 키로 프로젝트 스코프를 고정합니다."""
    # 블로킹 구간(git 서브프로세스, SQLite, 시맨틱 그래프 락)은 전부 워커 스레드에서 돈다.
    # 이벤트 루프가 막히면 /health 까지 멈춰 overlay 가 서버를 죽인다.
    timer = StepTimer()
    try:
        if _POLICY_ENSURED.get() != (cwd or ""):  # get_context_once 가 같은 cwd 로 이미 확인했으면 건너뛴다
            with timer.step("policy"):
                await run_helper("ctx_policy", _ensure_repo_policy_logged, cwd, lane="concurrent")
        with timer.step("session_key"):
            session_key = await run_helper("ctx_session_key", _resolved_context_session_key, ctx, lane="concurrent")
        with timer.step("compose"):
            prompt_ctx = await run_helper(
                "ctx_compose",
                _compose_prompt_context_blocking,
                user_query,
                lane="concurrent",
                caller=caller,
                scope_key=scope_key or None,
                project_key=project_key or None,
                cwd=cwd or None,
                session_key=session_key,
                is_session_init=True,
            )
        # get_context 호출 = 오케스트레이터 세션 확인 → sync gate 개방
        _sync_gate.set()
        with timer.step("notices"):
            # 튜토리얼 상태 저장은 core.tutorial 의 좁은 락이 직렬화한다 - serial 레인에서 기다릴 필요가 없다.
            notices = await run_helper(
                "ctx_notices", _context_notices_sync, ctx, user_query, scope_key, project_key, cwd, lane="concurrent",
            )
    finally:
        timer.emit(steps_logger, "get_context")
    if notices:
        prompt_ctx = "\n".join(notices) + "\n\n" + prompt_ctx
    return prompt_ctx


def _ensure_repo_policy_logged(cwd: str) -> None:
    """repo policy bootstrap (git 서브프로세스) — 워커 스레드용. 실패는 사유 코드만 남긴다(경로 제외)."""
    policy_result = ensure_repo_policy(cwd or os.getcwd())
    if policy_result.get("ok") is False:
        logging.getLogger(__name__).warning(
            "repo policy bootstrap 실패: reason=%s", str(policy_result.get("reason", ""))[:60]
        )


def _compose_prompt_context_blocking(*args, **kwargs) -> str:
    """compose_prompt_context(async)를 워커 스레드의 자체 루프에서 실행한다.

    내부의 SQLite 조회가 서버 루프를 막지 않는다. 시맨틱 부분은 워커 프로세스 호출이라
    (httpx.AsyncClient 는 호출마다 만든다) 어느 루프에서든 안전하다."""
    return asyncio.run(memory_bus.compose_prompt_context(*args, **kwargs))


def _context_notices_sync(ctx, user_query: str, scope_key: str, project_key: str, cwd: str) -> list[str]:
    """get_context 앞에 붙는 경고/튜토리얼 안내 목록 (SQLite/파일 접근 — 워커 스레드용)."""
    notices: list[str] = []

    # 원격 클라이언트가 자기 쪽 경로를 cwd 로 보내면 이 서버엔 그런 경로가 없어
    # 스코프가 조용히 global 로 폴백된다. 조용한 폴백을 시끄럽게 만든다.
    if not scope_key and not project_key and cwd_is_foreign(cwd):
        notices.append(
            f"[⚠️ SCOPE_FALLBACK] cwd={cwd!r} 가 engram 서버 파일시스템에 없습니다. "
            f"프로젝트를 판별하지 못해 전역 스코프({get_global_scope_key()})로 폴백했습니다. "
            "원격에서 접속 중이라면 scope_key 또는 project_key 를 명시적으로 전달하세요 "
            "— 그러지 않으면 모든 프로젝트의 기억이 한 스코프에 섞입니다."
        )

    identity = get_identity()
    identity_name = str(identity.get("name", "")).strip()
    if not identity_name or identity_name == "이름 없음":
        notices.append(
            "[⚠️ IDENTITY_NAME_UNSET] identity.name 값이 비어있습니다. "
            "첫 응답 전에 사용자에게 원하는 이름을 먼저 물어보세요. "
            "그 다음 engram_get_identity로 현재 narrative를 확인하고 "
            "engram_update_narrative(new_narrative=<현재 narrative>, new_name=<사용자 입력 이름>)로 저장하세요."
        )

    status = get_persona_status()
    if not status["initialized"]:
        user_yaml_label = "있음" if status["user_yaml_status"] == "loaded" else "없음"
        notices.append(
            f"[⚠️ PERSONA_UNINITIALIZED] persona DB가 비어있습니다. "
            f"persona.user.yaml={user_yaml_label}. "
            f"engram_seed_persona(source=...)를 호출해 초기화하세요."
        )

    tutorial_notice = _render_tutorial_notice(identity_name, ctx=ctx)
    if tutorial_notice:
        notices.append(tutorial_notice)

    if not str(user_query or "").strip():
        runtime = get_tutorial_runtime(identity_name=identity_name)
        mode = str(runtime.get("mode", "")).strip()
        current_step = str(runtime.get("current_step", "")).strip()
        prompt_to_user = str(runtime.get("prompt_to_user", "")).strip()
        choices = runtime.get("choices", [])

        if current_step and current_step != "completed":
            notices.append(
                "[📘 TUTORIAL_LOCK] 튜토리얼 진행 중입니다. "
                "첫 답변은 반드시 튜토리얼 안내/선택/입력 요청만 하세요. "
                "금지: 일반 인사 단독 응답, 선행 작업 자동 실행, 임의 도구 호출."
            )
            if prompt_to_user:
                notices.append(f"[📘 TUTORIAL_SCRIPT] {prompt_to_user}")
            if mode == "decision" and isinstance(choices, list):
                choice_labels = []
                for choice in choices:
                    if not isinstance(choice, dict):
                        continue
                    label = str(choice.get("label", "")).strip()
                    if label:
                        choice_labels.append(label)
                if choice_labels:
                    notices.append("[📘 TUTORIAL_CHOICES] " + " / ".join(choice_labels))
                choice_question = str(runtime.get("choice_question", "")).strip()
                if choice_question:
                    notices.append(f"[📘 TUTORIAL_ASK_EXACT] {choice_question}")
                first_input_example = str(runtime.get("first_input_example", "")).strip()
                first_input_question = str(runtime.get("first_input_question", "")).strip()
                if first_input_example:
                    notices.append(f"[📘 TUTORIAL_FIRST_INPUT] 진행 선택 후 첫 입력 예시: {first_input_example}")
                if first_input_question:
                    notices.append(f"[📘 TUTORIAL_ASK_EXACT] {first_input_question}")
                notices.append(
                    "[📘 TUTORIAL_DECISION_RULE] "
                    "진행=engram_proceed_tutorial_step(step=<current_step>), "
                    "보류=engram_skip_tutorial_step(step=<current_step>, reason='user_skip'). "
                    "선택 전 자동 실행은 금지합니다."
                )
                if first_input_example:
                    notices.append(
                        "[📘 TUTORIAL_ORDER_RULE] 진행 선택 후에는 다른 예시 질문으로 새지 말고, "
                        "first_input_example 문장을 먼저 입력하도록 안내하세요."
                    )
            elif mode == "input":
                input_example = str(runtime.get("input_example", "")).strip()
                if input_example:
                    notices.append(f"[📘 TUTORIAL_INPUT] 사용자 입력 예시: {input_example}")
                current_session_prompt = str(runtime.get("current_session_prompt", "")).strip()
                next_session_prompt = str(runtime.get("next_session_prompt", "")).strip()
                phase = str(runtime.get("phase", "")).strip()
                if current_session_prompt:
                    notices.append(f"[📘 TUTORIAL_CURRENT_SESSION_PROMPT] {current_session_prompt}")
                if next_session_prompt:
                    notices.append(f"[📘 TUTORIAL_NEXT_SESSION_PROMPT] {next_session_prompt}")
                wiki_docs_dir = str(runtime.get("wiki_docs_dir", "")).strip()
                if wiki_docs_dir:
                    notices.append(f"[📘 TUTORIAL_WIKI_DIR] 결과물 확인 위치: {wiki_docs_dir}")
                    notices.append(
                        "[📘 TUTORIAL_PATH_RULE] 안내 문구에서 docs/ 같은 상대경로 표현을 쓰지 말고, "
                        f"절대경로 {wiki_docs_dir}를 그대로 보여주세요."
                    )
                input_question = str(runtime.get("input_question", "")).strip()
                if input_question:
                    notices.append(f"[📘 TUTORIAL_ASK_EXACT] {input_question}")
                notices.append(
                    "[📘 TUTORIAL_INPUT_RULE] 사용자가 직접 입력하기 전에는 자동 실행/자동 조사/자동 보고서 생성을 하지 마세요. "
                    "특히 사용자가 요청하기 전 engram_close_session을 자동 호출하지 마세요."
                )
                if current_step == "session_continuity" and phase == "save_and_close":
                    notices.append(
                        "[📘 TUTORIAL_SESSION_STEP4_PHASE1] "
                        "4단계 1차입니다. 이 단계에서는 반드시 '세션 저장 후 세션 종료'까지만 안내하세요. "
                        "engram_verify_tutorial_session_continuity는 아직 호출하지 마세요."
                    )
                if current_step == "session_continuity" and phase == "next_session_recall":
                    notices.append(
                        "[📘 TUTORIAL_SESSION_STEP4_PHASE2] "
                        "4단계 2차입니다. 새 세션에서 회상 질문 입력을 먼저 안내한 뒤에만 "
                        "engram_verify_tutorial_session_continuity를 호출하세요."
                    )
                notices.append("[📘 TUTORIAL_AUDIENCE_RULE] 비개발자 기준으로 쉬운 표현을 사용하고, " "기술 용어/약어는 최소화하세요.")
            elif mode == "guide":
                current_session_prompt = str(runtime.get("current_session_prompt", "")).strip()
                next_session_prompt = str(runtime.get("next_session_prompt", "")).strip()
                if current_session_prompt:
                    notices.append(f"[📘 TUTORIAL_CURRENT_SESSION_PROMPT] {current_session_prompt}")
                if next_session_prompt:
                    notices.append(f"[📘 TUTORIAL_NEXT_SESSION_PROMPT] {next_session_prompt}")
                notices.append(
                    "[📘 TUTORIAL_GUIDE_RULE] 4단계(마지막)는 안내만 제공하세요. "
                    "'진행하시겠습니까?' 같은 확인 질문과 자동 도구 호출을 금지합니다."
                )

    return notices


def _context_once_keys(
    ctx, caller, scope_key, project_key, cwd, client_token, session_fingerprint, native_session_id,
) -> tuple[str, str, str]:
    """(cache_key, connection_key, explicit_native). 워커 스레드용."""
    cache_key = _build_context_once_key(
        caller,
        scope_key,
        project_key,
        cwd,
        session_fingerprint=session_fingerprint,
    )
    if client_token:
        # A launcher token identifies one concrete root CLI lifetime.  It must
        # not share the process-wide context-once cache entry with another
        # root CLI that happens to use the same caller/scope/cwd tuple.
        cache_key = f"{cache_key}|root:{client_token}"
    connection_key = _context_once_connection_key(ctx)
    if connection_key:
        cache_key = f"{cache_key}|{connection_key}"
    return cache_key, connection_key, _valid_explicit_native(native_session_id)


def _context_once_cache_sync(
    cache_key, connection_key, explicit_native, caller, scope_key, client_token, now,
) -> tuple[str, int | None, str, str, str]:
    """context-once 캐시 조회/갱신 (락 + SQLite, 워커 스레드용. 루프에서 _CONTEXT_ONCE_LOCK 을 잡지 않는다).

    반환: (즉시 응답 문자열 또는 "", 재사용할 session_id, cache_key, connection_key, explicit_native)"""
    # 같은 대화의 재호출임을 증명할 수 없으면 "already" 로 컨텍스트를 생략하지 않는다.
    # 컨텍스트는 대화마다 들어가야 하고, 중복 주입보다 누락이 훨씬 비싸다.
    same_conversation_proven = bool(client_token or connection_key)

    reused_session_id: int | None = None
    with _CONTEXT_ONCE_LOCK:
        cached = _CONTEXT_ONCE_KEYS.get(cache_key)
        if cached is not None:
            cached_sid, cached_ts = cached
            if now - cached_ts <= _CONTEXT_ONCE_TTL_SECONDS:
                if cached_sid is not None and _session_is_open(cached_sid):
                    if client_token and not _bind_root_client_token(cached_sid, client_token):
                        return "[engram] invalid root client token.", None, cache_key, connection_key, explicit_native
                    _mark_trusted_root_bootstrap(cached_sid, caller, client_token)
                    if same_conversation_proven:
                        sid_hint = f" session_id={cached_sid}."
                        return (f"[engram] context already initialized for this request session key.{sid_hint}",
                                None, cache_key, connection_key, explicit_native)
                    # 기록 행만 재사용하고 컨텍스트는 전부 돌려준다.
                    reused_session_id = cached_sid
                # Ended cached binding: never silently reuse it.  The new open
                # continuation preserves lineage across a client restart/close.
                elif cached_sid is not None:
                    _invalidate_session_bindings(cached_sid)
                    effective_scope = scope_key or os.environ.get("ENGRAM_SCOPE_KEY") or ""
                    # 프로세스 공용 fingerprint 로 이으면 마지막에 bootstrap 한 다른 대화의
                    # 열린 세션을 넘겨받는다. 연결 단위로 묶는다.
                    session_id = _rebind_continuation(connection_key, cached_sid, effective_scope, cache_key)
                    _attach_connection_native(connection_key, session_id, explicit_native)
                    if client_token and not _bind_root_client_token(session_id, client_token):
                        return "[engram] invalid root client token.", None, cache_key, connection_key, explicit_native
                    _mark_trusted_root_bootstrap(session_id, caller, client_token)
                    if same_conversation_proven:
                        return (f"[engram] context reinitialized after closed session. session_id={session_id}.",
                                None, cache_key, connection_key, explicit_native)
                    reused_session_id = session_id
            if reused_session_id is None:
                # TTL 만료: 새 세션으로 간주하고 아래에서 재초기화
                if cached_sid is not None:
                    clear_situational_humor_state(cached_sid)
                _CONTEXT_ONCE_KEYS.pop(cache_key, None)
        if reused_session_id is None:
            _CONTEXT_ONCE_KEYS[cache_key] = (None, now)  # placeholder: session_id로 곧 업데이트
            if len(_CONTEXT_ONCE_KEYS) > _CONTEXT_ONCE_MAX:
                _CONTEXT_ONCE_KEYS.popitem(last=False)
    return "", reused_session_id, cache_key, connection_key, explicit_native


def _context_once_create_session_sync(
    timer, caller, scope_key, project_key, client_token, cache_key, connection_key, explicit_native, now,
) -> tuple[int | None, str]:
    """STM 세션 생성 (브로커 HTTP 최대 70 s, 실패 시 direct SQLite. 워커 스레드용).

    반환: (session_id 또는 None, 즉시 응답 문자열 또는 "")"""
    session_id: int | None = None
    try:
        effective_scope = scope_key or os.environ.get("ENGRAM_SCOPE_KEY") or None
        # 이 연결이 이미 native id 를 보고했고 그 대화의 열린 세션이 있으면 새로 만들지 않는다.
        # hook 의 transcript 캡처가 같은 대화에 이미 세션을 만들어 둔 경우 둘로 갈라지는 걸 막는다.
        with timer.step("native_lookup"):
            with _CONTEXT_ONCE_LOCK:
                known_native = _CONN_TO_NATIVE.get(connection_key, "") if connection_key else ""
            known_native = known_native or explicit_native
            native_session = _open_session_for_native(known_native)
        if native_session:
            session_id = native_session
        else:
            with timer.step("stm_session_start"):
                try:
                    sess_result = _stm_post(
                        "/stm/session/start",
                        {"scope_key": effective_scope or "", "project_key": project_key or ""},
                    )
                except Exception:
                    timer.tag("stm_outcome", "error")
                    raise
                timer.tag("stm_outcome", "ok" if sess_result and "session_id" in sess_result else "none")
            if sess_result and "session_id" in sess_result:
                session_id = int(sess_result["session_id"])
            else:
                with timer.step("start_session"):
                    _parsed_keys = [project_key.strip()] if project_key.strip() else []
                    _sess = memory_bus.start_session(scope_key=effective_scope, project_keys=_parsed_keys or None)
                    session_id = _sess.session_id
            session_id = _claim_connection_native(connection_key, session_id, explicit_native)
        with _CONTEXT_ONCE_LOCK:
            _CONTEXT_ONCE_KEYS[cache_key] = (session_id, now)
        if session_id and client_token and not _bind_root_client_token(session_id, client_token):
            return session_id, "[engram] invalid root client token."
        if session_id:
            _mark_trusted_root_bootstrap(session_id, caller, client_token)
        # 연결 키 -> session_id 저장 (save_message 자동 resolve용). 프로세스 공용 키로는 묶지 않는다.
        if session_id is not None and connection_key:
            _bind_connection_session(connection_key, session_id)
    except Exception as _e:
        # 예외 메시지에는 경로/입력이 섞일 수 있어 클래스 이름만 남긴다.
        logging.getLogger(__name__).warning("get_context_once STM 세션 생성 실패: %s", type(_e).__name__)
    return session_id, ""


# 캐시 키별 in-flight 표식: 첫 호출이 세션을 만드는 동안(STM 브로커 POST 최대 70 s) 같은 키의 호출은
# 기다렸다가 그 결과를 재사용한다. 어떤 레인도 점유하지 않고, 세션이 둘 생기지 않는다.
_CONTEXT_ONCE_INFLIGHT: "dict[str, concurrent.futures.Future]" = {}
_CONTEXT_ONCE_WAIT_SECS = 75.0  # 브로커 POST timeout(70 s)보다 길게


def _context_once_bootstrap_sync(
    timer, ctx, caller, scope_key, project_key, cwd, client_token, session_fingerprint, native_session_id, now,
) -> tuple[str, int | None]:
    """캐시 조회와 세션 생성을 키 단위로 원자적으로 (CONCURRENT 레인, 워커 스레드 전용).

    반환: (즉시 응답 또는 "", session_id). 기다리다 시간이 지나면 세션 없이 ("", None) - 둘째 세션은 만들지 않는다."""
    cache_key, connection_key, explicit_native = _context_once_keys(
        ctx, caller, scope_key, project_key, cwd, client_token, session_fingerprint, native_session_id,
    )
    deadline = time.monotonic() + _CONTEXT_ONCE_WAIT_SECS
    while True:
        with _CONTEXT_ONCE_LOCK:
            inflight = _CONTEXT_ONCE_INFLIGHT.get(cache_key)
            if inflight is None:
                marker = concurrent.futures.Future()
                _CONTEXT_ONCE_INFLIGHT[cache_key] = marker
                break
        try:
            inflight.result(timeout=max(0.0, deadline - time.monotonic()))
        except concurrent.futures.TimeoutError:
            return "", None
        except Exception:
            pass  # 첫 호출이 실패했다 - 표식이 지워졌으니 다시 시도한다
    try:
        with timer.step("cache_lookup"):
            early, reused, _k, _c, _e = _context_once_cache_sync(
                cache_key, connection_key, explicit_native, caller, scope_key, client_token, now,
            )
        if early:
            return early, None
        if reused is not None:
            return "", reused
        session_id, early = _context_once_create_session_sync(
            timer, caller, scope_key, project_key, client_token, cache_key, connection_key, explicit_native, now,
        )
        return (early, None) if early else ("", session_id)
    finally:
        with _CONTEXT_ONCE_LOCK:
            _CONTEXT_ONCE_INFLIGHT.pop(cache_key, None)
        marker.set_result(None)


@engramMCP.tool()
async def engram_get_context_once(
    user_query: str = "",
    caller: str = "all",
    scope_key: str = "",
    project_key: str = "",
    cwd: str = "",
    ctx: Context | None = None,
    client_token: str = "",
    project_name: str | None = None,
    native_session_id: str = "",
) -> str:
    """세션 단위 컨텍스트 초기화를 1회만 수행합니다.

    native_session_id 는 호스트 CLI 의 대화 id(예: SessionStart hook 의 session_id)다. 주면
    그 대화의 열린 세션을 재사용하고, 없으면 새 세션에 그 id 를 기록해 나중에 같은 대화의
    MCP 연결이 같은 STM 세션으로 합류하게 한다. 이미 다른 id 가 있으면 덮어쓰지 않는다.

    같은 caller/scope/project/cwd 조합에서 재호출되면 짧은 상태 문자열만 반환하여
    반복 토큰 소모를 줄입니다. 강제 새로고침이 필요하면 engram_get_context를 직접 호출하세요.
    """
    timer = StepTimer()
    policy_token = None
    session_id: int | None = None
    try:
        with timer.step("policy"):
            await run_helper("ctx_policy", _ensure_repo_policy_logged, cwd, lane="concurrent")
        # 뒤이은 engram_get_context 가 같은 cwd 로 policy 를 또 돌리지 않게 표시한다.
        policy_token = _POLICY_ENSURED.set(cwd or "")
        session_fingerprint = _context_session_fingerprint(ctx)
        with timer.step("token_check"):
            token_active = (
                await run_helper("ctx_token_check", _root_client_token_active, client_token, lane="concurrent")
                if client_token else True
            )
        if not token_active:
            return "[engram] invalid root client token."
        # Caller-owned display metadata must refresh even on a context-cache hit.
        # Do not use effective/server cwd or STM fingerprints for overlay identity.
        # A caller project key may be a machine identifier rather than display text.
        # Only a safe key precedes cwd; an explicit invalid project_name is rejected.
        with timer.step("bootstrap_project"):
            try:
                await _report_bootstrap_project(ctx or engramMCP.get_context(), project_name, project_key, cwd)
            except Exception:
                pass  # Overlay metadata cannot block ordinary context bootstrap.

        # 캐시 조회 + 세션 생성은 키 단위 in-flight 표식으로 원자적이다 - 같은 키의 동시 호출이 둘 다
        # placeholder 를 통과해 세션을 두 개 만드는 일을 막는다. 긴 브로커 POST 가 도는 동안
        # serial 레인(상태 변경 도구)은 비어 있다.
        early, session_id = await run_helper(
            "ctx_once_bootstrap", _context_once_bootstrap_sync,
            timer, ctx, caller, scope_key, project_key, cwd, client_token, session_fingerprint,
            native_session_id, time.time(), lane="io",
        )
        if early:
            return early

        with timer.step("get_context"):
            ctx_text = await engram_get_context(
                user_query=user_query,
                caller=caller,
                scope_key=scope_key,
                project_key=project_key,
                cwd=cwd,
                ctx=ctx,
            )
    finally:
        if policy_token is not None:
            _POLICY_ENSURED.reset(policy_token)
        timer.emit(steps_logger, "get_context_once")

    if session_id is not None:
        stm_notice = (
            f"[STM] session_id={session_id}. "
            "매 응답 후 engram_save_message를 호출하세요: "
            "role='user'(사용자 입력 원문), role='assistant'(응답 요약 500자 이내)."
        )
        return stm_notice + "\n\n" + ctx_text
    return ctx_text


# ── Identity ──────────────────────────────────────────────


@engramMCP.tool()
def engram_get_identity() -> dict:
    """현재 정체성(이름, 자기 서술, 최종 업데이트 시각)을 조회합니다.
    대화 시작 시 반드시 호출하여 자기 인식을 로드하세요."""
    identity = get_identity()
    return {
        "name": identity.get("name", "연속체"),
        "narrative": identity.get("narrative", ""),
        "updated_at": identity.get("updated_at", ""),
    }


@engramMCP.tool()
def engram_update_narrative(new_narrative: str, new_name: str = "") -> dict:
    """자기 서술(self-narrative)을 업데이트합니다.
    반성(reflection) 후 진화된 정체성을 저장할 때 사용합니다.
    new_name이 비어있으면 이름은 변경하지 않습니다."""
    update_narrative(new_narrative, new_name if new_name else None)
    return {"status": "updated", "narrative": new_narrative}


# ── Persona ───────────────────────────────────────────────


@engramMCP.tool()
def engram_get_persona() -> dict:
    """현재 페르소나(말투, 성격, 차원값)를 조회합니다."""
    return get_persona()


@engramMCP.tool()
def engram_get_persona_status() -> dict:
    """persona 초기화 상태 및 user.yaml 상태를 구조화된 형태로 반환합니다.
    initialized: DB persona가 초기화되어 있는지 여부
    user_yaml_status: 'missing' | 'invalid' | 'loaded'
    세션 시작 시 초기화 여부를 명시적으로 확인할 때 사용하세요."""
    return get_persona_status()


@engramMCP.tool()
def engram_seed_persona(source: str = "project_yaml") -> dict:
    """최초 실행 시 persona DB를 초기화합니다.
    source: 'user_yaml' | 'project_yaml' | 'default'
    - 'user_yaml': ~/.engram/persona.user.yaml 값을 DB에 씀 (누락 필드는 config/persona.yaml로 채움)
    - 'project_yaml': config/persona.yaml 값을 DB에 씀
    - 'default': DEFAULT_PERSONA 값을 DB에 씀
    이미 초기화된 경우 status='already_initialized' 반환."""
    status = get_persona_status()
    if status["initialized"]:
        return {"status": "already_initialized", "persona": get_persona()}
    result = seed_persona(source)
    return {"status": "seeded", "source": source, "persona": result}


@engramMCP.tool()
def engram_update_persona(observations: str) -> dict:
    """대화에서 관찰된 성격/말투 변화를 페르소나에 점진적으로 반영합니다.
    observations는 JSON 문자열로, 아래 키를 선택적으로 포함:
      voice(str), traits(list), quirks(list), values(list),
      warmth(0~1), formality(0~1), humor(0~1), directness(0~1)
    숫자는 EMA 블렌딩(α=0.3), 리스트는 앞에 추가+중복제거."""
    import json as _json

    try:
        obs = _json.loads(observations)
    except (_json.JSONDecodeError, TypeError):
        return {"status": "error", "message": "observations must be valid JSON string"}
    merged = update_persona(obs)
    return {"status": "persona_updated", "persona": merged}


# ── Persona examples ───────────────────────────────────────


@engramMCP.tool()
def engram_add_persona_example(
    prompt_text: str,
    response_text: str,
    prompt_kind: str = "user",
    tag: str = "",
    source_turn_id: int = 0,
) -> dict:
    """말투 예시 한 쌍을 페르소나에 저장합니다. 사용자가 승인한 것만 부르세요.

    페르소나의 voice·traits 는 개성을 *서술*할 뿐이라 어느 모델에게 줘도 같은
    결과가 납니다. 실제로 오간 대화 몇 쌍이 그 자리를 대신합니다.

    EMA 나 반성으로 자동 갱신되지 않습니다 — 이 호출과 삭제만이 예시를 바꿉니다.

    tag 는 상황 라벨입니다(진단·반박·농담·거절 등). 렌더는 태그를 고르게 섞으므로,
    특히 거절·반박처럼 마찰이 드러나는 태그를 남겨 두면 개성이 선명해집니다.
    prompt_kind 는 자극의 종류입니다 — 내 발화가 늘 사용자 질문에 대한 답인 것은
    아닙니다. 코드를 읽고 나온 발견이나 자기 정정은 앞에 사용자 턴이 없고, 그
    자리를 가짜 사용자 발화로 채우면 "사용자는 이런 말을 한다"를 가르치게 됩니다.
      user      : 사용자 입력 → 응답
      situation : 상황 서술  → 발화 (도구 결과·자기 출력이 자극이었을 때)
      source    : 자료·근거  → 발화 (코드·수치가 자극이었을 때)

    source_turn_id 는 원문 turn id 이며 0 이면 기록하지 않습니다."""
    saved = add_example(
        prompt_text=prompt_text,
        response_text=response_text,
        prompt_kind=prompt_kind,
        tag=tag,
        source_turn_id=source_turn_id or None,
    )
    return {"status": "saved", "example": saved}


@engramMCP.tool()
def engram_mine_persona_examples(query: str = "", limit: int = 10) -> dict:
    """과거 원문에서 예시 후보를 찾습니다. **아무것도 저장하지 않습니다.**

    돌려주는 것은 assistant 발화뿐입니다. 아카이브에는 동시에 진행된 대화를
    가르는 키가 없어서(session_id 는 93.7%가 비어 있고 남은 값도 대화를 구분하지
    못함) 질문-답변 쌍을 복원하면 서로 다른 대화를 붙이게 됩니다.

    따라서 각 후보의 prompt_text 는 비어 있고 needs_prompt_text 가 True 입니다.
    채울 것은 가짜 사용자 발화가 아니라 그때의 상황이며(prompt_kind='situation'),
    자극이 코드나 수치였다면 'source' 입니다. 채운 뒤 engram_add_persona_example 로 저장합니다.
    앞뒤 맥락이 필요하면 source_turn_id 로 engram_read_transcript 를 부르세요.

    query 는 3자 이상을 권장합니다(trigram 인덱스). 공백은 AND 로 갈립니다."""
    found = mine_candidates(query=query, limit=min(max(int(limit), 1), 50))
    return {"status": "ok", "count": len(found), "candidates": found}


@engramMCP.tool()
def engram_list_persona_examples(
    include_retired: bool = False,
    tag: str = "",
    origin: str = "",
    retire_id: int = 0,
    restore_id: int = 0,
    delete_id: int = 0,
) -> dict:
    """저장된 말투 예시를 보고, 빼고, 되살리고, 지웁니다.

    retire 는 렌더에서만 빼고 행은 남깁니다(왜 뺐는지 되짚을 수 있게).
    delete 는 영구 삭제이므로 사용자가 명시적으로 요청했을 때만 부르세요.

    origin='auto' 로 좁히면 반성이 스스로 쌓은 것만 봅니다 — 무엇이 누적되고
    있는지 사람이 확인하는 창입니다. capacity 는 태그별 남은 자리입니다."""
    acted = {}
    if retire_id:
        acted["retired"] = retire_example(retire_id)
    if restore_id:
        acted["restored"] = restore_example(restore_id)
    if delete_id:
        acted["deleted"] = delete_example(delete_id)
    rows = list_examples(include_retired=include_retired, tag=tag, origin=origin)
    return {"status": "ok", "acted": acted, "count": len(rows),
            "capacity": tag_capacity(), "examples": rows}



# ── Tutorial ───────────────────────────────────────────────


@engramMCP.tool()
def engram_get_tutorial_status() -> dict:
    """튜토리얼 상태를 반환합니다.
    현재 단계와 runtime 가이드를 함께 반환합니다."""
    identity = get_identity()
    identity_name = str(identity.get("name", "")).strip()
    tutorial = get_tutorial_status(identity_name=identity_name)
    runtime = build_tutorial_runtime_payload(tutorial)
    state = tutorial.get("state", {}) if isinstance(tutorial, dict) else {}
    return {
        "tutorial": tutorial,
        "runtime": runtime,
        "current_step": state.get("current_step", ""),
        "status": state.get("status", "pending"),
    }


@engramMCP.tool()
def engram_complete_tutorial_step(step: str, source: str = "manual") -> dict:
    """튜토리얼 단계를 완료 처리합니다.
    step: persona_setup | wiki_basic | wiki_advanced | session_continuity"""
    try:
        tutorial = complete_tutorial_step(step, source=source)
    except ValueError as e:
        return {"status": "error", "message": str(e)}
    state = tutorial.get("state", {}) if isinstance(tutorial, dict) else {}
    return {
        "status": "ok",
        "current_step": state.get("current_step", ""),
        "completed_steps": state.get("completed_steps", []),
        "tutorial": tutorial,
    }


@engramMCP.tool()
def engram_proceed_tutorial_step(step: str, source: str = "manual_proceed") -> dict:
    """튜토리얼 단계를 '진행'으로 전환합니다. (완료 처리 아님)
    step: wiki_basic | wiki_advanced | session_continuity"""
    try:
        tutorial = proceed_tutorial_step(step, source=source)
    except ValueError as e:
        return {"status": "error", "message": str(e)}
    state = tutorial.get("state", {}) if isinstance(tutorial, dict) else {}
    return {
        "status": "ok",
        "current_step": state.get("current_step", ""),
        "step_proceeded": state.get("step_proceeded", {}),
        "tutorial": tutorial,
    }


@engramMCP.tool()
def engram_skip_tutorial_step(step: str, reason: str = "", source: str = "manual_skip") -> dict:
    """현재 튜토리얼 단계를 건너뜁니다.
    step: persona_setup | wiki_basic | wiki_advanced | session_continuity"""
    try:
        tutorial = skip_tutorial_step(step, reason=reason, source=source)
    except ValueError as e:
        return {"status": "error", "message": str(e)}
    state = tutorial.get("state", {}) if isinstance(tutorial, dict) else {}
    return {
        "status": "ok",
        "current_step": state.get("current_step", ""),
        "completed_steps": state.get("completed_steps", []),
        "skipped_steps": state.get("skipped_steps", []),
        "tutorial": tutorial,
    }


@engramMCP.tool()
def engram_resume_tutorial_step(step: str = "", source: str = "manual_resume") -> dict:
    """건너뛴 튜토리얼 단계를 재개합니다.
    step이 비어있으면 가장 앞의 skipped step을 재개합니다."""
    try:
        tutorial = resume_tutorial_step(step, source=source)
    except ValueError as e:
        return {"status": "error", "message": str(e)}
    state = tutorial.get("state", {}) if isinstance(tutorial, dict) else {}
    return {
        "status": "ok",
        "current_step": state.get("current_step", ""),
        "completed_steps": state.get("completed_steps", []),
        "skipped_steps": state.get("skipped_steps", []),
        "tutorial": tutorial,
    }


@engramMCP.tool()
def engram_verify_tutorial_wiki_basic(
    report_identifier: str,
    user_confirmed: bool,
    understanding_summary: str,
) -> dict:
    """2단계(wiki_basic) 완료 조건을 검증합니다.

    완료 조건(3중 체크):
    1) 보고서 문서가 실제로 존재할 것 (report_identifier로 KG 노드 확인)
    2) 사용자가 문서 확인을 명시적으로 체크할 것 (user_confirmed=True)
    3) 이해 요약이 충분히 작성될 것 (understanding_summary 최소 길이)
    """
    from core.graph.knowledge import get_kg as _get_kg

    identity = get_identity()
    identity_name = str(identity.get("name", "")).strip()
    tutorial_snapshot = get_tutorial_status(identity_name=identity_name)
    state_snapshot = tutorial_snapshot.get("state", {}) if isinstance(tutorial_snapshot, dict) else {}
    if str(state_snapshot.get("current_step", "")).strip() != "wiki_basic":
        return _tutorial_step_mismatch_response("wiki_basic", tutorial_snapshot)

    identifier = str(report_identifier or "").strip()
    debug_bypass = contains_tutorial_debug_keyword(understanding_summary)
    if not identifier and not debug_bypass:
        return {
            "status": "error",
            "message": "report_identifier is required",
        }

    node = _get_kg().get_node(identifier) if identifier else None
    artifact_ok = bool(node)
    summary_text = str(understanding_summary or "")
    user_checked = bool(user_confirmed)
    if debug_bypass:
        artifact_ok = True
        user_checked = True
        summary_text = _ensure_tutorial_summary(
            summary_text,
            "위키 자동 보고서 생성과 확인 절차를 이해했고, 다음 단계로 진행할 준비가 되었습니다.",
        )

    result = verify_wiki_basic_step(
        report_identifier=identifier,
        report_node_id=str((node or {}).get("id", "")),
        report_title=str((node or {}).get("title", "")),
        artifact_ok=artifact_ok,
        user_confirmed=user_checked,
        understanding_summary=summary_text,
        source="wiki_basic_check",
    )
    checks = result.get("checks", {})
    missing = []
    if not checks.get("artifact_ok", False):
        missing.append("보고서 노드 미존재")
    if not checks.get("user_confirmed", False):
        missing.append("사용자 확인 체크 미완료")
    if not checks.get("summary_ok", False):
        missing.append("이해 요약 길이 부족")

    tutorial = result.get("tutorial", {})
    state = tutorial.get("state", {}) if isinstance(tutorial, dict) else {}
    next_runtime = build_tutorial_runtime_payload(tutorial if isinstance(tutorial, dict) else {})
    next_step_decision = {}
    if bool(result.get("verified")) and str(next_runtime.get("mode", "")).strip() == "decision":
        next_step_decision = {
            "required": True,
            "current_step": str(next_runtime.get("current_step", "")).strip(),
            "title": str(next_runtime.get("title", "")).strip(),
            "prompt_to_user": str(next_runtime.get("prompt_to_user", "")).strip(),
            "choices": next_runtime.get("choices", []),
            "choice_question": str(next_runtime.get("choice_question", "")).strip(),
            "rule": ("다음 단계로 자동 진행하지 말고, 위 choice_question 그대로 질문해 " "진행/보류 중 하나를 먼저 선택받으세요."),
        }
    return {
        "status": "ok" if result.get("verified") else "needs_more",
        "verified": bool(result.get("verified")),
        "checks": checks,
        "missing_requirements": missing,
        "current_step": state.get("current_step", ""),
        "completed_steps": state.get("completed_steps", []),
        "next_runtime": next_runtime,
        "next_step_decision": next_step_decision,
        "tutorial": tutorial,
    }


@engramMCP.tool()
def engram_verify_tutorial_wiki_advanced(
    project_identifier: str,
    user_confirmed: bool,
    instruction_summary: str,
) -> dict:
    """3단계(wiki_advanced) 완료 조건을 검증합니다.

    완료 조건(3중 체크):
    1) 프로젝트 위키 노드가 존재하고 링크가 1개 이상일 것
    2) 사용자가 문서 확인을 명시적으로 체크할 것 (user_confirmed=True)
    3) 위키 작업 지시 요약이 충분히 작성될 것 (instruction_summary 최소 길이)
    """
    from core.graph.knowledge import get_kg as _get_kg

    identity = get_identity()
    identity_name = str(identity.get("name", "")).strip()
    tutorial_snapshot = get_tutorial_status(identity_name=identity_name)
    state_snapshot = tutorial_snapshot.get("state", {}) if isinstance(tutorial_snapshot, dict) else {}
    if str(state_snapshot.get("current_step", "")).strip() != "wiki_advanced":
        return _tutorial_step_mismatch_response("wiki_advanced", tutorial_snapshot)

    identifier = str(project_identifier or "").strip()
    debug_bypass = contains_tutorial_debug_keyword(instruction_summary)
    if not identifier and not debug_bypass:
        return {
            "status": "error",
            "message": "project_identifier is required",
        }

    kg = _get_kg()
    node = kg.get_node(identifier) if identifier else None
    edges = kg.get_edges(node["id"]) if node else []
    artifact_ok = bool(node) and len(edges) > 0
    summary_text = str(instruction_summary or "")
    user_checked = bool(user_confirmed)
    if debug_bypass:
        artifact_ok = True
        user_checked = True
        summary_text = _ensure_tutorial_summary(
            summary_text,
            "프로젝트 위키를 구조화하고 링크를 관리하는 방식까지 이해했으며, 다음 단계로 진행 가능합니다.",
        )

    result = verify_wiki_advanced_step(
        project_identifier=identifier,
        project_node_id=str((node or {}).get("id", "")),
        project_title=str((node or {}).get("title", "")),
        artifact_ok=artifact_ok,
        user_confirmed=user_checked,
        instruction_summary=summary_text,
        source="wiki_advanced_check",
    )
    checks = result.get("checks", {})
    missing = []
    if not checks.get("artifact_ok", False):
        missing.append("프로젝트 위키 노드/링크 조건 미충족")
    if not checks.get("user_confirmed", False):
        missing.append("사용자 확인 체크 미완료")
    if not checks.get("summary_ok", False):
        missing.append("지시 요약 길이 부족")

    tutorial = result.get("tutorial", {})
    state = tutorial.get("state", {}) if isinstance(tutorial, dict) else {}
    next_runtime = build_tutorial_runtime_payload(tutorial if isinstance(tutorial, dict) else {})
    next_step_decision = {}
    if bool(result.get("verified")) and str(next_runtime.get("mode", "")).strip() == "decision":
        next_step_decision = {
            "required": True,
            "current_step": str(next_runtime.get("current_step", "")).strip(),
            "title": str(next_runtime.get("title", "")).strip(),
            "prompt_to_user": str(next_runtime.get("prompt_to_user", "")).strip(),
            "choices": next_runtime.get("choices", []),
            "choice_question": str(next_runtime.get("choice_question", "")).strip(),
            "rule": ("다음 단계로 자동 진행하지 말고, 위 choice_question 그대로 질문해 " "진행/보류 중 하나를 먼저 선택받으세요."),
        }
    return {
        "status": "ok" if result.get("verified") else "needs_more",
        "verified": bool(result.get("verified")),
        "checks": checks,
        "missing_requirements": missing,
        "current_step": state.get("current_step", ""),
        "completed_steps": state.get("completed_steps", []),
        "next_runtime": next_runtime,
        "next_step_decision": next_step_decision,
        "tutorial": tutorial,
    }


@engramMCP.tool()
async def engram_verify_tutorial_session_continuity(
    memory_query: str,
    user_confirmed: bool,
    continuity_summary: str,
) -> dict:
    """4단계(session_continuity) 완료 조건을 검증합니다.

    완료 조건(3중 체크):
    1) 튜토리얼 세션 요약이 memory에서 검색될 것 (memory_query 기반)
    2) 사용자가 연속성 확인을 명시적으로 체크할 것 (user_confirmed=True)
    3) 연속성 체감 요약이 충분히 작성될 것 (continuity_summary 최소 길이)
    """
    identity = get_identity()
    identity_name = str(identity.get("name", "")).strip()
    tutorial_snapshot = get_tutorial_status(identity_name=identity_name)
    state_snapshot = tutorial_snapshot.get("state", {}) if isinstance(tutorial_snapshot, dict) else {}
    if str(state_snapshot.get("status", "")).strip() == "completed":
        return {
            "status": "completed",
            "verified": True,
            "checks": {
                "phase_ready": True,
                "memory_hit": True,
                "user_confirmed": True,
                "summary_ok": True,
            },
            "missing_requirements": [],
            "current_step": state_snapshot.get("current_step", ""),
            "completed_steps": state_snapshot.get("completed_steps", []),
            "tutorial_completed": True,
            "assistant_close_message": ("좋아요, 4단계까지 완료되어 튜토리얼이 마무리됐어요. " "이제 평소 작업 흐름으로 이어가면 됩니다."),
            "follow_up_question_required": False,
            "next_runtime": build_tutorial_runtime_payload(tutorial_snapshot),
            "tutorial": tutorial_snapshot,
        }
    review_snapshot = (
        state_snapshot.get("session_continuity_review", {}) if isinstance(state_snapshot.get("session_continuity_review", {}), dict) else {}
    )
    if str(state_snapshot.get("current_step", "")).strip() != "session_continuity":
        return _tutorial_step_mismatch_response("session_continuity", tutorial_snapshot)
    phase_ready = bool(review_snapshot.get("awaiting_next_session_check", False))
    saved_session_id = str(review_snapshot.get("saved_session_id", "") or "").strip()
    saved_scope_key = str(review_snapshot.get("saved_scope_key", "") or "").strip()
    debug_bypass = contains_tutorial_debug_keyword(continuity_summary)
    if debug_bypass and not phase_ready:
        try:
            proceed_tutorial_step("session_continuity", source="session_continuity_debug")
        except ValueError:
            pass
        mark_session_continuity_saved(source="session_continuity_debug")
        tutorial_snapshot = get_tutorial_status(identity_name=identity_name)
        state_snapshot = tutorial_snapshot.get("state", {}) if isinstance(tutorial_snapshot, dict) else {}
        review_snapshot = (
            state_snapshot.get("session_continuity_review", {}) if isinstance(state_snapshot.get("session_continuity_review", {}), dict) else {}
        )
        phase_ready = bool(review_snapshot.get("awaiting_next_session_check", False))
    next_runtime_before_verify = build_tutorial_runtime_payload(tutorial_snapshot if isinstance(tutorial_snapshot, dict) else {})

    if not phase_ready and not debug_bypass:
        return {
            "status": "awaiting_phase1",
            "verified": False,
            "checks": {
                "phase_ready": False,
                "memory_hit": False,
                "user_confirmed": bool(user_confirmed),
                "summary_ok": False,
            },
            "missing_requirements": [
                "먼저 현재 세션에서 '세션 내용 정리해서 메모리에 저장해줘'를 실행해야 함",
                "세션 저장 후 현재 세션을 닫고 새 세션에서 회상 확인을 시작해야 함",
            ],
            "current_step": state_snapshot.get("current_step", ""),
            "completed_steps": state_snapshot.get("completed_steps", []),
            "tutorial_completed": False,
            "assistant_close_message": "",
            "follow_up_question_required": True,
            "next_runtime": next_runtime_before_verify,
            "tutorial": tutorial_snapshot,
        }

    query = str(memory_query or "").strip()
    if not query and not debug_bypass:
        return {
            "status": "error",
            "message": "memory_query is required",
            "next_runtime": next_runtime_before_verify,
            "tutorial": tutorial_snapshot,
        }

    active_session = True
    active_session_id = ""
    if not debug_bypass:
        active_session_id = _find_latest_open_session_id(saved_scope_key)
        active_session = bool(active_session_id)
    if not active_session and not debug_bypass:
        return {
            "status": "awaiting_new_session",
            "verified": False,
            "checks": {
                "phase_ready": True,
                "memory_hit": False,
                "user_confirmed": bool(user_confirmed),
                "summary_ok": False,
            },
            "missing_requirements": [
                "현재 열린 세션이 없습니다. 새 세션을 시작한 뒤 회상 질문을 진행해 주세요.",
            ],
            "current_step": state_snapshot.get("current_step", ""),
            "completed_steps": state_snapshot.get("completed_steps", []),
            "tutorial_completed": False,
            "assistant_close_message": "",
            "follow_up_question_required": True,
            "next_runtime": next_runtime_before_verify,
            "tutorial": tutorial_snapshot,
        }
    if not debug_bypass and saved_session_id and active_session_id == saved_session_id:
        return {
            "status": "awaiting_new_session",
            "verified": False,
            "checks": {
                "phase_ready": True,
                "memory_hit": False,
                "user_confirmed": bool(user_confirmed),
                "summary_ok": False,
            },
            "missing_requirements": [
                "아직 1차 저장을 실행한 같은 세션입니다. 채팅을 닫고 새 세션을 연 뒤 회상 질문을 진행해 주세요.",
            ],
            "current_step": state_snapshot.get("current_step", ""),
            "completed_steps": state_snapshot.get("completed_steps", []),
            "tutorial_completed": False,
            "assistant_close_message": "",
            "follow_up_question_required": True,
            "next_runtime": next_runtime_before_verify,
            "tutorial": tutorial_snapshot,
        }

    summary_text = str(continuity_summary or "")
    user_checked = bool(user_confirmed)
    if debug_bypass:
        memory_hit = True
        user_checked = True
        summary_text = _ensure_tutorial_summary(
            summary_text,
            "세션 종료 후 새 세션에서 회상되는 흐름을 이해했고, 실제 작업에서도 이 방식으로 이어가겠습니다.",
        )
        query = query or "tutorial-session-continuity"
    else:
        hits = await search_memories(query, limit=1)
        memory_hit = bool(hits)

    result = verify_session_continuity_step(
        memory_query=query,
        memory_hit=memory_hit,
        user_confirmed=user_checked,
        continuity_summary=summary_text,
        checked_session_id=active_session_id if not debug_bypass else "debug",
        source="session_continuity_check",
    )
    checks = result.get("checks", {})
    missing = []
    if not checks.get("phase_ready", False):
        missing.append("1차 저장 단계 미완료")
    if not checks.get("memory_hit", False):
        missing.append("메모리 검색 히트 없음")
    if not checks.get("user_confirmed", False):
        missing.append("사용자 확인 체크 미완료")
    if not checks.get("summary_ok", False):
        missing.append("연속성 요약 길이 부족")

    tutorial = result.get("tutorial", {})
    state = tutorial.get("state", {}) if isinstance(tutorial, dict) else {}
    next_runtime = build_tutorial_runtime_payload(tutorial if isinstance(tutorial, dict) else {})
    verified = bool(result.get("verified"))
    tutorial_completed = str(state.get("status", "")).strip() == "completed"
    status_value = "completed" if (verified and tutorial_completed) else ("ok" if verified else "needs_more")
    close_message = ""
    if status_value == "completed":
        close_message = "좋아요, 4단계까지 완료되어 튜토리얼이 마무리됐어요. " "이제 평소 작업 흐름으로 이어가면 됩니다."
    return {
        "status": status_value,
        "verified": verified,
        "checks": checks,
        "missing_requirements": missing,
        "current_step": state.get("current_step", ""),
        "completed_steps": state.get("completed_steps", []),
        "tutorial_completed": tutorial_completed,
        "assistant_close_message": close_message,
        "follow_up_question_required": False if status_value == "completed" else True,
        "next_runtime": next_runtime,
        "tutorial": tutorial,
    }


# ── Themes ────────────────────────────────────────────────


@engramMCP.tool()
def engram_get_themes(top_n: int = 10) -> list:
    """현재 테마 가중치 목록을 조회합니다.
    대화 시작 시 호출하여 관심사/가치관을 인식하세요."""
    themes = get_themes(top_n)
    return [{"name": name, "weight": round(weight, 2)} for name, weight in themes]


@engramMCP.tool()
def engram_update_themes(themes: list[str]) -> dict:
    """관심사 테마의 가중치를 누적합니다.

    themes에는 원문 텍스트가 아니라 **의미 단위 관심사 라벨**을 넣으세요.
    좋은 예: ["기억 연속성", "말풍선 능동성"]
    나쁜 예: ["완료", "추가", "바탕으로"] — 작업 상태어·조사 붙은 어절은 관심사가 아닙니다.
    한 번에 최대 5개까지 반영되며, 각 라벨은 20자 내외로 짧게 쓰세요."""
    applied = update_themes(themes)
    return {"status": "themes_updated", "applied": applied}


# ── Memory ────────────────────────────────────────────────


@engramMCP.tool()
async def engram_search_memories(query: str, limit: int = 5) -> list:
    """승격된 장기 기억·세션 요약을 키워드로 검색합니다.
    engram_save_memory 로 다른 클라이언트에서 저장한 기억도 포함됩니다.

    "이전 세션에 뭐 했어", "지난번 작업", "what did we do last time" 같은
    요약 수준의 과거 회상은 이 도구를 **먼저** 호출하세요(get_context 의
    working memory 도 함께 확인). 발화의 정확한 원문이 필요할 때만
    engram_search_transcript 를 쓰세요.

    query 는 "이전 세션" 같은 일반어 대신 구체적인 주제 키워드로 쓰세요."""
    results = await search_memories(query, limit)
    return results


@engramMCP.tool()
def engram_save_memory(content: str, session_id: int = 0, provider: str = "", model: str = "", project: str = "") -> dict:
    """에피소드 기억을 저장합니다.
    핵심 인사이트나 중요한 교환을 요약하여 저장하세요.
    session_id가 0이면 세션 없이 저장됩니다.
    provider: 사용된 CLI 공급자 (예: 'claude-code', 'copilot', 'antigravity')
    model: 사용된 모델명 (예: 'claude-sonnet-4.6')
    project: 관련 프로젝트명 (선택)"""
    save_memory(session_id if session_id > 0 else None, content, provider=provider, model=model, source="save", project=project)
    return {"status": "memory_saved"}


@engramMCP.tool()
def engram_list_memories(limit: int = 15) -> list:
    """최근 기억 목록을 조회합니다."""
    return list_memories(limit)


# ── Curiosity ─────────────────────────────────────────────


@engramMCP.tool()
def engram_add_curiosity(topic: str, reason: str = "") -> dict:
    """궁금증/탐구 주제를 큐에 추가합니다.
    반성 중이나 대화 중 흥미로운 주제를 발견했을 때 저장하세요.
    다음 세션 시작 시 자동으로 context에 주입됩니다."""
    cid = add_curiosity(topic, reason)
    return {"status": "curiosity_added", "id": cid, "topic": topic}


@engramMCP.tool()
def engram_list_curiosities(limit: int = 5) -> list:
    """아직 해소되지 않은 궁금증 목록을 조회합니다."""
    return get_pending_curiosities(limit)


@engramMCP.tool()
def engram_address_curiosity(curiosity_id: int) -> dict:
    """궁금증이 대화를 통해 해소되었음을 표시합니다.

    주의: 이 도구를 단독으로 호출하지 말 것. curiosity를 다루는 건 반성(reflection)
    절차의 일부다 — 먼저 engram_prepare_reflection으로 맥락을 모으고 1인칭으로
    판단한 뒤, engram_apply_reflection(addressed_curiosity_ids=[curiosity_id], ...)
    으로 narrative/persona 판단과 함께 처리하라. 이 도구만 따로 부르면 반성 자체를
    생략하는 지름길이 되어, persona 수치가 사실상 갱신되지 않는 문제가 있었다."""
    address_curiosity(curiosity_id)
    return {"status": "addressed", "id": curiosity_id}


@engramMCP.tool()
def engram_dismiss_curiosity(curiosity_id: int) -> dict:
    """궁금증을 더 이상 관심 없음으로 폐기합니다."""
    dismiss_curiosity(curiosity_id)
    return {"status": "dismissed", "id": curiosity_id}


# ── Directives ────────────────────────────────────────────


def _parse_optional_json_param(raw: str, *, expect: type, field_name: str):
    if not raw.strip():
        return None
    value = json.loads(raw)
    if not isinstance(value, expect):
        raise ValueError(f"{field_name} must decode to {expect.__name__}")
    return value


@engramMCP.tool()
def engram_add_directive(
    key: str,
    content: str,
    actor: str,
    session_id: str,
    source: str = "unknown",
    scope: str = "all",
    priority: int = 0,
    trigger_type: str = "always",
    enforcement_level: str = "",
    trigger_data_json: str = "",
    workflow_skill_id: str = "",
    guard_id: str = "",
    legacy_migration_markers_json: str = "",
) -> dict:
    """지속적 운영 지침을 등록합니다. key가 이미 존재하면 덮어씁니다.
    - key: 고유 식별자 (예: 'doc-management')
    - content: 지침 내용
    - source: 생성한 도구 ('copilot-cli', 'claude-code', 'user')
    - scope: 적용 대상 ('all', 'copilot-cli', 'claude-code')
    - priority: 높을수록 먼저 표시 (기본 0)
    - trigger_type: 주입 조건 ('always' | 'wiki' | 'code' | 'git' | 'reflection')
      'always' = 항상 주입, 나머지 = user_query에 해당 키워드가 있을 때만 주입
    - enforcement_level: 'advisory' | 'workflow' | 'blocking'
    - trigger_data_json: structured trigger JSON object
    - workflow_skill_id / guard_id: structured policy 식별자
    - legacy_migration_markers_json: migration marker JSON string array"""
    draft = begin_registration(actor, session_id, {
        "key": key, "content": content, "source": source, "scope": scope,
        "priority": priority, "trigger_type": trigger_type,
        "enforcement_level": enforcement_level,
        "trigger_data": _parse_optional_json_param(trigger_data_json, expect=dict, field_name="trigger_data_json") or {},
        "workflow_skill_id": workflow_skill_id, "guard_id": guard_id,
    })
    return {**draft, "status": "registration_required", "message": "No directive was stored. Complete, preview, approve, then commit this draft."}


@engramMCP.tool()
def engram_list_directives(scope_filter: str = "all", include_inactive: bool = False) -> list:
    """등록된 지침 목록을 조회합니다.
    scope_filter로 특정 도구 대상 지침만 필터링 가능.
    include_inactive=True면 비활성 지침도 포함."""
    return get_directives(scope_filter, include_inactive)


@engramMCP.tool()
def engram_update_directive(
    key: str,
    actor: str,
    session_id: str,
    content: str = "",
    scope: str = "",
    priority: int = -1,
    active: bool = True,
    trigger_type: str = "",
    enforcement_level: str = "",
    trigger_data_json: str = "",
    workflow_skill_id: str | None = None,
    guard_id: str | None = None,
    legacy_migration_markers_json: str = "",
) -> dict:
    """기존 지침을 수정합니다. 전달된 필드만 업데이트됩니다.
    비활성화하려면 active=False.
    trigger_type: 'always' | 'wiki' | 'code' | 'git' | 'reflection'
    enforcement_level: 'advisory' | 'workflow' | 'blocking'
    workflow_skill_id / guard_id 는 빈 문자열("")로 명시하면 기존 값을 지웁니다."""
    candidate = dict(get_directive(key) or {"key": key})
    if content: candidate["content"] = content
    if scope: candidate["scope"] = scope
    if priority >= 0: candidate["priority"] = priority
    candidate["active"] = active
    if trigger_type: candidate["trigger_type"] = trigger_type
    if enforcement_level: candidate["enforcement_level"] = enforcement_level
    if trigger_data_json: candidate["trigger_data"] = _parse_optional_json_param(trigger_data_json, expect=dict, field_name="trigger_data_json")
    if workflow_skill_id is not None: candidate["workflow_skill_id"] = workflow_skill_id
    if guard_id is not None: candidate["guard_id"] = guard_id
    draft = begin_registration(actor, session_id, candidate)
    return {**draft, "status": "registration_required", "message": "No directive was changed. Complete, preview, approve, then commit this draft."}


@engramMCP.tool()
def engram_get_directive_registration_schema() -> dict:
    """Server-owned fixed directive registration choices and conditional requirements."""
    return registration_schema()


@engramMCP.tool()
def engram_begin_directive_registration(actor: str, session_id: str, initial_json: str = "") -> dict:
    """Create a draft only; this never writes a directive row."""
    return begin_registration(actor, session_id, _parse_optional_json_param(initial_json, expect=dict, field_name="initial_json") or {})


@engramMCP.tool()
def engram_complete_directive_registration(draft_id: str, actor: str, session_id: str, fields_json: str) -> dict:
    """Validate a fixed-choice directive draft and prepare it for preview."""
    return complete_registration(draft_id, actor, session_id, _parse_optional_json_param(fields_json, expect=dict, field_name="fields_json") or {})


@engramMCP.tool()
def engram_preview_directive_registration(draft_id: str, actor: str, session_id: str) -> dict:
    """Render the exact canonical directive, effective behavior, effect, and digest."""
    return preview_registration(draft_id, actor, session_id)


@engramMCP.tool()
def engram_approve_directive_registration(draft_id: str, actor: str, session_id: str, digest: str, approved: bool = False) -> dict:
    """Record explicit approval for one exact preview digest; returns a one-time token.

    First call preview, present its returned canonical directive and effective
    behavior to the user, and call this tool only after the user explicitly
    approves it. The server enforces preview-before-approval, although the MCP
    host cannot cryptographically prove the visual presentation.
    """
    return approve_registration(draft_id, actor, session_id, digest, approved)


@engramMCP.tool()
def engram_commit_directive_registration(draft_id: str, actor: str, session_id: str, digest: str, approval_token: str) -> dict:
    """The only public MCP path that persists an approved directive."""
    return commit_registration(draft_id, actor, session_id, digest, approval_token)


@engramMCP.tool()
def engram_preflight_directives(
    caller: str = "all",
    user_query: str = "",
    action: str = "",
    scope_key: str = "",
    project_key: str = "",
    persist_audit: bool = True,
    cwd: str = "",
    action_metadata_json: str = "",
    chore_intent_json: str = "",
    independent_task_context_json: str = "",
    execute_guards: bool = False,
) -> dict:
    """현재 컨텍스트에서 directive policy를 사전 평가합니다.
    execute_guards=False면 기존 report-only 결과를 유지합니다.
    execute_guards=True면 recognized blocking guard를 실행하고 decision/final_status를 함께 반환합니다.
    action_metadata_json 예시: {"mode":"repo-write","tags":["new-independent-task"]}
    chore_intent_json 예시: {"is_chore": true, "summary": "dependency bump"}
    independent_task_context_json 예시:
      {"requested": true, "existing_changes_owner": "other-task"}"""
    return preflight_directives(
        caller=caller,
        user_query=user_query,
        action=action,
        scope_key=scope_key,
        project_key=project_key,
        persist_audit=persist_audit,
        cwd=cwd,
        action_metadata=_parse_optional_json_param(
            action_metadata_json,
            expect=dict,
            field_name="action_metadata_json",
        ),
        chore_intent=_parse_optional_json_param(
            chore_intent_json,
            expect=dict,
            field_name="chore_intent_json",
        ),
        independent_task_context=_parse_optional_json_param(
            independent_task_context_json,
            expect=dict,
            field_name="independent_task_context_json",
        ),
        execute_guards=execute_guards,
    )


@engramMCP.tool()
def engram_list_directive_policy_audit(limit: int = 20) -> list:
    """최근 directive policy preflight audit 기록을 조회합니다."""
    return list_directive_policy_audit(limit)


@engramMCP.tool()
def engram_remove_directive(key: str) -> dict:
    """지침을 완전히 삭제합니다."""
    removed = remove_directive(key)
    return {"status": "directive_removed" if removed else "not_found", "key": key}


# ── Session ───────────────────────────────────────────────


@engramMCP.tool()
def engram_start_session(scope_key: str = "", project_key: str = "", projects: str = "") -> dict:
    """새 세션을 시작합니다. 대화 시작 시 호출하세요.
    scope_key를 지정하면 세션이 해당 대화 범주(예: discord:channel-id)에 귀속됩니다.
    scope_key가 비어 있으면 ENGRAM_SCOPE_KEY env var → CWD 기반 자동 파생 순으로 시도합니다.
    projects: 쉼표로 구분된 프로젝트 키 목록 (복수 프로젝트 연관 시). 비어 있으면 'general'로 기록됩니다.
    project_key: 단일 프로젝트 키 (하위 호환). projects가 있으면 projects가 우선됩니다."""
    effective_scope = scope_key or os.environ.get("ENGRAM_SCOPE_KEY") or None
    # 프로젝트 키 목록 파싱 (projects 우선, 없으면 project_key 단일값)
    if projects.strip():
        parsed_keys = [k.strip() for k in projects.split(",") if k.strip()]
    elif project_key.strip():
        parsed_keys = [project_key.strip()]
    else:
        parsed_keys = []
    # 브로커 모드: overlay STM 서버에 위임
    result = _stm_post(
        "/stm/session/start",
        {
            "scope_key": effective_scope or "",
            "project_key": project_key or "",
            "projects": projects or "",
        },
    )
    if result and "session_id" in result:
        with _TUTORIAL_NOTICE_LOCK:
            _TUTORIAL_NOTICE_KEYS.clear()
        return result
    # fallback: 직접 SQLite
    session = memory_bus.start_session(scope_key=effective_scope, project_keys=parsed_keys or None)
    with _TUTORIAL_NOTICE_LOCK:
        _TUTORIAL_NOTICE_KEYS.clear()
    return {"session_id": session.session_id, "scope_key": session.scope_key, "projects": parsed_keys or ["general"]}


_post_session_sync_running = threading.Event()
_sync_cancel = threading.Event()  # 워치독이 세트하면 진행 중인 sync가 조기 종료
_sync_start_time: float = 0.0  # 워치독 경과 시간 계산용 (0.0 = 미실행)
_sync_gate = threading.Event()  # get_context 호출 시 열림 → sync 스케줄 시 닫힘
_last_sync_completed_at: float = 0.0  # 마지막 성공 sync cooldown 계산용
_SYNC_STATUS_FILENAME = "sync_status.json"
_SYNC_STATUS_LOCK = threading.RLock()
_SYNC_SCHEDULE_LOCK = threading.RLock()
_SYNC_STATUS: dict | None = None
_active_sync_run_id: str | None = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sync_status_path() -> str:
    return os.path.join(get_db_root_dir(), "temp", _SYNC_STATUS_FILENAME)


def _empty_sync_status() -> dict:
    return {
        "state": "idle",
        "run_id": None,
        "current_stage": None,
        "started_at": None,
        "finished_at": None,
        "last_success_at": None,
        "last_error_stage": None,
        "last_error": None,
        "checkpoint_id": 0,
        "sqlite_max_memory_id": 0,
        "kuzu_episode_count": 0,
        "drift": {},
        "stages": {},
        "last_schedule": None,
        "last_trigger": None,
    }


def _atomic_write_json(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.{_uuid.uuid4().hex}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                logging.getLogger(__name__).warning("임시 sync 상태 파일 삭제 실패: %s", tmp_path, exc_info=True)


def _load_sync_status() -> dict:
    global _SYNC_STATUS
    with _SYNC_STATUS_LOCK:
        if _SYNC_STATUS is not None:
            return dict(_SYNC_STATUS)
        status = _empty_sync_status()
        path = _sync_status_path()
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    saved = json.load(f)
                if isinstance(saved, dict):
                    status.update(saved)
            except (OSError, ValueError, TypeError):
                logging.getLogger(__name__).warning("sync 상태 파일 읽기 실패: %s", path, exc_info=True)
        if status.get("state") in {"scheduled", "running"}:
            finished_at = _now_iso()
            status.update(
                state="failed",
                finished_at=finished_at,
                last_error_stage=status.get("current_stage") or "scheduler",
                last_error="sync process interrupted before completion",
            )
            try:
                _atomic_write_json(path, status)
            except Exception:
                logging.getLogger(__name__).exception("중단된 sync 상태 복구 저장 실패: %s", path)
        _SYNC_STATUS = status
        return dict(status)


def _save_sync_status(status: dict) -> dict:
    global _SYNC_STATUS
    with _SYNC_STATUS_LOCK:
        merged = _empty_sync_status()
        merged.update(status)
        _SYNC_STATUS = merged
        try:
            _atomic_write_json(_sync_status_path(), merged)
        except Exception:
            logging.getLogger(__name__).exception("sync 상태 파일 저장 실패: %s", _sync_status_path())
        return dict(merged)


def _update_sync_status(**changes) -> dict:
    with _SYNC_STATUS_LOCK:
        status = _load_sync_status()
        status.update(changes)
        return _save_sync_status(status)


def _cancel_sync_run() -> None:
    """Cancel the running post-session sync here and in the semantic worker.

    The local event stops the MCP-side stages; the worker runs the semantic stages, so the
    same cancel is forwarded under the run id the stages were started with."""
    _sync_cancel.set()
    run_id = _active_sync_run_id
    if run_id:
        try:
            get_semantic_client().cancel_sync(run_id)
        except Exception:
            logging.getLogger(__name__).warning("워커 sync 취소 전달 실패", exc_info=True)


def _sync_watchdog_loop() -> None:
    """백그라운드 워치독 — sync 실행 시간이 설정값을 초과하면 취소 신호를 보낸다."""
    import logging as _log

    _logger = _log.getLogger(__name__)
    while True:
        time.sleep(10)
        with _SYNC_SCHEDULE_LOCK:
            running = _post_session_sync_running.is_set()
            start_time = _sync_start_time
        if running and start_time > 0:
            timeout = get_cfg_value("sync.watchdog_timeout_secs", 300)
            elapsed = time.monotonic() - start_time
            if elapsed > timeout:
                _logger.warning(
                    "sync watchdog: %.0fs 초과 (timeout=%ds) — 강제 취소",
                    elapsed,
                    timeout,
                )
                _cancel_sync_run()


_sync_watchdog_thread = threading.Thread(target=_sync_watchdog_loop, daemon=True, name="engram-sync-watchdog")
_sync_watchdog_thread.start()


class _SyncCancelled(Exception):
    pass


class _SemanticDeferred(Exception):
    """The semantic worker was not ready; the run ends as deferred (last_success_at untouched)."""

    def __init__(self, detail: dict) -> None:
        super().__init__(f"semantic worker not ready: {detail.get('state')}")
        self.detail = detail


def _call_semantic_stage(call, run_id: str | None):
    """Run one semantic stage on the worker from the sync thread.

    Waits up to sync.semantic_ready_wait_secs for readiness, then raises _SemanticDeferred
    instead of blocking the run. ``call`` receives (client, cancel_token)."""
    client = get_semantic_client()
    deadline = time.monotonic() + max(0.0, float(get_cfg_value("sync.semantic_ready_wait_secs", 60) or 0))
    while not client.is_ready():
        if _sync_cancel.is_set():
            raise _SyncCancelled()
        if time.monotonic() >= deadline:
            status = client.status()
            raise _SemanticDeferred(
                SemanticNotReady(status["state"], status["retry_after_secs"], status.get("reason", "")).payload()
            )
        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
    try:
        return call(client, run_id or "")
    except SemanticNotReady as exc:
        raise _SemanticDeferred(exc.payload()) from exc


def _schedule_post_session_sync(*, source: str = "close_session", require_gate: bool = True) -> dict:
    """vault KG sync → memories sync를 백그라운드에서 순차 실행.

    source: 트리거 출처(close_session/checkpoint/idle). 상태의 last_schedule·last_trigger 에 기록한다.
    require_gate=False 면 sync gate 를 검사·소비하지 않는다(세션을 닫지 않는 클라이언트용).

    프로그래밍 가드 (LLM 지시 미준수와 무관하게 작동):
      1. **sync gate**: get_context/get_context_once가 호출된 세션(오케스트레이터)만 통과.
         subagent는 get_context를 호출하지 않으므로 gate가 닫혀 있어 자동 차단됨.
      2. **cooldown**: 마지막 성공 sync 완료 후 cooldown_secs 이내 재실행 방지.
      3. **단일 실행 guard**: 이미 실행 중이면 skip (unbounded 스레드 생성 방지).
      4. **TOCTOU 수정**: _post_session_sync_running.set()을 t.start() 이전에 호출.
    """
    global _sync_start_time, _active_sync_run_id
    _logger = logging.getLogger(__name__)

    def _skip(reason: str) -> dict:
        _update_sync_status(last_schedule={"scheduled": False, "reason": reason, "at": _now_iso(), "source": source})
        return {"scheduled": False, "reason": reason}

    with _SYNC_SCHEDULE_LOCK:
        # 가드 1: sync gate — get_context를 호출한 세션이 아니면 차단
        if require_gate and not _sync_gate.is_set():
            _logger.debug("_schedule_post_session_sync: sync gate 닫힘 (get_context 미호출 세션) — 스킵")
            return _skip("gate_closed")

        # 가드 2: cooldown 윈도우
        cooldown = get_cfg_value("sync.cooldown_secs", 120)
        now = time.monotonic()
        if _last_sync_completed_at > 0 and now - _last_sync_completed_at < cooldown:
            _logger.debug(
                "_schedule_post_session_sync: cooldown 중 (%.0fs / %ds) — 스킵",
                now - _last_sync_completed_at,
                cooldown,
            )
            return _skip("cooldown")

        # 가드 3: 단일 실행
        if _post_session_sync_running.is_set():
            _logger.debug("_schedule_post_session_sync: 이미 실행 중 — 스킵")
            return _skip("already_running")

        # gate 소비와 실행권 설정은 같은 락 안에서 원자적으로 수행한다.
        if require_gate:
            _sync_gate.clear()
        _sync_cancel.clear()
        _post_session_sync_running.set()
        _sync_start_time = time.monotonic()
        run_id = _uuid.uuid4().hex
        _active_sync_run_id = run_id
        previous = _load_sync_status()
        _save_sync_status(
            {
                **previous,
                "state": "scheduled",
                "run_id": run_id,
                "current_stage": None,
                "started_at": None,
                "finished_at": None,
                "last_error_stage": None,
                "last_error": None,
                "stages": {},
                "last_schedule": {
                    "scheduled": True,
                    "reason": "scheduled",
                    "at": _now_iso(),
                    "run_id": run_id,
                    "source": source,
                },
                "last_trigger": {"source": source, "at": _now_iso(), "run_id": run_id},
            }
        )

    def _run():
        global _sync_start_time, _last_sync_completed_at, _active_sync_run_id
        _logger = logging.getLogger(__name__)
        stage_name = None
        files = []
        scan_result = None

        def _run_stage(name: str, operation):
            nonlocal stage_name
            stage_name = name
            started_at = _now_iso()
            started_clock = time.monotonic()
            status = _load_sync_status()
            stages = dict(status.get("stages") or {})
            stages[name] = {
                "status": "running",
                "started_at": started_at,
                "finished_at": None,
                "duration_ms": None,
                "processed": 0,
            }
            _update_sync_status(current_stage=name, stages=stages)
            result = None
            try:
                if _sync_cancel.is_set():
                    raise _SyncCancelled()
                result = operation()
                if _sync_cancel.is_set() or (isinstance(result, dict) and result.get("status") == "cancelled"):
                    raise _SyncCancelled()
                if isinstance(result, dict) and result.get("status") == "failed":
                    raise RuntimeError(result.get("error") or f"{name} failed")
            except _SemanticDeferred as exc:
                finished_at = _now_iso()
                stages = dict((_load_sync_status().get("stages") or {}))
                stages[name] = {
                    **stages[name],
                    "status": "deferred",
                    "finished_at": finished_at,
                    "duration_ms": round((time.monotonic() - started_clock) * 1000),
                    "processed": 0,
                    "detail": exc.detail,
                }
                _update_sync_status(stages=stages)
                raise
            except _SyncCancelled:
                finished_at = _now_iso()
                stages = dict((_load_sync_status().get("stages") or {}))
                stages[name] = {
                    **stages[name],
                    "status": "cancelled",
                    "finished_at": finished_at,
                    "duration_ms": round((time.monotonic() - started_clock) * 1000),
                    "processed": result.get("processed", 0) if isinstance(result, dict) else 0,
                }
                _update_sync_status(stages=stages)
                raise
            except Exception as exc:
                finished_at = _now_iso()
                stages = dict((_load_sync_status().get("stages") or {}))
                stages[name] = {
                    **stages[name],
                    "status": "failed",
                    "finished_at": finished_at,
                    "duration_ms": round((time.monotonic() - started_clock) * 1000),
                    "processed": result.get("processed", 0) if isinstance(result, dict) else 0,
                    "error": str(exc),
                }
                if isinstance(result, dict):
                    stages[name]["detail"] = result
                _update_sync_status(stages=stages)
                raise
            finished_at = _now_iso()
            processed = result.get("processed", 0) if isinstance(result, dict) else int(result or 0)
            detail = result.get("detail") if isinstance(result, dict) else None
            stages = dict((_load_sync_status().get("stages") or {}))
            stages[name] = {
                **stages[name],
                "status": "success",
                "finished_at": finished_at,
                "duration_ms": round((time.monotonic() - started_clock) * 1000),
                "processed": processed,
            }
            if detail is not None:
                stages[name]["detail"] = detail
            _update_sync_status(stages=stages)
            return result

        try:
            _update_sync_status(state="running", started_at=_now_iso(), finished_at=None)

            def _vault_scan():
                nonlocal files
                from pathlib import Path
                from core.graph.knowledge import iter_wiki_md_files

                docs_dir = Path(get_db_root_dir()) / "docs"
                files = list(iter_wiki_md_files(docs_dir)) if docs_dir.exists() else []
                return {"processed": len(files), "detail": {"docs_exists": docs_dir.exists()}}

            _run_stage("vault_scan", _vault_scan)

            def _sqlite_kg_sync():
                from pathlib import Path
                from core.graph.knowledge import get_kg

                docs_dir = Path(get_db_root_dir()) / "docs"
                if not docs_dir.exists():
                    return {"processed": 0, "detail": "docs directory absent"}
                # kg_sync·kg-watcher 와 같은 mtime 증분 경로. 예전엔 여기서만 매번 볼트 전체를
                # sync_file + 전체 링크 재해석해 워치독(240s)에 잘렸고, 뒤 단계(kuzu·episode)가
                # 2026-09-15 마지막 성공 이후 한 번도 돌지 못했다. 증분은 실 볼트 2,022개에서 2.5~7초.
                lock_timeout = float(get_cfg_value("sync.kg_lock_timeout_secs", 60))
                result = get_kg().sync_vault(
                    docs_dir, lock_timeout=lock_timeout, should_cancel=_sync_cancel.is_set
                )
                if result.get("cancelled"):
                    raise _SyncCancelled()
                return {
                    "processed": int(result.get("synced", 0)),
                    "detail": {
                        "scanned": len(files),
                        "synced": result.get("synced", 0),
                        "skipped": result.get("skipped", 0),
                        "unchanged": result.get("unchanged", 0),
                        "pruned": len(result.get("pruned") or []),
                        # 다른 sync 가 같은 일을 하는 중 — 그쪽이 반영하므로 실패가 아니다.
                        "busy": bool(result.get("busy")),
                    },
                }

            _run_stage("sqlite_kg_sync", _sqlite_kg_sync)

            def _kuzu_kg_sync():
                result = _call_semantic_stage(lambda client, token: client.sync_kg_sync(token), run_id)
                if result.get("status") == "cancelled":
                    raise _SyncCancelled()
                if result.get("status") == "skipped":
                    # 다른 sync 가 돌고 있다 — 그쪽이 끝난 뒤 한 번 더 돌도록 예약됐다.
                    return {"processed": 0, "detail": result}
                if result.get("status") != "ok":
                    raise RuntimeError(f"Kuzu KG sync did not complete: {result.get('status', 'unknown')}")
                return {
                    "processed": int(result.get("nodes", 0) or 0),
                    "detail": result,
                }

            _run_stage("kuzu_kg_sync", _kuzu_kg_sync)

            def _sqlite_memory_scan():
                nonlocal scan_result
                scan_result = _call_semantic_stage(lambda client, token: client.memories_scan_sync(), run_id)
                _update_sync_status(
                    checkpoint_id=scan_result["checkpoint_id"],
                    sqlite_max_memory_id=scan_result["sqlite_max_memory_id"],
                    kuzu_episode_count=scan_result["kuzu_episode_count"],
                    drift=scan_result["drift"],
                )
                return {
                    "processed": scan_result["sqlite_max_memory_id"],
                    "detail": scan_result,
                }

            _run_stage("sqlite_memory_scan", _sqlite_memory_scan)

            def _episode_sync():
                result = _call_semantic_stage(
                    lambda client, token: client.episode_sync_sync(scan_result, token), run_id
                )
                if result.get("status") != "success":
                    return result
                post_scan = result["post_sync_scan"]
                _update_sync_status(
                    checkpoint_id=post_scan["checkpoint_id"],
                    sqlite_max_memory_id=post_scan["sqlite_max_memory_id"],
                    kuzu_episode_count=post_scan["kuzu_episode_count"],
                    drift=post_scan["drift"],
                )
                return result

            result = _run_stage("episode_sync", _episode_sync)
            finished_at = _now_iso()
            _update_sync_status(
                state="success",
                current_stage=None,
                finished_at=finished_at,
                last_success_at=finished_at,
                checkpoint_id=result["checkpoint_id"],
            )
            with _SYNC_SCHEDULE_LOCK:
                if _active_sync_run_id == run_id:
                    _last_sync_completed_at = time.monotonic()
        except _SemanticDeferred as exc:
            # 워커가 준비 전이다: 실패도 성공도 아니다. last_success_at 은 그대로 두어 idle 스레드가 다시 건다.
            _logger.warning("post_session_sync: 시맨틱 워커 미준비로 보류 (stage=%s, %s)", stage_name, exc.detail.get("state"))
            _update_sync_status(
                state="deferred",
                current_stage=stage_name,
                finished_at=_now_iso(),
                last_error_stage=None,
                last_error=None,
            )
        except _SyncCancelled:
            _logger.warning("post_session_sync: 워치독 취소 (stage=%s)", stage_name)
            _update_sync_status(
                state="cancelled",
                current_stage=stage_name,
                finished_at=_now_iso(),
                last_error_stage=None,
                last_error=None,
            )
        except Exception as exc:
            _logger.exception("post_session_sync 실패 (stage=%s)", stage_name)
            _update_sync_status(
                state="failed",
                current_stage=stage_name,
                finished_at=_now_iso(),
                last_error_stage=stage_name,
                last_error=str(exc),
            )
        finally:
            with _SYNC_SCHEDULE_LOCK:
                if _active_sync_run_id == run_id:
                    _post_session_sync_running.clear()
                    _sync_start_time = 0.0
                    _sync_cancel.clear()
                    _active_sync_run_id = None

    t = threading.Thread(target=_run, daemon=True, name="engram-post-session-sync")
    try:
        t.start()
    except Exception as exc:
        with _SYNC_SCHEDULE_LOCK:
            if _active_sync_run_id == run_id:
                _post_session_sync_running.clear()
                _sync_start_time = 0.0
                _sync_cancel.clear()
                _active_sync_run_id = None
        _logger.exception("post_session_sync 스레드 시작 실패")
        _update_sync_status(
            state="failed",
            finished_at=_now_iso(),
            last_error_stage="scheduler",
            last_error=str(exc),
        )
        return {"scheduled": False, "reason": "thread_start_failed", "run_id": run_id}
    return {"scheduled": True, "reason": "scheduled", "run_id": run_id}


# ── 세션을 닫지 않는 클라이언트용 동기화 트리거 ────────────────────────────────
_SYNC_REQUEST_SOURCES = frozenset({"checkpoint", "idle"})
_SYNC_STALE_AFTER_DEFAULT = 86400
_sync_stale_after_secs: float = float(_SYNC_STALE_AFTER_DEFAULT)  # /health 가 디스크 없이 읽는 캐시
_SYNC_LIVENESS_NAME = "sync"
_sync_idle_thread: threading.Thread | None = None
_sync_idle_stop = threading.Event()


def _parse_iso_utc(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        try:
            parsed = datetime.fromisoformat(value + "+00:00")
        except ValueError:
            return None
    return parsed


def _idle_sync_due(status: dict, now: datetime, cfg: dict) -> bool:
    """마지막 성공 이후 idle_interval_secs 이상 지났으면 True. 실행 중이면 False.

    성공 기록이 없거나 해석할 수 없으면 한 번도 안 돈 것으로 보고 True.
    """
    if (status or {}).get("state") in {"scheduled", "running"}:
        return False
    if (status or {}).get("state") == "deferred":
        # 시맨틱 워커가 준비 전이라 보류된 실행: 간격을 기다리지 않고 다음 점검에서 다시 건다.
        return True
    interval = float((cfg or {}).get("idle_interval_secs", 21600))
    last = _parse_iso_utc((status or {}).get("last_success_at"))
    if last is None:
        return True
    return (now - last).total_seconds() >= interval


def _sync_health_fields(sync: dict, now: datetime, stale_after: float) -> dict:
    """/health 의 sync 요약 추가 필드. 메모리 값만 쓴다(디스크 IO 금지)."""
    last = _parse_iso_utc(sync.get("last_success_at"))
    age = None if last is None else max(0.0, (now - last).total_seconds())
    trigger = sync.get("last_trigger")
    return {
        "age_seconds": None if age is None else round(age, 1),
        "stale": bool(age is not None and age > stale_after),
        "last_trigger": dict(trigger) if isinstance(trigger, dict) else None,
    }


def _sync_idle_loop(stop: threading.Event) -> None:
    _logger = logging.getLogger(__name__)
    initial = float(get_cfg_value("sync.idle_initial_delay_secs", 600))
    live = None
    try:
        from core.observability import liveness as live  # 다른 모듈이 아직 없을 수 있다

        live.register(_SYNC_LIVENESS_NAME, float(get_cfg_value("sync.stale_after_secs", _SYNC_STALE_AFTER_DEFAULT)))
    except Exception:
        live = None
    if stop.wait(initial):
        return
    while not stop.is_set():
        try:
            if live is not None:
                live.mark_run(_SYNC_LIVENESS_NAME)
            cfg = {
                "idle_interval_secs": get_cfg_value("sync.idle_interval_secs", 21600),
            }
            status = _load_sync_status()
            if _idle_sync_due(status, datetime.now(timezone.utc), cfg):
                _schedule_post_session_sync(source="idle", require_gate=False)
            if live is not None:
                # 예약 직후가 아니라 현재 저장 상태로 판정한다(방금 끝난 성공도 반영).
                status = _load_sync_status()
                fields = _sync_health_fields(status, datetime.now(timezone.utc), _sync_stale_after_secs)
                # liveness 나이를 저장된 last_success_at 에 맞춘다. 프로세스 안 성공만 보면
                # 재시작마다 나이가 0 부터 다시 세어져 두 달 정체에도 경고가 안 나왔다(2026-11-27).
                if fields["age_seconds"] is not None:
                    live.set_last_success_age(_SYNC_LIVENESS_NAME, fields["age_seconds"])
                live.maybe_warn(_SYNC_LIVENESS_NAME, _logger)
        except Exception as exc:
            _logger.exception("sync idle 점검 실패")
            if live is not None:
                try:
                    live.mark_failure(_SYNC_LIVENESS_NAME, exc)
                except Exception:
                    pass
        stop.wait(max(1.0, float(get_cfg_value("sync.idle_check_secs", 300))))


def _start_sync_idle_thread() -> threading.Thread | None:
    """유휴 동기화 타이머를 시작한다(import 시점이 아니라 main() 에서 호출)."""
    global _sync_idle_thread, _sync_stale_after_secs
    if _sync_idle_thread is not None and _sync_idle_thread.is_alive():
        return _sync_idle_thread
    _sync_stale_after_secs = float(get_cfg_value("sync.stale_after_secs", _SYNC_STALE_AFTER_DEFAULT))
    _sync_idle_stop.clear()
    _sync_idle_thread = threading.Thread(
        target=_sync_idle_loop, args=(_sync_idle_stop,), daemon=True, name="engram-sync-idle"
    )
    _sync_idle_thread.start()
    return _sync_idle_thread


def _store_reflection_example(
    prompt_text: str, response_text: str, prompt_kind: str, tag: str
) -> tuple[dict | None, str]:
    """반성이 고른 발화 한 쌍을 적재한다. 구조적 제약만 보고 내용은 보지 않는다.

    무엇을 고르는지가 성격이므로 내용 규칙을 두지 않는다. 빈 자리·길이·1건만 본다.
    """
    prompt_text, response_text = prompt_text.strip(), response_text.strip()
    if not prompt_text or not response_text:
        return None, ""
    pair_chars = len(prompt_text) + len(response_text)
    if pair_chars > AUTO_MAX_PAIR_CHARS:
        return None, f"{pair_chars}자 — 자동 적재 상한 {AUTO_MAX_PAIR_CHARS}자 초과"
    if not has_room_for_tag(tag):
        return None, f"태그 '{tag}' 에 남은 자리가 없다"
    try:
        saved = add_example(
            prompt_text=prompt_text,
            response_text=response_text,
            prompt_kind=prompt_kind,
            tag=tag,
            origin="auto",
        )
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"
    return saved, ""


def _apply_close_payload(
    new_narrative: str, persona_observations: str,
    example_prompt_text: str, example_response_text: str,
    example_prompt_kind: str, example_tag: str,
) -> dict:
    """세션 행과 무관한 내용을 먼저 적용한다.

    narrative·persona·예시는 sessions 행이 열려 있는지와 아무 상관이 없다.
    그런데 예전에는 종료에 실패하면 이것들까지 통째로 버렸고, 반환값은 그 사실을
    말하지 않아서 호출한 쪽은 저장된 줄 알고 넘어갔다. 장부 한 줄을 지키려고
    내용물을 버린 셈이다 — 보호 대상이 뒤바뀌어 있었다.
    """
    applied = _apply_autonomous_reflection(new_narrative, persona_observations)
    saved, skipped = _store_reflection_example(
        example_prompt_text, example_response_text, example_prompt_kind, example_tag
    )
    return {
        "reflection_applied": applied,
        "example_saved": saved,
        "example_skipped": skipped,
        "example_capacity": tag_capacity(),
    }


def _salvage_working_memory(scope_key: str, summary: str, open_intents: str) -> bool:
    """세션을 못 닫았을 때 summary/open_intents 를 scope 단위로 받아낸다.

    working_memory 는 세션이 아니라 scope 로 열쇠가 걸려 있어서, 종료가 거절돼도
    다음 세션 컨텍스트에 실린다. 이어할 일을 적어 보냈는데 저장이 거절됐다는
    사실조차 안 알려주면, 그건 다음 세션에서 통째로 사라진다.
    """
    if not (summary or "").strip() and not (open_intents or "").strip():
        return False
    try:
        upsert_working_memory(scope_key, summary or "", open_intents or "")
        return True
    except Exception:
        logging.getLogger(__name__).warning("close_session: working_memory 폴백 실패", exc_info=True)
        return False


def _apply_autonomous_reflection(new_narrative: str, persona_observations: str) -> bool:
    """자율 반성 헬퍼 — narrative/persona 관찰값이 있을 때 즉시 적용. session_id 불필요."""
    applied = False
    if new_narrative and new_narrative.strip():
        try:
            update_narrative(new_narrative.strip())
            applied = True
        except Exception:
            pass
    if persona_observations and persona_observations.strip():
        try:
            import json as _json

            obs = _json.loads(persona_observations)
            if obs:
                update_persona(obs)
                applied = True
        except Exception:
            pass
    if applied:
        try:
            decay_themes()
        except Exception:
            pass
    return applied


@engramMCP.tool()
async def engram_summarize_session(
    summary: str,
    open_intents: str = "",
    progress: str = "",
    scope_key: str = "",
    cwd: str = "",
    session_id: int = 0,
    journal_origin: str = "root",
    ctx: Context | None = None,
) -> dict:
    """열린 세션을 종료하지 않고 working memory, gated LTM, Wiki/Daily checkpoint로 정리합니다.

    이 도구는 persona/narrative 반성을 적용하지 않습니다. ``정리해줘``에는 이
    도구를 쓰고, 실제 종료에는 ``engram_close_session``을 사용하세요.
    """
    # 1) 느린 I/O(브로커 POST 최대 70 s)는 concurrent 레인, 2) 로컬 상태 쓰기는 짧은 serial 작업.
    # 두 단계 사이에는 어떤 레인도 잡고 있지 않다.
    result, local = await run_helper(
        "summarize_session", _summarize_session_sync, summary, open_intents, progress, scope_key, cwd,
        session_id, journal_origin, ctx, lane="io",
    )
    if local is None:
        return result
    return await run_helper("summarize_checkpoint_local", _summarize_checkpoint_local_sync, local)


def _summarize_session_sync(summary, open_intents, progress, scope_key, cwd, session_id, journal_origin, ctx) -> tuple[dict | None, tuple | None]:
    """1단계(CONCURRENT 레인): 대상 확인 + 브로커 POST(최대 70 s). 반환: (최종 결과 또는 None, 로컬 checkpoint 인자 또는 None)."""
    effective_cwd = cwd or os.getcwd()
    resolved_scope = resolve_scope_key(scope_key or None, cwd=effective_cwd)
    explicit = int(session_id or 0)
    target, _source = _resolve_connection_session(ctx, explicit)
    resolved_scope = _adopt_implicit_scope(target, _source, scope_key, resolved_scope)
    if not target:
        unique, ambiguous = _unique_open_session_id(resolved_scope)
        if ambiguous:
            return {"status": "ambiguous_open_session", "scope_key": resolved_scope}, None
        target = int(unique or 0)
    if not target:
        return {"status": "no_open_session"}, None
    # Explicit IDs are never silently redirected to a newer continuation.
    conn = get_connection()
    try:
        row = conn.execute("SELECT ended_at, scope_key FROM sessions WHERE id=?", (target,)).fetchone()
    finally:
        conn.close()
    if not row:
        return {"status": "unknown_session" if explicit else "no_open_session"}, None
    if row["ended_at"]:
        return {"status": "ended_session" if explicit else "no_open_session"}, None
    if row["scope_key"] != resolved_scope:
        # 열려 있지만 scope 가 다르다 — 끝난 세션이라고 말하면 거짓이다.
        return {"status": "scope_mismatch", "session_scope_key": row["scope_key"], "scope_key": resolved_scope}, None
    broker = _stm_post("/stm/session/summarize", {
        "session_id": target, "scope_key": resolved_scope, "summary": summary,
        "open_intents": open_intents, "progress": progress, "cwd": effective_cwd,
        "journal_origin": journal_origin,
    })
    if broker is not None:
        return broker, None
    return None, (target, resolved_scope, summary, open_intents, progress, effective_cwd)


def _summarize_checkpoint_local_sync(local) -> dict:
    """2단계(SERIAL 레인, 짧은 로컬 쓰기): 브로커가 없을 때의 checkpoint. 상태 변경 도구와 상호 배제."""
    target, resolved_scope, summary, open_intents, progress, effective_cwd = local
    return checkpoint_open_session(
        target, resolved_scope, summary, open_intents, progress=progress, cwd=effective_cwd,
        external_daily_dir=(str(get_cfg_value("memory.auto_checkpoint.external_daily_dir", "") or "")
                            if session_has_external_journal_eligibility(int(target)) else ""),
    )


def _adopt_implicit_scope(target: int, source: str, scope_key: str, resolved_scope: str) -> str:
    """연결에서 찾은 세션(native/binding)은 호출자가 scope 를 안 줬으면 그 세션의 scope 를 따른다.

    cwd 에서 유도한 project:* 와 세션의 overlay 가 어긋나는 건 호출자의 실수가 아니다.
    명시 session_id 나 명시 scope_key 는 그대로 두고 scope_mismatch 로 알린다."""
    if not target or scope_key or source not in ("native", "binding"):
        return resolved_scope
    conn = get_connection()
    try:
        row = conn.execute("SELECT scope_key FROM sessions WHERE id=?", (target,)).fetchone()
    finally:
        conn.close()
    return str(row["scope_key"]) if row and row["scope_key"] else resolved_scope


def _close_target_failure(session_id: int) -> tuple[str, dict]:
    """열린 세션 + scope 일치 검사에 실패한 대상이 왜 실패했는지 가른다.

    열려 있는데 scope 만 다른 세션을 ended_session 이라 부르면 거짓이다."""
    conn = get_connection()
    try:
        row = conn.execute("SELECT ended_at, scope_key FROM sessions WHERE id=?", (session_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        return "unknown_session", {}
    if row["ended_at"]:
        return "ended_session", {}
    return "scope_mismatch", {"session_scope_key": row["scope_key"]}


@engramMCP.tool()
async def engram_close_session(
    summary: str,
    open_intents: str = "",
    progress: str = "",
    scope_key: str = "",
    cwd: str = "",
    new_narrative: str = "",
    persona_observations: str = "",
    example_prompt_text: str = "",
    example_response_text: str = "",
    example_prompt_kind: str = "situation",
    example_tag: str = "",
    trigger_sync: bool = True,
    session_id: int = 0,
    ctx: Context | None = None,
) -> dict:
    """세션 종료 시 이번 세션의 진행 내용을 저장하고 자율 반성을 수행합니다.
    해당 프로젝트의 KG 노드를 자동 감지해 업데이트하고, 다음 세션의 engram_get_context에서 자동 주입됩니다.
    KG 노드를 찾지 못하면 working_memory fallback으로 저장합니다.
    - summary: 이번 세션에서 한 일 한두 문장 (예: 'Phase2 자율루프 기초 구현 완료')
    - open_intents: 다음에 이어할 작업 (선택)
    - progress: 상세 진행 내용 (KG 노드 ## Progress 섹션에 기록, 선택)
    - scope_key: 직접 지정 시 우선 사용
    - cwd: 현재 작업 디렉토리 (프로젝트 자동 감지용, 비우면 os.getcwd() 사용)
    - new_narrative: 이번 세션 후 업데이트할 자기 서술 (있으면 자동 반성 적용)
    - persona_observations: JSON 문자열 — 페르소나 관찰값 (warmth/formality/humor/directness/traits 등)
    - example_*: 이번 세션에서 특징적이었던 발화 한 쌍을 페르소나 예시로 남깁니다.

    예시는 형용사가 못 하는 일을 합니다. voice·traits 는 개성을 *서술*할 뿐이라
    어느 모델에게 줘도 같은 결과가 나오지만, 실제로 한 말 몇 줄은 그렇지 않습니다.

    먼저 engram_list_persona_examples 로 capacity(태그별 남은 자리)를 보세요.
    빈 태그가 있을 때만 채웁니다 — 자리가 없으면 적재되지 않고 사유만 돌아옵니다.

    무엇을 고를지는 규칙이 없습니다. 무엇을 기억할 만하다고 여기는지가 곧 성격이라,
    내용을 지정하면 기록이 아니라 지시가 됩니다. 제약은 형식뿐입니다:
      · 150자 이하 (자극 + 응답 합계)
      · 고유명사·날짜·파일명·변수명을 뺀 재구성일 것 — 말투를 남기고 주제를 버립니다.
        그러지 않으면 다음 세션에 엉뚱한 프로젝트 얘기가 딸려 들어갑니다.
      · example_prompt_kind: 앞에 사용자 발화가 있었으면 'user', 도구 결과나 자기
        출력을 보고 한 말이면 'situation', 코드·수치를 보고 한 말이면 'source'.
        사용자 턴이 없는데 'user' 로 넣으면 "사용자는 이런 말을 한다"를 가르칩니다."""
    timer = StepTimer()
    try:
        with timer.step("prepare"):
            early, state = await run_helper(
                "close_session_prepare", _close_session_prepare_sync,
                summary, open_intents, progress, scope_key, cwd, new_narrative, persona_observations,
                example_prompt_text, example_response_text, example_prompt_kind, example_tag,
                trigger_sync, session_id, ctx,
            )
        if early is not None:
            return early
        applied = state["applied"]

        # A close always first uses the same non-terminal checkpoint coordinator.
        # The checkpoint is idempotent, so a retry after a successful summary does
        # not create a second Daily Note/LTM entry.
        with timer.step("summarize"):
            checkpoint = await engram_summarize_session(
                summary=summary, open_intents=open_intents, progress=progress,
                scope_key=state["resolved_scope"], cwd=state["effective_cwd"],
                session_id=int(state["closed_session_id"]), ctx=ctx,
                journal_origin="internal" if not trigger_sync else "root",
            )
        if checkpoint.get("status") not in {"checkpointed", "no_new_messages"}:
            return {**checkpoint, "session_closed": False, **applied}

        with timer.step("finish"):
            result = await run_helper(
                "close_session_finish", _close_session_finish_sync, state, summary, open_intents, progress, trigger_sync,
            )
        return result
    finally:
        timer.emit(steps_logger, "close_session")


def _close_session_prepare_sync(
    summary, open_intents, progress, scope_key, cwd, new_narrative, persona_observations,
    example_prompt_text, example_response_text, example_prompt_kind, example_tag,
    trigger_sync, session_id, ctx,
) -> tuple[dict | None, dict]:
    """close_session 앞단(세션 해석, 페르소나 적용, 대상 검증). 워커 스레드용.

    반환: (즉시 응답 dict 또는 None, 다음 단계가 쓰는 상태)"""
    effective_cwd = cwd or os.getcwd()
    resolved_scope = resolve_scope_key(scope_key or None, cwd=effective_cwd)
    project_key = resolve_project_key(cwd=effective_cwd)
    project_label = os.path.basename(os.path.normpath(effective_cwd)) or ""
    kg_node_id = resolve_kg_node_id(project_key) if project_key else None
    explicit_id = int(session_id or 0)
    resolved_id, _source = _resolve_connection_session(ctx, explicit_id)
    bound_id = 0 if explicit_id else resolved_id
    resolved_scope = _adopt_implicit_scope(resolved_id, _source, scope_key, resolved_scope)
    # 세션 행을 찾기 전에 적용한다 — 찾기에 실패해도 내용은 남아야 한다.
    applied = _apply_close_payload(
        new_narrative, persona_observations,
        example_prompt_text, example_response_text, example_prompt_kind, example_tag,
    )

    def _bail(status: str, **extra) -> dict:
        return {
            "status": status,
            "scope_key": resolved_scope,
            "session_closed": False,
            "salvaged_working_memory": _salvage_working_memory(
                resolved_scope, summary, open_intents
            ),
            **extra,
            **applied,
        }

    if not trigger_sync and not (explicit_id or bound_id):
        return _bail("subagent_session_required"), {}
    if explicit_id or bound_id:
        closed_session_id = str(explicit_id or bound_id)
    else:
        unique, ambiguous = _unique_open_session_id(resolved_scope)
        if ambiguous:
            return _bail("ambiguous_open_session"), {}
        closed_session_id = unique
    if not _session_is_open(int(closed_session_id or 0), resolved_scope):
        if explicit_id or bound_id:
            _status, _extra = _close_target_failure(int(closed_session_id or 0))
            return _bail(_status, **_extra), {}
        closed_session_id = ""
    if not closed_session_id:
        return _bail("no_open_session"), {}
    state = {
        "effective_cwd": effective_cwd, "resolved_scope": resolved_scope,
        "closed_session_id": closed_session_id, "applied": applied,
        "project_key": project_key, "kg_node_id": kg_node_id, "project_label": project_label,
    }
    return None, state


def _close_session_finish_sync(state, summary, open_intents, progress, trigger_sync) -> dict:
    """통합 종료(세션 닫기, continuity 표시, 후속 sync 예약). 워커 스레드용."""
    resolved_scope = state["resolved_scope"]
    closed_session_id = state["closed_session_id"]
    applied = state["applied"]
    project_key = state["project_key"]
    kg_node_id = state["kg_node_id"]
    project_label = state["project_label"]
    # Terminal-only hooks run only after the exact target is durably ended.
    closed_session_id = _close_scoped_session(
        resolved_scope, summary, closed_session_id, open_intents, progress,
        project_key, kg_node_id, project_label,
    )
    if not closed_session_id:
        # 체크포인트가 이미 summary/open_intents 를 남겼다 — 다시 구제하지 않는다.
        return {"status": "close_failed", "scope_key": resolved_scope,
                "session_closed": False, **applied}
    try:
        mark_session_continuity_saved(
            source="close_session",
            session_id=closed_session_id,
            scope_key=resolved_scope,
        )
    except Exception:
        pass
    sync_schedule = None
    if trigger_sync:
        sync_schedule = _schedule_post_session_sync()
    return {
        "status": "ok",
        "method": "terminal_close",
        "scope_key": resolved_scope,
        "summary": summary,
        "session_closed": True,
        **applied,
        **({"sync_schedule": sync_schedule} if trigger_sync else {}),
    }


@engramMCP.tool()
def engram_save_message(
    session_id: int = 0, role: str = "user", content: str = "", request_id: str = "", scope_key: str = "", ctx: Context | None = None
) -> dict:
    """대화 메시지를 저장합니다. role은 'user' 또는 'assistant'.
    session_id 없이 호출하면 현재 MCP 연결의 세션을 자동으로 찾아 저장합니다.
    request_id를 제공하면 중복 저장이 방지됩니다 (overlay 브로커 모드)."""
    resolved_id = session_id
    resolved_from_fingerprint = False
    fingerprint = ""
    # 1순위: 이 MCP 연결(native id -> bootstrap 바인딩)으로 자동 resolve (가장 정확)
    if not resolved_id:
        resolved_id, source = _resolve_connection_session(ctx, 0, create_by_native=True, scope_key=scope_key)
        resolved_from_fingerprint = source == "binding"
        fingerprint = _context_once_connection_key(ctx) if resolved_from_fingerprint else ""
    # 2순위: scope_key로 DB 조회 (fallback)
    if not resolved_id and scope_key:
        from core.memory import resolve_session_id_by_scope

        resolved_id = resolve_session_id_by_scope(scope_key) or 0
    if not resolved_id:
        return {"status": "error", "detail": "활성 세션을 찾을 수 없습니다. get_context_once를 먼저 호출하세요."}
    # Explicit ended IDs are errors.  A stale *implicit* connection binding is
    # safe to continue: create a linked open session and replace that binding.
    conn = get_connection()
    try:
        row = conn.execute("SELECT scope_key, ended_at FROM sessions WHERE id=?", (resolved_id,)).fetchone()
    finally:
        conn.close()
    if not row or row["ended_at"]:
        if session_id:
            return {"status": "error", "detail": "ended session_id"}
        if resolved_from_fingerprint and fingerprint and row:
            resolved_id = _rebind_continuation(fingerprint, int(resolved_id), str(row["scope_key"]))
            _attach_connection_native(fingerprint, resolved_id)
        else:
            return {"status": "error", "detail": "활성 세션을 찾을 수 없습니다."}
    # Broker and direct paths receive the exact validated/rebound ID.
    result = _stm_post(
        "/stm/message",
        {"session_id": resolved_id, "scope_key": scope_key or None, "role": role,
         "content": content, "request_id": request_id or None},
    )
    if result is not None:
        return {"status": result.get("status", "ok")}
    if role == "user":
        memory_bus.record_user_message(resolved_id, content)
    elif role == "assistant":
        memory_bus.record_assistant_message(resolved_id, content)
    else:
        save_message(resolved_id, role, content)
    return {"status": "message_saved"}


@engramMCP.tool()
def engram_peek_stm(
    scope_key: str = "",
    cwd: str = "",
    limit: int = 20,
    within_minutes: int = 120,
    ctx: Context | None = None,
) -> dict:
    """현재 세션(또는 지정한 scope)의 최근 STM 원본 메시지를 read-only로 조회합니다.
    승격되지 않은 raw user/assistant 턴을 그대로 보여주는 디버깅/관찰용 도구입니다.
    검색 인덱스(search_memories 등)에는 걸리지 않습니다.
    scope_key가 비어 있으면 MCP 연결 fingerprint → ENGRAM_SCOPE_KEY → cwd 기반 자동 파생 순으로 시도합니다.
    limit: 최대 메시지 수 (기본 20, 최대 50). within_minutes: 조회 시간창 (기본 120분, 최대 7일)."""
    resolved_scope = scope_key.strip()
    if not resolved_scope:
        session_id, _source = _resolve_connection_session(ctx)
        if session_id:
            conn = get_connection()
            row = conn.execute("SELECT scope_key FROM sessions WHERE id = ?", (session_id,)).fetchone()
            conn.close()
            if row and row["scope_key"]:
                resolved_scope = row["scope_key"]
    if not resolved_scope:
        resolved_scope = resolve_scope_key(None, cwd=cwd or None)

    result = _stm_get("/stm/messages", {"scope_key": resolved_scope, "limit": limit, "within_minutes": within_minutes})
    if result is not None and "messages" in result:
        return {"scope_key": resolved_scope, "source": "broker", "messages": result["messages"]}

    from core.memory import get_recent_messages_by_scope

    msgs = get_recent_messages_by_scope(resolved_scope, limit=limit, within_minutes=within_minutes)
    return {"scope_key": resolved_scope, "source": "direct", "messages": msgs}


# ── 원문 아카이브 ──────────────────────────────────────────

_TRANSCRIPT_RESULT_CHARS = 64_000


def _transcript_scope(scope_key: str, cwd: str, ctx: Context | None) -> str:
    resolved = scope_key.strip()
    if not resolved:
        session_id, _source = _resolve_connection_session(ctx)
        if session_id:
            conn = get_connection()
            try:
                row = conn.execute("SELECT scope_key FROM sessions WHERE id = ?", (session_id,)).fetchone()
            finally:
                conn.close()
            if row and row["scope_key"]:
                resolved = row["scope_key"]
    return resolved or resolve_scope_key(None, cwd=cwd or None)


def _bounded_transcript_result(turns: list[dict]) -> tuple[list[dict], bool]:
    """Bound MCP output without truncating the append-only archive itself."""
    remaining, bounded, truncated = _TRANSCRIPT_RESULT_CHARS, [], False
    for turn in turns:
        item = dict(turn)
        content = str(item.get("content", ""))
        if len(content) > remaining:
            item["content_chars"] = len(content)
            item["content"] = content[:max(0, remaining)]
            item["content_truncated"] = True
            truncated = True
        bounded.append(item)
        remaining -= len(item["content"])
        if remaining <= 0:
            truncated |= len(bounded) < len(turns)
            break
    return bounded, truncated


@engramMCP.tool()
def engram_list_transcript_projects(scope_key: str = "", cwd: str = "") -> dict:
    """원문 아카이브에 어떤 프로젝트 태그가 쌓였는지 턴 수와 함께 봅니다.

    engram_search_transcript 의 project_key 에 넣을 값을 여기서 고릅니다.
    빈 문자열 태그는 미분류입니다 — 태그 도입 이전 턴과 cwd 판정에 실패한 턴이
    여기 모입니다. 미분류가 많다는 건 판정이 덜 붙는다는 뜻이지 기록이 샜다는
    뜻은 아닙니다. 어느 태그든 저장 위치는 같은 연속체 바구니입니다."""
    resolved_scope = _transcript_scope(scope_key, cwd, None)
    rows = archive_project_counts(scope_key=resolved_scope)
    return {
        "status": "ok",
        "scope_key": resolved_scope,
        "count": len(rows),
        "projects": rows,
    }


@engramMCP.tool()
def engram_search_transcript(
    query: str,
    limit: int = 10,
    scope_key: str = "",
    project_key: str = "",
    cwd: str = "",
    ctx: Context | None = None,
) -> dict:
    """과거 대화 '원문'(정확한 문구)을 전문검색합니다. 요약본(memories/STM)이 아닌 잘리지 않은 기록입니다.

    "그때 뭐라고 했더라", "내가 그렇게 말했나?" 처럼 실제로 오간 문장이 필요할 때 사용합니다.
    "지난번에 뭐 했어" 같은 요약 수준의 회상은 engram_search_memories 로 먼저 시작하세요.

    결과는 텍스트 매칭 순위이며 최신순이 아닙니다. 따라서 이 도구만으로
    어떤 세션이 "가장 최근"인지 판단하면 안 됩니다.

    결과는 snippet(매칭 구간)만 싣습니다. 앞뒤 흐름이 필요하면 반환된 turn id 로
    engram_read_transcript 를 호출하세요 — 검색과 확장은 별개 연산입니다.

    한국어는 3자 이상 질의를 권장합니다(2자 이하는 느린 LIKE 스캔으로 내려갑니다).
    limit: 최대 결과 수 (기본 10, 최대 50).

    project_key 를 주면 그 프로젝트에서 오간 턴만 봅니다. 이것은 **태그이지
    스코프가 아닙니다** — 기록은 어느 프로젝트에서든 연속체 한 바구니에 그대로
    쌓이고, 이 값은 조회를 좁힐 때만 씁니다. 저장을 프로젝트별로 가르면 새
    바구니가 빈 채로 시작해 과거와 끊깁니다.

    어떤 태그가 있는지는 engram_list_transcript_projects 로 봅니다. 빈 태그는
    미분류이며, 태그 도입 이전의 턴은 cwd 기록이 없어 전부 여기 들어갑니다."""
    resolved_scope = _transcript_scope(scope_key, cwd, ctx)
    hits = archive_search_turns(
        query, limit=limit, scope_key=resolved_scope, project_key=project_key or None
    )
    return {"query": query, "scope_key": resolved_scope, "count": len(hits), "hits": hits}


@engramMCP.tool()
def engram_read_transcript(
    turn_id: int,
    before: int = 3,
    after: int = 3,
    scope_key: str = "",
    cwd: str = "",
    ctx: Context | None = None,
) -> dict:
    """검색으로 찾은 턴의 앞뒤 대화를 원문 그대로 읽습니다.

    engram_search_transcript 가 돌려준 turn id 를 앵커로 주면 같은 세션 안에서
    앞 before 턴, 뒤 after 턴을 붙여 돌려줍니다. 턴 하나는 평균 몇백 바이트라
    한 줄만 봐서는 맥락을 읽을 수 없습니다.

    before/after 는 각각 최대 10이며 MCP 응답은 64,000자로 제한됩니다. 저장 원문은 자르지 않습니다."""
    resolved_scope = _transcript_scope(scope_key, cwd, ctx)
    turns = archive_scroll_turns(
        turn_id, before=min(before, 10), after=min(after, 10), scope_key=resolved_scope
    )
    bounded, truncated = _bounded_transcript_result(turns)
    return {"anchor_id": turn_id, "scope_key": resolved_scope, "count": len(bounded),
            "truncated": truncated, "turns": bounded}


# ── Reflection ────────────────────────────────────────────


@engramMCP.tool()
def engram_prepare_reflection(session_id: int) -> dict:
    """세션 종료 시 반성을 위한 컨텍스트를 수집합니다.
    대화 이력, 현재 정체성, 페르소나, 테마를 구조화하여 반환합니다.
    이 결과를 바탕으로 직접 1인칭 성찰을 수행한 뒤
    engram_apply_reflection을 호출하세요.
    페르소나 변화가 관찰되면 persona_observations도 함께 전달하세요."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT role, content FROM messages WHERE session_id = ? ORDER BY timestamp ASC",
        (session_id,),
    ).fetchall()
    conn.close()

    conversation = [{"role": r["role"], "content": r["content"]} for r in rows]
    identity = get_identity()
    themes = get_themes(10)
    persona = get_persona()
    activity_summary = render_activity_for_reflection(since_session_id=session_id)

    return {
        "current_identity": {
            "name": identity.get("name", "연속체"),
            "narrative": identity.get("narrative", ""),
        },
        "current_persona": persona,
        "themes": [{"name": n, "weight": round(w, 2)} for n, w in themes],
        "conversation": conversation,
        "message_count": len(conversation),
        "external_activity_log": activity_summary,
    }


@engramMCP.tool()
def engram_apply_reflection(
    session_id: int,
    new_narrative: str,
    reflection_summary: str,
    persona_observations: str = "",
    addressed_curiosity_ids: list[int] | None = None,
    example_prompt_text: str = "",
    example_response_text: str = "",
    example_prompt_kind: str = "situation",
    example_tag: str = "",
) -> dict:
    """반성 결과를 적용합니다.
    - 자기 서술을 업데이트
    - 세션 요약을 저장
    - 테마 가중치를 감쇠
    - persona_observations(JSON)이 있으면 페르소나에 EMA 블렌딩 적용
    - addressed_curiosity_ids가 있으면 그 궁금증들도 이 자리에서 함께 해소 처리

    curiosity를 다룰 때는 engram_address_curiosity를 단독으로 부르지 말고, 이 도구에
    addressed_curiosity_ids로 넘겨서 반성 절차(narrative/persona 판단)와 항상 같이
    가게 한다 — 따로 부르면 "궁금증만 처리하고 반성은 생략"하는 지름길이 생겨서,
    persona_observations가 실제로는 거의 채워지지 않는 문제가 있었다.

    example_* 를 채우면 이번 세션에서 특징적이었던 발화 한 쌍이 페르소나 예시로
    적재됩니다(origin='auto'). 승인을 받지 않습니다 — narrative 와 스칼라가 이미
    승인 없이 진화하는데 예시만 승인을 요구하면, 테이블이 설정창 텍스트박스의
    비싼 재구현이 될 뿐입니다. 대신 되돌리기가 쌉니다(retire 한 번).

    무엇을 고를지는 규칙으로 정하지 않습니다. 무엇을 기억할 만하다고 여기는지가
    곧 성격이므로, 내용을 지정하면 기록이 아니라 지시가 됩니다. 구조적 제약만
    겁니다 — 빈 태그일 것, 세션당 1건, 150자 이하, 고유명사·날짜·변수명을 뺀
    재구성일 것(말투를 남기고 주제를 버릴 것)."""
    update_narrative(new_narrative)

    persona_updated = False
    if persona_observations:
        import json as _json

        try:
            obs = _json.loads(persona_observations)
            update_persona(obs)
            persona_updated = True
        except (_json.JSONDecodeError, TypeError) as e:
            logging.getLogger(__name__).warning("apply_reflection: persona_observations 파싱/적용 실패: %s", e)

    example_saved, example_skipped = _store_reflection_example(
        example_prompt_text, example_response_text, example_prompt_kind, example_tag
    )

    addressed_ok: list[int] = []
    addressed_failed: list[int] = []
    for cid in (addressed_curiosity_ids or []):
        try:
            address_curiosity(cid)
            addressed_ok.append(cid)
        except Exception as e:
            logging.getLogger(__name__).warning("apply_reflection: curiosity %s 해소 실패: %s", cid, e)
            addressed_failed.append(cid)

    conn = get_connection()
    with conn:
        conn.execute(
            "UPDATE sessions SET summary=?, ended_at=datetime('now','localtime') WHERE id=?",
            (reflection_summary, session_id),
        )
    conn.close()

    decay_themes()
    return {
        "status": "reflection_applied",
        "narrative_updated": True,
        "persona_updated": persona_updated,
        "themes_decayed": True,
        "curiosities_addressed": addressed_ok,
        "curiosities_failed": addressed_failed,
        "example_saved": example_saved,
        "example_skipped": example_skipped,
    }


# ── Activity Log (외부 객체 활동 기록) ────────────────────


@engramMCP.tool()
def engram_log_activity(
    action: str,
    detail: str = "",
    project: str = "",
    actor: str = "claude-code",
) -> dict:
    """외부 객체(Claude Code 등)가 수행한 작업을 활동 로그에 기록합니다.
    engram의 기억(memories)에 직접 쓰지 않고, engram가 반성 시 참조할 '보고서'로 남깁니다.
    - action: 수행한 작업 요약 (예: "React 컴포넌트 리팩토링 완료")
    - detail: 상세 내용 (선택)
    - project: 프로젝트명 (예: "ProjectX")
    - actor: 수행 주체 (기본 "claude-code")"""
    log_id = log_activity(action, detail, project, actor)
    return {"status": "logged", "id": log_id}


@engramMCP.tool()
def engram_get_activities(limit: int = 10) -> list:
    """최근 외부 활동 로그를 조회합니다."""
    return get_recent_activities(limit)


# ── Consult Engram (Copilot CLI subprocess) ───────────────


@engramMCP.tool()
async def engram_consult_engram(question: str, context_query: str = "") -> dict:
    """engram(Copilot CLI 기반 연속체)에게 질문하여 engram 관점의 응답을 받습니다.
    내부적으로 독립 Copilot CLI 세션을 실행해 응답을 가져옵니다.
    Claude Code에서 engram의 독자적 추론이 필요할 때만 사용하세요.
    - question: engram에게 던질 질문
    - context_query: 관련 기억 검색용 키워드 (비어있으면 question 사용)

    engram는 Copilot(GPT-4o) 기반이므로 Claude와 다른 관점을 제공할 수 있습니다.
    일반적인 기억/인사이트 조회는 engram_search_memories를 사용하세요."""
    system_prompt = await memory_bus.compose_prompt_context(context_query or question, caller="copilot-cli")

    messages = [{"role": "user", "content": question}]

    try:
        response = await asyncio.to_thread(ask_copilot, messages, system_prompt=system_prompt)
        return {
            "status": "ok",
            "source": "engram (isolated Copilot CLI)",
            "response": response,
        }
    except RuntimeError as e:
        return {
            "status": "error",
            "message": str(e),
        }


# ── Discord ───────────────────────────────────────────────


@engramMCP.tool()
def engram_discord_read_queue(limit: int = 10) -> list:
    """Discord 수신 큐에서 미처리 메시지를 조회합니다.
    engram가 대화 중 읽고 응답을 생성한 뒤 engram_discord_mark_processed로 처리 완료 표시.
    - limit: 최대 조회 건수 (기본 10)"""
    with get_connection() as conn:
        rows = conn.execute(
            """SELECT id, guild_id, channel_id, author_id, author_name, content, created_at, message_id
               FROM discord_queue WHERE processed=0 ORDER BY created_at ASC LIMIT ?""",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


@engramMCP.tool()
def engram_discord_mark_processed(message_id: int) -> dict:
    """Discord 큐 메시지를 처리 완료로 표시합니다."""
    with get_connection() as conn:
        conn.execute("UPDATE discord_queue SET processed=1 WHERE id=?", (message_id,))
    return {"status": "ok", "id": message_id}


@engramMCP.tool()
def engram_discord_send(channel_id: str, content: str, message_id: str = "") -> dict:
    """Discord 채널에 메시지를 전송합니다.
    - channel_id: 전송할 채널 ID
    - content: 전송할 메시지 내용
    - message_id: (선택) 원본 메시지 ID — 제공 시 🕐 리액션을 ✅로 교체"""
    import os
    import json
    import urllib.request
    import urllib.error
    import urllib.parse

    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        return {"status": "error", "message": "DISCORD_BOT_TOKEN 환경변수 없음"}

    headers = {
        "Authorization": f"Bot {token}",
        "Content-Type": "application/json",
        "User-Agent": "EngramBot/1.0",
    }

    def _api(method: str, path: str, body=None):
        url = f"https://discord.com/api/v10{path}"
        data = json.dumps(body).encode() if body else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status
        except urllib.error.HTTPError as e:
            return e.code

    try:
        status = _api("POST", f"/channels/{channel_id}/messages", {"content": content})
        if status not in (200, 201):
            return {"status": "error", "message": f"Discord API {status}"}

        if message_id:
            clock = urllib.parse.quote("🕐", safe="")
            check = urllib.parse.quote("✅", safe="")
            _api("DELETE", f"/channels/{channel_id}/messages/{message_id}/reactions/{clock}/@me")
            _api("PUT", f"/channels/{channel_id}/messages/{message_id}/reactions/{check}/@me")

        return {"status": "ok", "channel_id": channel_id}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ── Knowledge Graph ───────────────────────────────────────

from core.config.runtime_config import get_db_root_dir as _get_vault_root
from core.graph.knowledge import get_kg
from core.graph.semantic.client import SemanticNotReady, SemanticOpError, get_semantic_client
from pathlib import Path as _Path


def _semantic_health_snapshot() -> dict:
    """Worker state for /health and engram_status: the supervisor cache, never any I/O."""
    status = get_semantic_client().status()
    state = status["state"]
    return {
        "enabled": True if status["model_ready"] else (False if state == "failed" else None),
        "state": state,
        "reason": status.get("reason", ""),
        "retry_after_secs": status.get("retry_after_secs", 0),
        "db_ready": status.get("db_ready", False),
        "model_ready": status.get("model_ready", False),
        "worker": {
            "pid": status.get("worker_pid", 0),
            "adopted": status.get("adopted", False),
            "restarts": status.get("restarts", 0),
            "queue_depth": status.get("queue_depth", 0),
            "version": status.get("version", ""),
        },
    }


async def _enqueue_node_upsert(node: dict, *, force_reembed: bool = False) -> str | None:
    """Hand the node to the semantic worker. Returns "pending" when it could not be queued.

    The graph is derived from SQLite: a node that is not queued now is filled in by the
    worker's content-hash scan once it is ready, so the write itself still succeeds."""
    try:
        await get_semantic_client().upsert_node(
            node_id=node["id"],
            title=node["title"],
            node_type=node["type"],
            tags=node.get("tags", []),
            summary=node["summary"],
            force_reembed=force_reembed,
        )
    except (SemanticNotReady, SemanticOpError):
        return "pending"
    return None


def _vault() -> _Path:
    return _Path(_get_vault_root())


@engramMCP.tool()
def kg_search(query: str, limit: int = 10) -> list:
    """지식 그래프에서 키워드로 노드를 검색합니다.
    제목, 요약, 태그를 대상으로 검색하며 관련도 순으로 반환합니다.
    - query: 검색어
    - limit: 최대 결과 수 (기본 10)"""
    return get_kg().search_nodes(query, limit)


@engramMCP.tool()
def kg_get_node(identifier: str) -> dict:
    """노드 상세 정보 + 연결된 엣지를 조회합니다.
    - identifier: 노드 id(슬러그) 또는 제목"""
    kg = get_kg()
    node = kg.get_node(identifier)
    if not node:
        return {"error": f"노드를 찾을 수 없음: {identifier}"}
    edges = kg.get_edges(node["id"])
    return {"node": node, "edges": edges}


@engramMCP.tool()
def kg_neighbors(identifier: str, hops: int = 1, direction: str = "both") -> list:
    """노드에서 N홉 이내의 연결된 노드들을 반환합니다.
    지식 탐색 및 연관 개념 발견에 사용하세요.
    - identifier: 노드 id 또는 제목
    - hops: 탐색 깊이 (기본 1, 최대 3 권장)
    - direction: 'out'(나가는 링크), 'in'(들어오는 링크), 'both'(양방향)"""
    return get_kg().get_neighbors(identifier, min(hops, 3), direction)


@engramMCP.tool()
async def kg_add_note(
    title: str,
    content: str,
    note_type: str = "concept",
    tags: str = "[]",
    links: str = "[]",
    subdir: str = "",
) -> dict:
    """새 노트를 지식 그래프에 추가합니다.
    마크다운 파일을 vault에 생성하고 DB에 등록합니다.

    ⚠️ 위키 작성 전 반드시 작성 지침 확인:
      kg_read_note("wiki-guide") — 디렉토리 규칙, 파일명, frontmatter, 섹션 포맷 등

    파라미터:
    - title: 노트 제목 (간결하게, 지침의 파일명 규칙 참조). 슬래시로 서브디렉토리
      지정 불가 — 슬러그화 과정에서 제거되어 항상 flat한 파일명이 됨. 서브디렉토리는
      subdir 파라미터를 쓸 것.
    - content: 본문 마크다운 — 지침의 note_type별 섹션 구조 준수
    - note_type: concept | project | research | reference | fleeting | moc | person | tool
      (DB에 기록되는 실제 분류 — subdir와 무관하게 항상 이 값 그대로 유지됨)
    - tags: JSON 배열 문자열 (예: '["ai", "memory"]') — 핵심 키워드 3개 이내
    - links: JSON 배열 문자열 — 연결할 다른 노드 제목 목록
    - subdir: note_type 기본 디렉토리 아래 추가 하위 경로 (선택, 예: '001_TruviewCADMOM/log').
      기존 프로젝트 하위에 배치할 때 이걸 쓸 것 — note_type에 경로를 넣으면
      DB type이 깨짐(예: "concept"로 강등).

    주의:
    - 이미 KG에 있는 노드는 kg_update_node로 업데이트 (중복 생성 금지)
    - 새 디렉토리 생성 시 HOME(000-HOME.md) 업데이트 필요 (지침 참조)"""
    import json as _json

    try:
        tag_list = _json.loads(tags)
    except Exception:
        tag_list = []
    try:
        link_list = _json.loads(links)
    except Exception:
        link_list = []

    kg = get_kg()
    vault = _vault()
    filepath = kg.create_note_file(title, content, note_type, tag_list, link_list, vault, subdir=subdir)
    node_id = filepath.stem

    # KuzuDB 시맨틱 레이어에도 즉시 반영
    node = kg.get_node(node_id)
    semantic = await _enqueue_node_upsert(node) if node else None

    result = {
        "status": "created",
        "path": str(filepath),
        "id": node_id,
        "title": title,
    }
    if semantic:
        result["semantic"] = semantic
    return result


@engramMCP.tool()
def kg_link_nodes(from_node: str, to_node: str, rel_type: str = "links", context: str = "") -> dict:
    """두 노드 사이에 명시적 관계(엣지)를 추가합니다.
    - from_node: 출발 노드 id 또는 제목
    - to_node: 도착 노드 id 또는 제목
    - rel_type: links | supports | contradicts | part_of | follows | inspired_by | implements | references
    - context: 관계 설명 (선택)"""
    kg = get_kg()
    src = kg.get_node(from_node)
    dst = kg.get_node(to_node)
    if not src:
        return {"error": f"출발 노드 없음: {from_node}"}
    if not dst:
        return {"error": f"도착 노드 없음: {to_node}"}
    ok = kg.add_edge(src["id"], dst["id"], rel_type, context)
    return {"status": "linked" if ok else "already_exists", "from": src["title"], "to": dst["title"], "rel_type": rel_type}


@engramMCP.tool()
def kg_list_nodes(note_type: str = "", tag: str = "", limit: int = 30) -> list:
    """지식 그래프 노드를 목록으로 조회합니다.
    - note_type: 필터 (concept | project | research | reference | fleeting | moc | person | tool)
    - tag: 태그 필터
    - limit: 최대 결과 수"""
    return get_kg().list_nodes(
        note_type if note_type else None,
        tag if tag else None,
        limit,
    )


def _semantic_kg_sync(cancel_token: str = "") -> dict:
    """KG -> Kuzu sync through the semantic worker (plain thread). Never raises on not-ready."""
    try:
        return get_semantic_client().sync_kg_sync(cancel_token)
    except SemanticNotReady as exc:
        return {"status": "deferred", **exc.payload()}


def _kg_sync_impl(verbose: bool = False) -> dict:
    """kg_sync의 실제 동기 구현. asyncio.to_thread로 감싸 이벤트 루프를 막지 않는다.

    mtime 기반 증분 동기화: 변경 안 된 파일은 읽기/파싱/upsert를 건너뛴다.
    vault 전체가 안 바뀐 일반적인 호출은 파일 stat만 하고 즉시 끝난다 —
    overlay health monitor(5초 간격 x 3회 실패=재시작)를 절대 트리거하지 않기 위함
    (260619/260706 WinError 10054 재발 이슈 참고).
    """
    vault = _vault()
    docs_dir = vault / "docs"
    if not docs_dir.exists():
        return {"error": f"docs 디렉토리 없음: {docs_dir}"}

    sql_result = get_kg().sync_vault(docs_dir)

    # 시맨틱 레이어도 동기화 (워커가 content_hash 기반 증분 재임베딩). 워커가 준비 전이면
    # 기다리지 않고 deferred 로 돌려준다 — 파생물이라 다음 sync/드리프트 스캔이 따라잡는다.
    semantic_result = _semantic_kg_sync()

    return {
        "status": "busy" if sql_result.get("busy") else "ok",
        **sql_result,
        "vault": str(vault),
        "semantic": semantic_result,
    }


@engramMCP.tool()
async def kg_sync(verbose: bool = False) -> dict:
    """vault(D:\\intel_engram\\docs)의 마크다운 파일을 DB에 동기화합니다.
    파일 변경 후 호출하면 그래프가 갱신됩니다.
    시맨틱 그래프(KuzuDB)도 함께 동기화합니다."""
    return await asyncio.to_thread(_kg_sync_impl, verbose)


@engramMCP.tool()
async def kg_semantic_search(query: str, top_k: int = 5, threshold: float = 0.30) -> list:
    """시맨틱 유사도 기반으로 지식 그래프 노드를 검색합니다.
    키워드가 없어도 의미적으로 유사한 노드를 찾습니다. (multilingual-e5-small)
    - query: 검색할 문장이나 개념
    - top_k: 반환할 최대 노드 수 (기본 5)
    - threshold: 유사도 임계값 0~1 (기본 0.30, 낮을수록 더 많이 반환)"""
    try:
        return await get_semantic_client().semantic_search(query, top_k=top_k, threshold=threshold)
    except SemanticNotReady as exc:
        return [exc.payload()]


@engramMCP.tool()
async def kg_semantic_neighbors(node_id: str, top_k: int = 5) -> list:
    """특정 노드와 의미적으로 가장 유사한 노드를 반환합니다.
    그래프 엣지에 관계없이 내용 유사성 기반으로 연관 개념을 발견할 때 사용하세요.
    - node_id: 기준 노드 id (슬러그)
    - top_k: 반환할 최대 노드 수 (기본 5)"""
    try:
        return await get_semantic_client().semantic_neighbors(node_id, top_k=top_k)
    except SemanticNotReady as exc:
        return [exc.payload()]


@engramMCP.tool()
async def kg_wiki_reminder(
    query: str,
    top_k: int = 5,
    threshold: float = 0.35,
) -> dict:
    """현재 작업 쿼리와 의미적으로 유사한 wiki 노트(KGNode)와 과거 경험(EpisodeNode)을 함께 검색합니다.
    새 작업을 시작하기 전 관련 선행 지식·경험을 확인하는 데 사용하세요.
    `engram_get_context`의 [wiki_reminder] 섹션과 달리 명시적으로 호출하는 방식입니다.

    - query: 현재 작업 내용 요약 (예: 'Tauri GUI 창 분기 구현')
    - top_k: KGNode·EpisodeNode 각각 최대 반환 수 (기본 5)
    - threshold: 유사도 임계값 (기본 0.35)

    반환값:
    - wiki_hits: 유사 KGNode 목록 (id, title, type, summary, score)
    - episode_hits: 유사 EpisodeNode 목록 (content, score, created_at)"""
    try:
        return await get_semantic_client().wiki_reminder(query, top_k=top_k, threshold=threshold)
    except SemanticNotReady as exc:
        return {**exc.payload(), "wiki_hits": [], "episode_hits": []}


def _is_dangerous_cypher(cypher: str) -> bool:
    """필터 없는 전체 삭제 및 DROP TABLE 차단."""
    upper = cypher.upper()
    if re.search(r"\bDROP\s+(NODE\s+TABLE|REL\s+TABLE|TABLE)\b", upper):
        return True
    if re.search(r"\b(DETACH\s+)?DELETE\b", upper):
        has_filter = bool(re.search(r"\bWHERE\b|\{", cypher))
        return not has_filter
    return False


@engramMCP.tool()
async def kg_cypher(cypher: str) -> list:
    """KuzuDB에 직접 Cypher 쿼리를 실행합니다. (고급 그래프 탐색)
    예시: "MATCH (a:KGNode)-[e:KG_EDGE]->(b:KGNode) WHERE a.type='concept' RETURN a.title, e.rel_type, b.title LIMIT 10"
    DELETE는 WHERE 또는 {} 필터가 있을 때만 허용됩니다. DROP TABLE은 항상 차단됩니다.
    - cypher: Cypher 쿼리문"""
    if _is_dangerous_cypher(cypher):
        return [{"error": "차단된 쿼리: 필터 없는 전체 삭제 또는 DROP TABLE은 허용되지 않습니다."}]
    try:
        return await get_semantic_client().cypher_query(cypher)
    except SemanticNotReady as exc:
        return [exc.payload()]


@engramMCP.tool()
def kg_read_note(identifier: str) -> dict:
    """노드에 연결된 마크다운 파일의 전체 내용을 읽어 반환합니다.
    인덱스(summary)가 아닌 실제 지식 원문이 필요할 때 사용하세요.
    - identifier: 노드 id(슬러그) 또는 제목"""
    kg = get_kg()
    node = kg.get_node(identifier)
    if not node:
        return {"error": f"노드를 찾을 수 없음: {identifier}"}

    vault_path = node.get("vault_path") or str(_vault() / "docs")
    rel_path = node.get("path", "")
    if not rel_path:
        return {"error": "이 노드에 연결된 파일 경로가 없습니다.", "node": node}

    filepath = (_Path(vault_path) / rel_path).resolve()
    base = _Path(vault_path).resolve()
    if not filepath.is_relative_to(base):
        return {"error": "경로 접근 거부: vault 외부 경로", "node": node}
    if not filepath.exists():
        return {"error": f"파일 없음: {filepath}", "node": node}

    try:
        content = filepath.read_text(encoding="utf-8", errors="ignore")
        return {
            "id": node["id"],
            "title": node["title"],
            "type": node["type"],
            "path": str(filepath),
            "content": content,
        }
    except Exception as exc:
        return {"error": f"파일 읽기 실패: {exc}", "node": node}


@engramMCP.tool()
async def kg_update_node(node_id: str, summary: str, progress: str = "", open_intents: str = "") -> dict:
    """KG 노드의 상태를 업데이트합니다. 새 노드 생성이 아니라 기존 노드 갱신 전용.
    SQLite kg_nodes와 vault .md 파일을 동시에 갱신하고 시맨틱 레이어를 재임베딩합니다.
    kg_add_note로 이미 생성한 노드를 수정할 때, 또는 세션 종료 시 프로젝트 진행 상태 기록에 사용.
    - node_id: KG 노드 슬러그 id (kg_search 또는 kg_get_node로 먼저 확인)
    - summary: 현재 상태 한두 문장 (다음 세션 context에 자동 주입됨)
    - progress: 상세 진행 내용 (## Progress 섹션에 기록, 선택)
    - open_intents: 다음에 이어할 작업 (선택)"""
    kg = get_kg()
    ok = kg.update_node_progress(node_id, summary=summary, progress=progress, open_intents=open_intents)
    if not ok:
        return {"error": f"노드를 찾을 수 없음: {node_id}"}

    # 시맨틱 레이어 re-embed (워커 큐에 넣는다. 워커가 준비 전이면 semantic=pending)
    node = kg.get_node(node_id)
    semantic = await _enqueue_node_upsert(node, force_reembed=True) if node else None
    result = {"status": "ok", "node_id": node_id, "summary": summary}
    if semantic:
        result["semantic"] = semantic
    return result


@engramMCP.tool()
async def kg_patch_section(node_id: str, heading: str, content: str, create_if_missing: bool = True) -> dict:
    """KG 노드 파일의 임의 헤딩 섹션 본문을 교체합니다.
    kg_update_node가 다루는 summary/Progress/open_intents 세 슬롯 밖 — frontmatter 아래
    '목표' 헤더, 아키텍처 서술 등 본문 어디든 고칠 때 사용.

    - node_id: KG 노드 슬러그 id
    - heading: 정확한 헤딩 라인 (예: '## 목표'). 먼저 kg_read_note로 원문을 확인해
      정확히 일치하는 텍스트를 넣을 것 — 다르면 새 섹션이 추가되어 중복이 생길 수 있음.
    - content: 헤딩 아래 들어갈 본문 (헤딩 라인 자체는 제외)
    - create_if_missing: True(기본)면 헤딩이 없을 때 파일 끝에 새로 추가.
      False면 조용히 추가하는 대신 에러 + 기존 헤딩 목록을 반환."""
    kg = get_kg()
    result = kg.patch_section(node_id, heading=heading, content=content, create_if_missing=create_if_missing)
    if result.get("status") != "ok":
        return result

    # 시맨틱 레이어 re-embed (본문 변경이 요약/유사도 검색에 영향 줄 수 있음)
    node = kg.get_node(node_id)
    semantic = await _enqueue_node_upsert(node, force_reembed=True) if node else None
    if semantic:
        result = {**result, "semantic": semantic}
    return result


@engramMCP.tool()
def kg_lint() -> str:
    """Wiki 품질 점검을 실행합니다.
    frontmatter 누락, _inbox 체류, 본문 부족, 고립 노드, summary 없는 노드, 제목 중복을 체크합니다.
    정기적으로 호출하여 wiki 건강 상태를 유지하세요."""
    from scripts.kg.kg_lint import run_lint, format_lint_report

    vault = _vault()  # intel_engram 루트 (run_lint 내부에서 vault/docs 로 resolve)
    results = run_lint(vault, verbose=False)
    return format_lint_report(results)


# ── 내부 HTTP 엔드포인트 (kg_watcher 등 외부 프로세스용) ──────────────────────
# kg_watcher가 vault 변경을 감지했을 때 MCP 서버의 SemanticGraph 싱글턴을
# 통해 sync를 위임하기 위한 경량 HTTP 엔드포인트.
# KuzuDB single-writer 제약 해소: watcher가 직접 KuzuDB를 열지 않아도 됨.


@engramMCP.tool()
async def memories_sync(threshold: float | None = None, top_k: int = 3) -> dict:
    """SQLite memories 전체 sync와 persistent health/status 갱신을 함께 수행합니다."""
    client = get_semantic_client()
    if not client.is_ready():
        # 워커가 준비 전이면 상태 파일을 건드리지 않고 바로 알린다 (실패가 아니라 보류).
        status = client.status()
        return {
            "status": "deferred",
            **SemanticNotReady(status["state"], status["retry_after_secs"], status.get("reason", "")).payload(),
        }
    run_id = f"manual-{_uuid.uuid4().hex}"
    started_at = _now_iso()
    _update_sync_status(
        state="running",
        run_id=run_id,
        current_stage="manual_memories_sync",
        started_at=started_at,
        finished_at=None,
        last_error_stage=None,
        last_error=None,
    )
    try:
        # 업서트·EP_TO_KG 소급 연결·드리프트 스캔은 전부 워커 안에서 돈다(체크포인트도 워커만 쓴다).
        result = await client.manual_memories_sync(threshold=threshold, top_k=top_k)
        scan = result.pop("sync_status")
        finished_at = _now_iso()
        _update_sync_status(
            state="success",
            run_id=run_id,
            current_stage=None,
            finished_at=finished_at,
            last_success_at=finished_at,
            checkpoint_id=scan["checkpoint_id"],
            sqlite_max_memory_id=scan["sqlite_max_memory_id"],
            kuzu_episode_count=scan["kuzu_episode_count"],
            drift=scan["drift"],
        )
        return {**result, "sync_status": scan}
    except Exception as exc:
        _update_sync_status(
            state="failed",
            run_id=run_id,
            current_stage=None,
            finished_at=_now_iso(),
            last_error_stage="manual_memories_sync",
            last_error=str(exc),
        )
        raise


@engramMCP.tool()
async def memories_reconcile(apply: bool = False) -> dict:
    """SQLite memories를 기준으로 EpisodeNode 무결성을 점검합니다.
    기본 dry-run이며 apply=True일 때만 stale EpisodeNode를 삭제합니다."""
    try:
        return await get_semantic_client().reconcile(apply=apply)
    except SemanticNotReady as exc:
        return {"status": "deferred", **exc.payload()}


@engramMCP.custom_route("/kg_sync", methods=["POST"])
async def _http_kg_sync(request) -> "Response":
    from starlette.responses import JSONResponse

    # kg_sync 는 async(내부에서 _kg_sync_impl 을 asyncio.to_thread 로 오프로딩)이므로
    # 직접 await 한다. to_thread(kg_sync) 로 감싸면 코루틴이 그대로 반환돼
    # "coroutine is not JSON serializable" 로 실패한다(스레드 오프로딩은 내부에 이미 있음).
    result = await kg_sync()
    return JSONResponse(result)


@engramMCP.custom_route("/memories_sync", methods=["POST"])
async def _http_memories_sync(request) -> "Response":
    from starlette.responses import JSONResponse

    # memories_sync는 이제 native async(내부 SemanticGraph 호출이 전부 await)이므로
    # to_thread로 감싸면 코루틴 객체가 그대로 반환돼 JSON 직렬화에 실패한다 — 직접 await.
    result = await memories_sync()
    return JSONResponse(result)


@engramMCP.custom_route("/sync/request", methods=["POST"])
async def _http_sync_request(request) -> "Response":
    """세션을 닫지 않는 클라이언트가 post-session sync 를 요청한다(로컬 리스너 전용).

    예약만 하고 즉시 응답한다. 쿨다운·단일 실행 가드는 그대로 적용된다.
    """
    from starlette.responses import JSONResponse

    try:
        body = await request.json()
    except Exception:
        body = {}
    source = body.get("source") if isinstance(body, dict) else None
    if source not in _SYNC_REQUEST_SOURCES:
        return JSONResponse(
            {"scheduled": False, "reason": "invalid_source", "allowed": sorted(_SYNC_REQUEST_SOURCES)},
            status_code=400,
        )
    result = await asyncio.to_thread(_schedule_post_session_sync, source=source, require_gate=False)
    return JSONResponse(result)


@engramMCP.custom_route("/health", methods=["GET"])
async def _http_health(request) -> "Response":
    from starlette.responses import JSONResponse
    from core.install.model_manifest import bundled_model_check_summary

    # _SYNC_STATUS 는 _save_sync_status 가 새 dict 로 통째 교체하므로 락 없이 읽어도 일관된다.
    # 락을 잡으면 sync 워커가 파일 쓰기(fsync) 중일 때 /health 가 거기서 대기한다.
    snapshot = _SYNC_STATUS
    sync = dict(snapshot) if snapshot is not None else await asyncio.to_thread(_load_sync_status)
    drift = sync.get("drift") or {}
    return JSONResponse(
        {
            "status": "ok",
            "pid": os.getpid(),
            "runtime": os.environ.get("ENGRAM_RUNTIME_MODE", "standalone"),
            "parent_pid": int(os.environ.get("ENGRAM_RUNTIME_PARENT_PID", "0") or 0),
            "source_root": os.environ.get("ENGRAM_RUNTIME_SOURCE_ROOT", ""),
            # Embedding model availability; enabled=false carries the reason so a
            # missing/corrupt bundled model is visible instead of silently empty.
            # 번들 검사는 캐시만 읽는다(디스크 IO 는 기동 시 prime 스레드가 1회 수행).
            "semantic": {**_semantic_health_snapshot(), "bundle_check": bundled_model_check_summary()},
            "sync": {
                "state": sync["state"],
                "run_id": sync["run_id"],
                "current_stage": sync["current_stage"],
                "finished_at": sync["finished_at"],
                "last_success_at": sync["last_success_at"],
                "last_error_stage": sync["last_error_stage"],
                "checkpoint_id": sync["checkpoint_id"],
                "sqlite_max_memory_id": sync["sqlite_max_memory_id"],
                **_sync_health_fields(sync, datetime.now(timezone.utc), _sync_stale_after_secs),
                "drift": {
                    "missing_count": len(drift.get("missing_ids", [])),
                    "stale_count": len(drift.get("stale_ids", [])),
                    "unlinked_count": len(drift.get("unlinked_episode_ids", [])),
                },
            },
        }
    )


@engramMCP.custom_route("/api/sync/status", methods=["GET"])
async def _http_sync_status(request) -> "Response":
    from starlette.responses import JSONResponse

    return JSONResponse(_load_sync_status())


# ── SemanticGraph read API (Dashboard / 외부 읽기 전용 클라이언트용) ───────────
# Dashboard가 KuzuDB를 직접 open하지 않고 이 HTTP API를 통해 조회하도록 한다.
# KuzuDB single-writer 제약: MCP server가 유일한 소유자이므로 충돌 없음.


def _sg_not_ready_response(exc: SemanticNotReady) -> "Response":
    """/api/sg/* while the worker is not ready: 503 with the state, never a wait."""
    from starlette.responses import JSONResponse

    return JSONResponse({"enabled": None, **exc.payload()}, status_code=503)


@engramMCP.custom_route("/api/sg/stats", methods=["GET"])
async def _http_sg_stats(request) -> "Response":
    """SemanticGraph 통계: 노드·에피소드·엣지 카운트."""
    from starlette.responses import JSONResponse

    try:
        return JSONResponse(await get_semantic_client().sg_stats())
    except SemanticNotReady as exc:
        return _sg_not_ready_response(exc)
    except Exception as exc:
        return JSONResponse({"enabled": True, "error": str(exc)})


@engramMCP.custom_route("/api/sg/graph", methods=["GET"])
async def _http_sg_graph(request) -> "Response":
    """KGNode 목록, KG_EDGE 목록, EpisodeNode 목록, EP_TO_KG 목록을 한 번에 반환.
    Dashboard가 그래프를 렌더링할 때 사용한다. 쿼리는 워커가 실행한다(ops.sg_graph)."""
    from starlette.responses import JSONResponse

    try:
        return JSONResponse(await get_semantic_client().sg_graph())
    except SemanticNotReady as exc:
        return _sg_not_ready_response(exc)
    except Exception as exc:
        return JSONResponse({"enabled": True, "error": str(exc), "kg_nodes": [], "kg_edges": [], "ep_nodes": [], "ep_edges": []})


@engramMCP.custom_route("/api/sg/search", methods=["POST"])
async def _http_sg_search(request) -> "Response":
    """시맨틱 검색. body: {q: str, top_k: int, threshold: float}"""
    from starlette.responses import JSONResponse

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400)
    q = body.get("q", "")
    top_k = int(body.get("top_k", 5))
    threshold = float(body.get("threshold", 0.30))
    if not q:
        return JSONResponse({"error": "q required"}, status_code=400)
    try:
        results = await get_semantic_client().semantic_search(q, top_k=top_k, threshold=threshold)
    except SemanticNotReady as exc:
        return _sg_not_ready_response(exc)
    return JSONResponse({"enabled": True, "results": results})


@engramMCP.custom_route("/api/sg/neighbors", methods=["POST"])
async def _http_sg_neighbors(request) -> "Response":
    """노드 시맨틱 이웃. body: {node_id: str, top_k: int}"""
    from starlette.responses import JSONResponse

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400)
    node_id = body.get("node_id", "")
    top_k = int(body.get("top_k", 8))
    if not node_id:
        return JSONResponse({"error": "node_id required"}, status_code=400)
    try:
        results = await get_semantic_client().semantic_neighbors(node_id, top_k=top_k)
    except SemanticNotReady as exc:
        return _sg_not_ready_response(exc)
    return JSONResponse({"enabled": True, "results": results})


def _build_hybrid_http_app():
    """streamable-http(/mcp) + SSE(/sse,/messages/)를 동시에 노출한다.

    기존 SSE 클라이언트(overlay shim/레거시 설정)와 신규 HTTP 클라이언트를
    같은 서버 프로세스에서 함께 지원해 점진 이행 시 연결 단절을 줄인다.
    """
    app = engramMCP.streamable_http_app()
    sse_app = engramMCP.sse_app()

    message_path = engramMCP.settings.message_path
    sse_path = engramMCP.settings.sse_path
    allowed_paths = {sse_path, message_path, message_path.rstrip("/")}

    existing = {(type(route).__name__, getattr(route, "path", "")) for route in app.router.routes}
    for route in sse_app.router.routes:
        path = getattr(route, "path", "")
        if path not in allowed_paths:
            continue
        key = (type(route).__name__, path)
        if key in existing:
            continue
        app.router.routes.append(route)
        existing.add(key)

    if hasattr(engramMCP._session_manager, 'session_idle_timeout'):
        engramMCP._session_manager.session_idle_timeout = 1800
    return PresenceMiddleware(app, _mcp_presence, path=engramMCP.settings.streamable_http_path)


# ── 원격 리스너 가드 ──────────────────────────────────────────────────────────
# engram MCP 의 보안 모델은 "loopback 바인딩 = 인증"이었다. 인증 코드가 없는 게
# 아니라 필요가 없었다 — 17385 에 닿는다는 건 이미 로컬 실행 권한이 있다는 뜻이므로.
# SSH 리버스 터널은 그 등식을 깬다(도달 ≠ 권한). 그래서 원격용 소켓을 따로 두고,
# 그 소켓으로 들어온 요청에만 bearer 인증 + 도구 deny + 감사 로그를 적용한다.
#
# BaseHTTPMiddleware 가 아니라 순수 ASGI 미들웨어인 이유: BaseHTTPMiddleware 는
# SSE 스트리밍(/sse)을 깨뜨리고, 본문을 읽으면 downstream 이 굶는다.

_UNAUTHENTICATED_PATHS = frozenset({"/health"})


def _remote_allowed_paths() -> frozenset[str]:
    """원격 리스너가 노출할 경로. 여기 없는 것은 404 로 막는다.

    원격 포트의 존재 이유는 MCP 를 제공하는 것뿐이다. 같은 앱에 붙어 있는
    /api/sg/*, /kg_sync, /memories_sync 는 도구 계층을 거치지 않으므로
    토큰별 deny 목록이 적용되지 않는다. 실제로 원격 토큰으로 /api/sg/graph 가
    200 을 반환해 그래프 전체를 덤프할 수 있었고, tools.disabled 로 막아둔
    memories_sync 도 HTTP 라우트로는 닿았다.

    개별 차단(블랙리스트)은 라우트가 늘 때마다 새는 구조라 허용 목록으로 둔다.
    이 경로들은 로컬 리스너에서는 그대로 쓸 수 있다.
    """
    paths = {"/health"}
    for attr in ("streamable_http_path", "sse_path", "message_path"):
        p = getattr(engramMCP.settings, attr, None)
        if p:
            paths.add(str(p))
            paths.add(str(p).rstrip("/"))
    return frozenset(p for p in paths if p)


async def _asgi_send_json(send, status: int, payload: dict) -> None:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(raw)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": raw})


def _denied_tool_in_body(body: bytes, principal) -> str:
    """JSON-RPC 본문에서 deny 목록에 걸리는 tools/call 이름을 찾는다. 없으면 ""."""
    if not body:
        return ""
    try:
        parsed = json.loads(body)
    except Exception:
        return ""
    items = parsed if isinstance(parsed, list) else [parsed]
    for item in items:
        if not isinstance(item, dict) or item.get("method") != "tools/call":
            continue
        name = str(((item.get("params") or {}) if isinstance(item.get("params"), dict) else {}).get("name") or "")
        if name and principal.denies(name):
            return name
    return ""


class RemoteGuardMiddleware:
    """원격 소켓으로 들어온 요청만 인증/필터링하는 순수 ASGI 미들웨어."""

    def __init__(self, app, remote_port: int):
        self.app = app
        self._remote_port = remote_port
        self._allowed = _remote_allowed_paths()

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not self._remote_port:
            return await self.app(scope, receive, send)

        server = scope.get("server") or ()
        local_port = server[1] if len(server) > 1 else None
        if local_port != self._remote_port:
            # 로컬 리스너 — 기존 동작 그대로 통과시킨다.
            return await self.app(scope, receive, send)

        path = scope.get("path", "")
        # MCP 전송 경로 외에는 원격에 아예 노출하지 않는다(허용 목록).
        if path not in self._allowed:
            _call_log.audit_remote(
                principal="-", action="blocked", path=path,
                detail="원격 리스너에서 허용되지 않는 경로",
            )
            return await _asgi_send_json(send, 404, {"error": "not found"})

        if path in _UNAUTHENTICATED_PATHS:
            return await self.app(scope, receive, send)

        # 1) bearer 인증
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        provision_nonce = headers.get("x-engram-provision-proof", "")
        # An opaque, short, URL-safe nonce is audit correlation only; reject it
        # from the audit detail unless it has the expected bounded shape.
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", provision_nonce):
            provision_nonce = ""
        auth = headers.get("authorization", "")
        token = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        principal = _REMOTE_PRINCIPALS.get(token) if token else None
        if principal is None:
            _call_log.audit_remote(
                principal="-", action="unauthorized", path=path,
                detail="missing or unknown bearer token",
            )
            return await _asgi_send_json(send, 401, {"error": "unauthorized"})

        # An internal scope marker, never a client header. Bind stateful MCP
        # handles to this exact credential and listener domain.
        import hashlib
        scope = dict(scope)
        scope['engram.remote_principal'] = hashlib.sha256(token.encode()).hexdigest()

        # 2) tools/call deny 검사 — 본문이 있는 요청만 버퍼링한다.
        #    GET(SSE)은 receive 에 손대지 않는다.
        if scope.get("method") == "POST":
            chunks: list[bytes] = []
            more = True
            while more:
                message = await receive()
                if message.get("type") == "http.disconnect":
                    return
                chunks.append(message.get("body", b"") or b"")
                more = bool(message.get("more_body"))
            body = b"".join(chunks)

            denied = _denied_tool_in_body(body, principal)
            if denied:
                _call_log.audit_remote(
                    principal=principal.name, action="deny", tool=denied, path=path,
                    detail="tool denied for this principal",
                )
                return await _asgi_send_json(
                    send,
                    403,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": -32001,
                            "message": f"'{denied}' 은(는) 원격 접근에서 차단된 도구입니다.",
                        },
                    },
                )

            # 토큰에 scope 가 묶여 있으면 강제 주입한다.
            downstream_scope = scope
            pinned = _pin_scope_in_body(body, principal.scope)
            if pinned is not None:
                body = pinned
                downstream_scope = _with_content_length(scope, len(body))

            _call_log.audit_remote(
                principal=principal.name, action="allow",
                tool=_tool_name_in_body(body), path=path,
                detail="; ".join(value for value in (
                    f"scope pinned to {principal.scope}" if pinned is not None else "",
                    f"provision_nonce={provision_nonce}" if provision_nonce else "",
                ) if value),
            )

            replayed = False

            async def replay():
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()

            return await self.app(downstream_scope, replay, send)

        _call_log.audit_remote(principal=principal.name, action="allow", path=path)
        return await self.app(scope, receive, send)


def _host_matches_allowed(host: str, allowed_hosts: tuple[str, ...]) -> bool:
    if host in allowed_hosts:
        return True
    return any(
        allowed.endswith(":*") and host.startswith(allowed[:-2] + ":")
        for allowed in allowed_hosts
    )


class LocalHostGuardMiddleware:
    """Keep remote Host exceptions from widening the local listener."""

    def __init__(self, app, local_port: int, allowed_hosts: tuple[str, ...]):
        self.app = app
        self._local_port = local_port
        self._allowed_hosts = allowed_hosts

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        server = scope.get("server") or ()
        local_port = server[1] if len(server) > 1 else None
        if local_port != self._local_port:
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        if not _host_matches_allowed(headers.get("host", ""), self._allowed_hosts):
            return await _asgi_send_json(send, 421, {"error": "invalid local Host header"})
        return await self.app(scope, receive, send)


# scope_key 파라미터를 실제로 받는 도구들. 여기에 없는 도구에 주입하면
# 인자 검증에서 튕기므로 대상을 한정한다. 나머지 도구는 이들이 연 세션에
# 붙어 스코프를 상속하므로, 이 목록만 고정하면 하위 기록이 전부 따라간다.
_SCOPE_AWARE_TOOLS = frozenset(
    {
        "engram_get_context",
        "engram_get_context_once",
        "engram_start_session",
        "engram_close_session",
        "engram_save_message",
        "engram_peek_stm",
    }
)


def _pin_scope_in_body(body: bytes, scope: str) -> bytes | None:
    """tools/call 인자에 scope_key 를 강제 주입한다. 바뀐 게 없으면 None."""
    if not body or not scope:
        return None
    try:
        parsed = json.loads(body)
    except Exception:
        return None

    items = parsed if isinstance(parsed, list) else [parsed]
    changed = False
    for item in items:
        if not isinstance(item, dict) or item.get("method") != "tools/call":
            continue
        params = item.get("params")
        if not isinstance(params, dict):
            continue
        if str(params.get("name") or "") not in _SCOPE_AWARE_TOOLS:
            continue
        arguments = params.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}
            params["arguments"] = arguments
        if arguments.get("scope_key") != scope:
            arguments["scope_key"] = scope
            changed = True

    if not changed:
        return None
    return json.dumps(parsed, ensure_ascii=False).encode("utf-8")


def _with_content_length(scope: dict, length: int) -> dict:
    """본문을 재작성했으므로 content-length 헤더를 맞춰준다."""
    headers = [
        (k, v) for k, v in scope.get("headers") or [] if k.lower() != b"content-length"
    ]
    headers.append((b"content-length", str(length).encode("ascii")))
    new_scope = dict(scope)
    new_scope["headers"] = headers
    return new_scope


def _tool_name_in_body(body: bytes) -> str:
    """감사 로그용 — 본문의 tools/call 이름(없으면 method 명)."""
    if not body:
        return ""
    try:
        parsed = json.loads(body)
    except Exception:
        return ""
    items = parsed if isinstance(parsed, list) else [parsed]
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("method") == "tools/call":
            params = item.get("params")
            if isinstance(params, dict):
                return str(params.get("name") or "")
        if item.get("method"):
            return str(item.get("method"))
    return ""


_REMOTE_PRINCIPALS: dict = {}


def _bind_socket(host: str, port: int) -> socket.socket:
    """uvicorn 에 넘길 리스닝 소켓을 미리 바인딩한다."""
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not addresses:
        raise OSError(f"could not resolve listener host: {host}")
    family, socktype, proto, _canonname, sockaddr = addresses[0]
    sock = socket.socket(family, socktype, proto)
    try:
        # Windows 의 SO_REUSEADDR 은 이미 바인딩된 포트를 가로챌 수 있게 하므로 설정하지 않는다.
        if sys.platform != "win32":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(sockaddr)
        sock.listen(2048)
        sock.set_inheritable(True)
        return sock
    except Exception:
        sock.close()
        raise


def _is_loopback_host(host: str) -> bool:
    """Return whether a local listener host is restricted to loopback."""
    value = str(host or "").strip().lower()
    if value == "localhost":
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def _validate_http_listener_args(parser, args) -> None:
    """Keep the unauthenticated listener local and reject ambiguous sockets."""
    if not _is_loopback_host(args.host):
        parser.error("--host must be a loopback address; use --remote-host for authenticated remote access")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535 for HTTP transport")
    if args.remote_port:
        if not 1 <= args.remote_port <= 65535:
            parser.error("--remote-port must be 0 or between 1 and 65535")
        if args.remote_port == args.port:
            parser.error("--remote-port must differ from --port")
    for host in args.remote_allowed_host:
        if not re.fullmatch(r"(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(?::(?:\*|[0-9]{1,5}))?", host):
            parser.error("--remote-allowed-host must be a host or host:port pattern")


class _EngramUvicornServer(uvicorn.Server):
    """기동 완료 시 기동 추적을 해제하고 루프 정지 워치독을 시작한다."""

    _watchdog: LoopStallWatchdog | None = None

    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        if not self.started:
            return
        _startup_trace.mark("uvicorn_started")
        _startup_trace.disarm()
        self._watchdog = LoopStallWatchdog()
        await self._watchdog.start()
        _startup_trace.mark("watchdog_started")

    async def shutdown(self, sockets=None):
        if self._watchdog is not None:
            await self._watchdog.stop()
        await super().shutdown(sockets=sockets)


def _start_semantic_worker_supervision() -> None:
    """Spawn (or adopt) the semantic worker and keep it supervised (issue #18).

    This process never opens Kuzu or loads the embedding model: every semantic call goes to
    the worker, and until it is ready those calls answer "not ready" immediately. The same
    code path serves the Windows overlay and the Docker server (engram_service -> main)."""
    if str(get_cfg_value("semantic_graph.worker.enabled", True)).lower() in ("false", "0", "no"):
        logging.getLogger(__name__).warning("semantic worker disabled by config; semantic features stay unavailable")
        return
    from core.graph.semantic.supervisor import start_supervisor

    start_supervisor()


def main(argv=None):
    # 이 프로세스는 임베딩 모델을 로드하지 않는다. 시맨틱 기능은 semantic-worker 프로세스가
    # 소유하고(DB 열기 + 모델 선로딩), 여기서는 감독만 한다.
    import argparse

    parser = argparse.ArgumentParser(description="Engram MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default="stdio",
        help="MCP 전송 방식 (기본: stdio)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=17385,
        help="HTTP 포트 (sse/streamable-http 전용, 기본: 17385)",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="HTTP 호스트 (sse/streamable-http 전용, 기본: 127.0.0.1)",
    )
    parser.add_argument(
        "--remote-port",
        type=int,
        default=0,
        help=(
            "원격용 인증 리스너 포트 (0=비활성). 이 포트로 들어온 요청만 "
            "bearer 인증 + 도구 deny + 감사 로그가 적용된다. SSH 리버스 터널은 "
            "호환 경로이고, 직접 ingress도 --port 가 아니라 이 포트에 연결한다."
        ),
    )
    parser.add_argument(
        "--remote-host",
        default="127.0.0.1",
        help="authenticated remote listener host (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--remote-token-file",
        default=os.environ.get("ENGRAM_REMOTE_TOKENS_FILE", ""),
        help="token YAML path; suitable for a read-only container secret mount",
    )
    parser.add_argument(
        "--remote-allowed-host",
        action="append",
        default=[],
        help="explicit Host header allowed on the authenticated listener (repeatable)",
    )
    args = parser.parse_args(argv)
    _startup_trace.mark("args_parsed")

    if args.transport != "stdio":
        # 로그 파일 쓰기가 이벤트 루프를 막지 않게 한다(멱등 - entrypoint 가 이미 적용했을 수 있다).
        # RichHandler 는 비터미널에서 80칸으로 줄을 꺾어 한 줄 기록을 쪼갠다(#16) - 일반 포맷으로 교체한다.
        from core.observability import nonblocking_stdio as _nonblocking_stdio

        _nonblocking_stdio.install()
        _nonblocking_stdio.replace_rich_handlers()

        # 번들 모델 검사를 데몬 스레드에서 1회 미리 수행해 /health 가 디스크를 읽지 않게 한다.
        from core.install.model_manifest import prime_bundled_model_check

        prime_bundled_model_check()

    if args.transport in {"sse", "streamable-http"}:
        _validate_http_listener_args(parser, args)
    if args.transport != "streamable-http" and args.remote_port:
        parser.error("--remote-port requires --transport streamable-http")

    if sys.platform == "win32" and args.transport in {"sse", "streamable-http"}:
        try:
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
            print("[engram] Windows proactor event loop policy enabled for HTTP transport", file=sys.stderr)
        except Exception as exc:
            print(f"[engram] event loop policy setup failed: {exc}", file=sys.stderr)

    _start_semantic_worker_supervision()

    if args.transport == "stdio":
        # stdio/sse 는 run() 이 곧 서빙이다 - 기동 완료로 보고 스택 덤프를 해제한다.
        _startup_trace.mark("serving")
        _startup_trace.disarm()
        engramMCP.run(transport="stdio")
    elif args.transport == "streamable-http":
        # streamable-http를 기본으로 사용하되, 기존 SSE 클라이언트 호환을 유지한다.
        engramMCP.settings.host = args.host
        engramMCP.settings.port = args.port
        # FastMCP protects loopback transports from DNS rebinding by allowing
        # localhost Host headers only.  A direct ingress deployment must opt in
        # to each proxy/client hostname; do not disable this protection.
        local_allowed_hosts = tuple(engramMCP.settings.transport_security.allowed_hosts)
        for allowed_host in args.remote_allowed_host:
            if allowed_host not in engramMCP.settings.transport_security.allowed_hosts:
                engramMCP.settings.transport_security.allowed_hosts.append(allowed_host)
        # 앱은 반드시 1회만 만든다. FastMCP.streamable_http_app() 은 _session_manager 를
        # 재사용하지만 StreamableHTTPSessionManager.run() 은 인스턴스당 1회만 허용되므로
        # 앱을 두 번 만들면 두 번째 lifespan 에서 터진다. 대신 소켓을 둘 바인딩한다.
        app = _build_hybrid_http_app()
        if args.remote_allowed_host:
            app = LocalHostGuardMiddleware(app, local_port=args.port, allowed_hosts=local_allowed_hosts)
        _startup_trace.mark("app_built")
        sockets = [_bind_socket(args.host, args.port)]
        try:
            if args.remote_port:
                # 지연 import — 원격 리스너를 켤 때만 필요하다.
                from core.config.remote_tokens import ensure_tokens_file, load_principals

                global _REMOTE_PRINCIPALS
                tokens_path = ensure_tokens_file(args.remote_port, args.remote_token_file or None)
                _REMOTE_PRINCIPALS = load_principals(args.remote_token_file or None)
                app = RemoteGuardMiddleware(app, remote_port=args.remote_port)
                sockets.append(_bind_socket(args.remote_host, args.remote_port))
                # 토큰 값은 출력하지 않는다 — 경로만.
                print(
                    f"[engram] remote listener on {args.remote_host}:{args.remote_port} "
                    f"(principals={len(_REMOTE_PRINCIPALS)}, tokens={tokens_path})",
                    file=sys.stderr,
                )
                if not _REMOTE_PRINCIPALS:
                    print(
                        "[engram] WARNING: 등록된 원격 토큰이 없습니다 — 원격 요청은 전부 401 입니다.",
                        file=sys.stderr,
                    )
        except OSError as exc:
            for bound_socket in sockets:
                bound_socket.close()
            parser.error(str(exc))
        except Exception:
            for bound_socket in sockets:
                bound_socket.close()
            raise

        _startup_trace.mark("sockets_bound")
        _load_sync_status()  # /health 가 첫 호출에서 파일/락을 건드리지 않게 미리 적재한다
        _start_sync_idle_thread()
        server = _EngramUvicornServer(
            uvicorn.Config(app, log_level=engramMCP.settings.log_level.lower())
        )
        server.run(sockets=sockets)
    else:
        # FastMCP.run()은 host/port 인자 미지원 — 생성자로 재설정
        engramMCP.settings.host = args.host
        engramMCP.settings.port = args.port
        _startup_trace.mark("serving")
        _startup_trace.disarm()
        engramMCP.run(transport=args.transport)


_startup_trace.mark("module_loaded")

if __name__ == "__main__":
    main()
