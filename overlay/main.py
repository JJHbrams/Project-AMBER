"""오버레이 진입점 — 트레이 아이콘 + 전역 단축키 (Alt+F12) + 캐릭터 창."""

import ctypes
from copy import deepcopy
import json
import logging
import os
import queue
import socket
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
from pathlib import Path

import keyboard
import pystray
from PIL import Image

from .character import CharacterOverlay
from .event_api import OverlayEventPublisher
from .chat_window import ChatTerminal, logical_rect_to_physical
from .config import (
    get_bubble_cfg,
    get_bubble_session_id,
    get_bubble_title_metadata,
    set_bubble_title_metadata,
    claim_bubble_title_owner,
    get_chat_mode,
    get_cli_provider,
    get_cli_model,
    get_flip_horizontal,
    get_ollama_model,
    get_overlay_state,
    get_permission_level,
    get_workdir,
    load_cfg,
    resolve_path,
    update_overlay_state,
    set_bubble_session_id,
    set_cli_provider,
    set_cli_model,
    set_ollama_model,
)
from .settings_window import open_settings
from .cli_capabilities import models as provider_models
from .remote_tunnel import TunnelManager
from .stm_server import STMServer
from .session_registry import SessionStateRegistry
from .session_selection import SessionSelection
from .session_stack import SessionStackWidget
from .bubble.state import BubbleStateController
from .bubble.bubble_manager import BubbleManager
from .bubble.history_panel import HistoryPanel
from .bubble.initiative import InitiativeEngine, default_sources, make_persona_phraser
from .bubble.input_bar import InputBar
from .bubble.session import BubbleSessionManager
from .bubble.stm_bridge import StmBridge
from core.integrations.engram_bootstrap import (
    bubble_bootstrap_prompt,
    is_auto_inject_enabled,
    is_policy_guidance_enabled,
    sync_claude_pretool_hook,
    sync_codex_pretool_hook,
    sync_copilot_pretool_hook,
    sync_antigravity_mcp_config,
    sync_antigravity_pretool_hook,
    sync_sessionstart_hook,
)
from core.integrations.policy_guidance_state import sync_policy_guidance_disabled_marker
from core.integrations.remote_provision import refresh_host_on_tunnel_up
from core.memory.scope import CONTINUUM_SCOPE

# Claude 모델 alias — 이 외 이름은 Ollama 로컬 모델로 간주
_CLAUDE_MODEL_ALIASES = {
    "default",
    "best",
    "sonnet",
    "opus",
    "haiku",
    "opusplan",
    "sonnet[1m]",
    "opus[1m]",
}


def _is_ollama_routing_model(model: str) -> bool:
    m = model.lower().strip()
    return bool(m) and m not in _CLAUDE_MODEL_ALIASES and not m.startswith("claude-")


# ── Ollama 모델 캐시 (백그라운드 로드) ──────────────────────────
# Renderer input arrives on a socket thread and must be replayed on Tk's loop.
# Draining is a queue poll costing microseconds, so the interval is chosen for
# perceived responsiveness rather than cost: 50ms added up to a visible lag on
# every external click and drag.
_RENDERER_DRAIN_MS = 10
# How often the host re-checks which application actually owns the foreground.
_FOREGROUND_POLL_MS = 250
# Mouse-button sampling. A click holds the button for tens of milliseconds, so
# the leading edge has to be sampled well inside that to be seen at all.
_POINTER_WATCH_MS = 25
# A renderer pointer action counts as "the overlay is in front" for this long,
# because the external window belongs to another process whose HWND the host
# deliberately never learns.
_RENDERER_FOCUS_GRACE_SEC = 0.4

_ollama_model_cache: list[str] = []
_ollama_cache_lock = threading.Lock()
_ollama_cache_ready = False


def _load_ollama_models() -> None:
    global _ollama_model_cache, _ollama_cache_ready
    try:
        cfg = load_cfg()
        cli_cfg = cfg.get("cli", {}) if isinstance(cfg, dict) else {}
        base_url = str(cli_cfg.get("ollama_base_url") or "http://localhost:11434").rstrip("/")
        req = urllib.request.Request(f"{base_url}/api/tags")
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read())
        models = [m["name"] for m in data.get("models", [])]
        with _ollama_cache_lock:
            _ollama_model_cache = models
            _ollama_cache_ready = True
    except Exception:
        with _ollama_cache_lock:
            _ollama_cache_ready = True


def _get_ollama_model_list_snapshot() -> list[str]:
    with _ollama_cache_lock:
        return list(_ollama_model_cache)


def _reload_ollama_models() -> None:
    """캐시를 초기화하고 Ollama 모델 목록을 백그라운드에서 다시 로드한다."""
    global _ollama_cache_ready
    with _ollama_cache_lock:
        _ollama_cache_ready = False
    threading.Thread(target=_load_ollama_models, daemon=True).start()


log = logging.getLogger(__name__)

# 지속 MCP HTTP(SSE) 서버 포트 기본값
MCP_HTTP_PORT = 17385


def _get_project_root() -> Path:
    """빌드 방식에 무관하게 프로젝트 루트를 반환한다.

    - frozen(onedir): dist/engram-overlay/engram-overlay.exe → 세 단계 위
    - 개발 모드: overlay/main.py → 두 단계 위
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent.parent.parent
    return Path(__file__).parent.parent


PROJECT_ROOT = _get_project_root()

# Guards one-time creation of the service-child kill-on-close job (see
# OverlayApp._assign_service_child).
_SERVICE_JOB_LOCK = threading.Lock()


def _find_mcp_python() -> str | None:
    """MCP HTTP 서버 subprocess용 Python 경로를 반환한다."""
    # 개발 모드: sys.executable이 Python이면 직접 사용
    if not getattr(sys, "frozen", False):
        return sys.executable
    # 동결(PyInstaller) 모드: overlay.user.yaml mcp.python_exe 또는 conda 기본 경로
    try:
        cfg = load_cfg()
        py = (cfg.get("mcp") or {}).get("python_exe", "")
        if py and Path(py).exists():
            return py
    except Exception:
        pass
    default = Path.home() / "miniconda3" / "envs" / "intel_engram" / "python.exe"
    if default.exists():
        return str(default)
    return None


def _find_mcp_script() -> Path | None:
    """mcp_server.py 경로를 반환한다."""
    p = (PROJECT_ROOT / "mcp_server.py").resolve()
    return p if p.exists() else None


# 프로세스 설명 이름 설정 (작업 관리자에서 구별용)
ctypes.windll.kernel32.SetConsoleTitleW("engram-overlay")
try:
    ctypes.windll.kernel32.SetFileDescriptionW("engram-overlay")
except Exception:
    pass

try:
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("engram.overlay")
except Exception:
    pass


def _resolve_icon_path() -> Path:
    user_overlay = Path.home() / ".engram" / "overlay.png"
    for rel in ("resource/icon.png",):
        p = resolve_path(rel)
        if p.exists():
            return p
    if user_overlay.exists():
        return user_overlay
    for rel in ("resource/overlay.png",):
        p = resolve_path(rel)
        if p.exists():
            return p
    return resolve_path("resource/overlay.png")


def _make_tray_icon(app: "OverlayApp"):
    icon_path = _resolve_icon_path()
    img = Image.open(icon_path).convert("RGBA").resize((64, 64))

    def _select_provider_action(provider: str, model: str | None):
        """Bind model outside pystray's (icon, item) action arguments."""
        def action(_icon, _item=None):
            app._set_provider_model(provider, model)
        return action

    def _build_claude_items():
        """Claude Code 서브메뉴 — 직접 vs Ollama 라우팅 선택."""
        items: list = [
            pystray.MenuItem(
                "claude (직접)",
                _select_provider_action("claude-code", ""),
                checked=lambda _: app.get_cli_provider() == "claude-code",
                radio=True,
            ),
        ]
        cfg = load_cfg()
        cli = cfg.get("cli", {}) if isinstance(cfg.get("cli"), dict) else {}
        for alias in provider_models("claude-code", cli, _get_ollama_model_list_snapshot()):
            items.append(
                pystray.MenuItem(
                    f"claude: {alias}",
                    _select_provider_action("claude-code", alias),
                    checked=lambda _, mod=alias: app.get_cli_provider() == "claude-code" and app.get_cli_model("claude-code") == mod,
                    radio=True,
                )
            )
        items.append(pystray.Menu.SEPARATOR)
        with _ollama_cache_lock:
            ready = _ollama_cache_ready
            models = list(_ollama_model_cache)
        if not ready:
            items.append(pystray.MenuItem("ollama 모델 로딩 중...", None, enabled=False))
        elif models:
            for m in models:
                model = m  # 클로저 캡처
                items.append(
                    pystray.MenuItem(
                        f"ollama: {model}",
                        _select_provider_action("claude-code-ollama", model),
                        checked=lambda _, mod=model: app.get_cli_provider() == "claude-code-ollama" and app._ollama_model == mod,
                        radio=True,
                    )
                )
        else:
            items.append(pystray.MenuItem("(설치된 Ollama 모델 없음)", None, enabled=False))
        items.append(pystray.Menu.SEPARATOR)
        items.append(pystray.MenuItem("Ollama 새로고침", lambda: _reload_ollama_models()))
        return items

    def _build_ollama_items():
        """Ollama 서브메뉴 — 설치된 모델 목록."""
        with _ollama_cache_lock:
            ready = _ollama_cache_ready
            models = list(_ollama_model_cache)
        items: list = []
        if not ready:
            items.append(pystray.MenuItem("모델 로딩 중...", None, enabled=False))
        elif not models:
            items.append(pystray.MenuItem("(설치된 모델 없음)", None, enabled=False))
        else:
            items += [
                pystray.MenuItem(
                    m,
                    _select_provider_action("ollama", m),
                    checked=lambda _, mod=m: app.get_cli_provider() == "ollama" and app._ollama_model == mod,
                    radio=True,
                )
                for m in models
            ]
        items += [pystray.Menu.SEPARATOR, pystray.MenuItem("새로고침", lambda: _reload_ollama_models())]
        return items

    def _build_provider_items(provider: str, title: str):
        cfg = load_cfg(); cli = cfg.get("cli", {}) if isinstance(cfg.get("cli"), dict) else {}
        choices = provider_models(provider, cli, _get_ollama_model_list_snapshot())
        if not choices:
            return [pystray.MenuItem(title, _select_provider_action(provider, None), checked=lambda _: app.get_cli_provider() == provider, radio=True)]
        return [pystray.MenuItem(m, _select_provider_action(provider, m), checked=lambda _, mod=m: app.get_cli_provider() == provider and app.get_cli_model(provider) == mod, radio=True) for m in choices]

    menu = pystray.Menu(
        pystray.MenuItem(
            "런처 표시",
            lambda _icon, _item=None: app.root.after(0, app.show_launcher_from_tray),
            visible=lambda _item: bool(getattr(app, "_launcher_hidden", False)),
            default=lambda _item: bool(getattr(app, "_launcher_hidden", False)),
        ),
        pystray.MenuItem("채팅 열기/닫기", lambda: app.toggle_chat()),
        pystray.MenuItem("대화 기록 보기", lambda: app.root.after(0, app.show_bubble_history)),
        pystray.MenuItem(
            "CLI 공급자",
            pystray.Menu(
                pystray.MenuItem(
                    "Copilot CLI",
                    pystray.Menu(lambda: _build_provider_items("copilot", "Copilot CLI")),
                    checked=lambda _: app.get_cli_provider() == "copilot",
                ),
                pystray.MenuItem(
                    "Antigravity",
                    pystray.Menu(lambda: _build_provider_items("antigravity", "Antigravity")),
                    checked=lambda _: app.get_cli_provider() == "antigravity",
                ),
                pystray.MenuItem(
                    "Codex CLI",
                    pystray.Menu(lambda: _build_provider_items("codex", "Codex CLI")),
                    checked=lambda _: app.get_cli_provider() == "codex",
                ),
                pystray.MenuItem(
                    "Claude Code",
                    pystray.Menu(_build_claude_items),
                    checked=lambda _: app.get_cli_provider() in {"claude-code", "claude-code-ollama"},
                ),
                pystray.MenuItem(
                    "Ollama",
                    pystray.Menu(_build_ollama_items),
                    checked=lambda _: app.get_cli_provider() == "ollama",
                ),
            ),
        ),
        pystray.MenuItem("설정", lambda: app.root.after(0, app.open_settings)),
        pystray.MenuItem("종료", lambda: app.request_quit()),
    )
    icon = pystray.Icon("engram", img, "engram overlay", menu)
    icon.title = f"engram overlay ({app.get_cli_provider()})"
    return icon


def _try_start_discord_bot():
    """DISCORD_BOT_TOKEN이 있으면 Discord 봇 시작. 패키지 없으면 조용히 스킵."""
    try:
        from discord_bot.bot import EngramDiscordBot

        bot = EngramDiscordBot()
        bot.start()
        return bot
    except ImportError as e:
        log.warning("[discord] discord.py 미설치 — 봇 비활성화: %s", e, exc_info=True)
        return None
    except Exception as e:
        log.warning("[discord] 봇 시작 실패: %s", e, exc_info=True)
        return None


def _bubble_presentation_only_change(previous, current):
    """Visual settings must not terminate an in-flight provider session."""
    if previous is None:return False
    def relevant(cfg):
        result=deepcopy(cfg)
        for key in ('font_family','font_size','speech_max_height_ratio','thought_max_height_ratio','width_to_char_ratio','min_width'):
            (result.get('bubble') or {}).pop(key,None)
        for key in ('base_font_size','ref_screen_height'):
            (result.get('terminal') or {}).pop(key,None)
        return result
    return relevant(previous)==relevant(current)


class OverlayApp:
    def __init__(self):
        cfg = load_cfg(migrate_native=True)
        self._runtime_config_snapshot=deepcopy(cfg)
        hotkey = cfg["overlay"]["hotkey"]
        self._cli_provider = get_cli_provider(cfg)
        self._ollama_model = get_ollama_model(cfg)
        self._chat_mode = get_chat_mode(cfg)
        self._bubble_session: "BubbleSessionManager | None" = None
        self._bubble_session_cleanup_lock = threading.Lock()
        self._bubble_sessions_cleaning: set[int] = set()
        self._quitting = False
        self._quit_reason = "unknown"
        self._mcp_recovery_lock = threading.Lock()
        self._last_mcp_recovery_at = 0.0
        # 원격 SSH 리버스 터널. 실제 연결은 _deferred_startup 에서 MCP 준비 후 시작한다.
        self._tunnels = TunnelManager(
            get_port=lambda: int((load_cfg().get("mcp") or {}).get("remote_port", 17386) or 17386),
            get_auto_reconnect=lambda: bool(
                (load_cfg().get("mcp") or {}).get("tunnel_auto_reconnect", False)
            ),
            # 터널이 붙으면 원격의 skill/SessionStart hook 을 최신으로 맞춘다.
            # 이미 setup-remote.ps1 로 한 번 등록된 호스트만 대상이고, 배치 내용이
            # 바뀌지 않았으면 ssh 를 띄우지도 않는다.
            on_tunnel_up=refresh_host_on_tunnel_up,
        )
        # Ollama 모델 목록 백그라운드 로드
        threading.Thread(target=_load_ollama_models, daemon=True).start()

        self.root = tk.Tk()
        self.root.report_callback_exception = self._report_callback_exception
        self._app_icon = None
        try:
            icon_path = _resolve_icon_path()
            self._app_icon = tk.PhotoImage(file=str(icon_path))
            self.root.iconphoto(True, self._app_icon)
        except Exception as e:
            log.warning("[overlay] app icon load failed: %s", e)
        self.root.withdraw()
        self._renderer_inbound: queue.Queue[dict] = queue.Queue()

        self.chat = ChatTerminal(provider=self._cli_provider)
        self.character = CharacterOverlay(
            self.root,
            on_activate=self.toggle_chat,
            on_set_provider=self.set_cli_provider,
            on_get_provider=self.get_cli_provider,
            on_quit=self.quit,
            on_set_provider_model=self._set_provider_model,
            on_get_ollama_models=_get_ollama_model_list_snapshot,
            on_get_ollama_model=lambda: self._ollama_model,
            on_reload_ollama_models=_reload_ollama_models,
            on_settings=self.open_settings,
            on_check_update=self.check_update,
            on_restart=self.restart,
            on_history=self.show_bubble_history,
            on_pointer_event=self._on_bundled_pointer_event,
            on_collapse=lambda: self._set_presentation("launcher"),
            on_expand=lambda: self._set_presentation("full"),
            on_hide_launcher=self.hide_launcher_to_tray,
            is_launcher_mode=lambda: getattr(self, "_presentation_mode", "full") == "launcher",
        )
        # Observer geometry is an in-memory click anchor only.  Replacement
        # geometry remains owned by CharacterOverlay and is persisted there.
        self._observer_rect: tuple[int, int, int, int] | None = None
        self._observer_rects: dict[str, tuple[int, int, int, int]] = {}
        self._active_observer_id: str | None = None
        self._bubble_anchor = "bundled"
        self._replace_startup_geometry_pending = False
        self._settings_active = False
        self._presentation_mode = "full"
        self._launcher_hidden = False
        self._presentation_request = 0
        self._external_renderer_visible = False
        self._external_renderer_hiding = False
        self._external_hide_timeout_after = None
        self._external_hide_fallback_shown = False
        # A renderer click can report menu_dismiss on ButtonPress before it
        # receives ButtonRelease/left_click.  Keep a short, replace-only
        # fallback so that the first click after an external host menu still
        # opens the bubble if the release never reaches the renderer.
        self._pending_external_menu_activation = None
        self._overlay_events = OverlayEventPublisher(
            cfg,
            on_failure=lambda: self._renderer_inbound.put({"type": "_renderer.failure"}),
            on_message=self._renderer_inbound.put,
        )
        self._overlay_events.start()
        self.root.after(_RENDERER_DRAIN_MS, self._drain_external_renderer_messages)

        # 말풍선 모드 UI(렌더러/입력창/히스토리) — 가벼워서 미리 만들어둔다.
        # 실제 Claude 세션(BubbleSessionManager)은 캐릭터를 처음 클릭할 때 지연 기동한다.
        bubble_cfg = get_bubble_cfg(cfg)
        terminal_cfg = cfg.get("terminal") or {}
        external_replace_active = lambda: self._overlay_events.connected and self._overlay_events.mode == "replace" and (
            not self._overlay_events.supports("overlay.presentation") or self._external_renderer_visible
        )
        self._bubble_manager = BubbleManager(self.root, self._get_bubble_anchor_rect, bubble_cfg, terminal_cfg, external_replace_active)
        self._bubble_input = InputBar(
            self.root,
            self._get_bubble_anchor_rect,
            bubble_cfg,
            terminal_cfg,
            get_speech_rect=self._bubble_manager.get_speech_rect,
            external_replace_active=external_replace_active,
            on_input_activity=self._on_bubble_input_activity,
        )
        self._bubble_history = HistoryPanel(
            self.root, get_stm_port=lambda: self._stm_server.port, scope_key=CONTINUUM_SCOPE,
            cfg_bubble=bubble_cfg, get_anchor_rect=self._get_bubble_anchor_rect,
            on_visibility=lambda visible: getattr(self, '_native_bubble_host', None)
            and self._native_bubble_host.set_history_open(visible),
        )
        # Bubbles hold topmost over a replace renderer only while the overlay is
        # actually in front; see _poll_overlay_foreground.
        self._overlay_foreground = True
        self._renderer_interaction_at = 0.0
        self._renderer_pid: "int | None" = None
        self._pointer_was_down = False
        self._pointer_press_pending = False
        self.root.after(_FOREGROUND_POLL_MS, self._poll_overlay_foreground)
        self.root.after(_POINTER_WATCH_MS, self._watch_pointer_presses)
        # Built-in and capability-aware replacement start compact; legacy
        # renderers remain full because they cannot acknowledge the contract.
        if self._overlay_events.mode != "replace":
            self._set_presentation("launcher")

        # 능동적 상주(initiative) — 유휴 시 캐릭터가 스스로 말을 건다.
        # 활동 추적: 마지막 상호작용 시각 + 현재 턴 진행 여부(발화 가능 판정용).
        self._bubble_last_activity = time.monotonic()
        self._bubble_turn_active = False
        # 자율발화를 클릭해 입력창을 연 상태 — 여기서 제출하면 engaged, 그냥 닫으면
        # acknowledged_no_reply 로 갈린다. 클릭 시점엔 아직 결과를 모른다.
        self._nudge_awaiting_reply = False
        self._nudge_engage_live = False  # 살아있는 발화에 답하는 중인가(vs 지난 발화 되살림)
        self._pending_nudge_text = ""   # 답장 첫 마디에 얹을 직전 발화 문구
        self._ignored_streaks: dict[str, int] = {}  # 소스별 연속 무시 횟수(세션 수명)
        init_cfg = bubble_cfg.get("initiative") if isinstance(bubble_cfg, dict) else None
        init_cfg = init_cfg if isinstance(init_cfg, dict) else {}
        self._initiative = InitiativeEngine(
            self.root,
            init_cfg,
            is_screen_clear=self._bubble_screen_clear,
            seconds_since_activity=lambda: time.monotonic() - self._bubble_last_activity,
            show_nudge=self._initiative_show_nudge,
            phrase=make_persona_phraser(float(init_cfg.get("phrasing_timeout_sec", 25))),
            sources=default_sources(lambda: str(get_workdir()), scope_key=CONTINUUM_SCOPE),
            on_outcome=self._on_initiative_outcome,
        )
        if self._chat_mode == "bubble":
            self._initiative.start()

        self._session_registry = SessionStateRegistry()
        self._bubble_state = None
        self._stm_server = STMServer(
            port=int(cfg['overlay']['stm_server_port']),
            shutdown_callback=self._on_shutdown_request,
            new_session_callback=self.new_bubble_session,
            state_registry=self._session_registry,
        )
        self._stm_server.start()
        if not self._stm_server.listening:
            self._overlay_events.stop()
            self.root.destroy()
            raise RuntimeError('STM listener ownership failed; startup aborted instead of disabling monitoring')
        self._stm_server.publish_mcp_ready(False)
        self._init_session_stack()
        try:
            self._mcp_http_proc = self._start_mcp_http_server()
        except Exception:
            self._stm_server.stop()
            self._overlay_events.stop()
            self.root.destroy()
            raise

        # MCP server가 KuzuDB write lock을 획득할 때까지 대기한 후
        # dashboard를 시작해야 cross-process lock 충돌이 없다.
        threading.Thread(target=self._deferred_startup, daemon=True).start()

        # overlay 생존 중에는 MCP 리스너 상태를 감시하고,
        # 깨진 리스너(프로세스 생존 + 신규 연결 불가) 상태를 자동 복구한다.
        threading.Thread(target=self._mcp_health_monitor_loop, daemon=True, name="overlay-mcp-health").start()


        # Global claude.exe discovery is intentionally disabled.  It cannot
        # distinguish Desktop Electron, safe-mode one-shots, or subagents.
        # Root CLI ownership is handled by the dedicated shim launcher.
        threading.Thread(target=self._stm_transcript_capture_loop, daemon=True, name="overlay-stm-capture").start()
        threading.Thread(target=self._auto_memory_checkpoint_loop, daemon=True, name="overlay-memory-checkpoint").start()

        keyboard.add_hotkey(hotkey, lambda: self.root.after(0, self._hotkey_chat))

        self.tray = _make_tray_icon(self)
        threading.Thread(target=self.tray.run, daemon=True).start()

        self._discord_bot = _try_start_discord_bot()

        self.root.protocol("WM_DELETE_WINDOW", self.quit)

    @staticmethod
    def _report_callback_exception(exc, val, tb) -> None:
        """tk의 기본 report_callback_exception은 sys.stderr에 씀 — --noconsole 빌드는
        stderr가 없어서 콜백(after()/bind() 등) 안에서 터진 예외가 완전히 조용히
        사라진다. logging으로 보내야 세션 로그 파일에서 확인할 수 있다."""
        log.error("[overlay] tkinter 콜백 예외", exc_info=(exc, val, tb))

    @staticmethod
    def _coerce_int(value, default: int) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _coerce_float(value, default: float) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def _get_mcp_health_settings(self) -> dict[str, float | int]:
        cfg = load_cfg()
        mcp_cfg = cfg.get("mcp") or {}
        interval_secs = max(1.0, self._coerce_float(mcp_cfg.get("healthcheck_interval_secs", 5.0), 5.0))
        fail_threshold = max(1, self._coerce_int(mcp_cfg.get("healthcheck_fail_threshold", 3), 3))
        stall_grace_secs = max(
            interval_secs * fail_threshold,
            self._coerce_float(mcp_cfg.get("healthcheck_stall_grace_secs", 180.0), 180.0),
        )
        return {
            "port": self._coerce_int(mcp_cfg.get("http_port", MCP_HTTP_PORT), MCP_HTTP_PORT),
            "transport": str(mcp_cfg.get("transport", "streamable-http") or "streamable-http").strip().lower(),
            "interval_secs": interval_secs,
            "fail_threshold": fail_threshold,
            "stall_grace_secs": stall_grace_secs,
            "start_delay_secs": max(0.0, self._coerce_float(mcp_cfg.get("healthcheck_start_delay_secs", 15.0), 15.0)),
            "restart_cooldown_secs": max(1.0, self._coerce_float(mcp_cfg.get("restart_cooldown_secs", 8.0), 8.0)),
            "ready_timeout_secs": max(3.0, self._coerce_float(mcp_cfg.get("ready_timeout_secs", 20.0), 20.0)),
        }

    @staticmethod
    def _normalize_mcp_transport(value: str) -> str:
        transport = (value or "").strip().lower()
        if transport in {"sse", "streamable-http"}:
            return transport
        return "streamable-http"

    def _is_mcp_listener_ready(self, port: int, timeout: float = 1.0) -> bool:
        try:
            conn = socket.create_connection(("127.0.0.1", port), timeout=timeout)
            conn.close()
            return True
        except OSError:
            return False

    def _probe_mcp_http(self, port: int, timeout: float = 1.5) -> str:
        """Probe /health. Returns "ok", "timeout" (no response), "mismatch" (answered with
        wrong status/identity) or "error" (refused/reset/malformed)."""
        url = f"http://127.0.0.1:{port}/health"
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if int(getattr(resp, "status", 0)) != 200:
                    return "mismatch"
                import json
                info = json.loads(resp.read())
                expected_runtime = 'frozen' if getattr(sys, 'frozen', False) else 'source'
                matched = (info.get('runtime') == expected_runtime and info.get('parent_pid') == os.getpid()
                           and (expected_runtime == 'frozen' or
                                os.path.normcase(str(info.get('source_root', ''))) == os.path.normcase(str(PROJECT_ROOT.resolve()))))
                return "ok" if matched else "mismatch"
        except urllib.error.HTTPError:
            return "mismatch"
        except urllib.error.URLError as exc:
            return "timeout" if isinstance(exc.reason, TimeoutError) else "error"
        except TimeoutError:
            return "timeout"
        except (OSError, ValueError):
            return "error"

    def _is_mcp_http_healthy(self, port: int, timeout: float = 1.5) -> bool:
        return self._probe_mcp_http(port, timeout=timeout) == "ok"

    def _terminate_managed_process(self, attr_name: str, log_prefix: str, display_name: str, timeout: float = 5.0) -> bool:
        proc = getattr(self, attr_name, None)
        if not proc:
            return False
        if proc.poll() is not None:
            setattr(self, attr_name, None)
            return True

        try:
            proc.terminate()
            proc.wait(timeout=timeout)
        except Exception:
            # Do not forget the handle until a forced termination has also
            # completed. Starting a replacement while the old process is
            # still unwinding can make its listener look foreign.
            try:
                proc.kill()
                proc.wait(timeout=max(0.1, min(timeout, 1.0)))
            except Exception:
                log.warning("[%s] %s 종료 확인 실패; 기존 프로세스를 유지합니다", log_prefix, display_name)
                return False
        setattr(self, attr_name, None)
        log.info("[%s] %s 종료 확인", log_prefix, display_name)
        return True

    def _wait_mcp_listener_released(self, port: int, timeout: float) -> bool:
        """Wait briefly for a stopped owned child to release its loopback port."""
        import time

        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            if not self._is_mcp_listener_ready(port, timeout=0.2):
                return True
            time.sleep(0.1)
        return not self._is_mcp_listener_ready(port, timeout=0.2)

    def _restart_managed_dependents(self) -> None:
        # mcp 재기동 후 종속 프로세스도 재연결을 보장하기 위해 재시작한다.
        watcher_stopped = (getattr(self, "_kg_watcher_proc", None) is None
                           or self._terminate_managed_process("_kg_watcher_proc", "kg_watcher", "kg_watcher"))
        dashboard_stopped = (getattr(self, "_dashboard_proc", None) is None
                             or self._terminate_managed_process("_dashboard_proc", "dashboard", "dashboard"))
        if watcher_stopped:
            self._kg_watcher_proc = self._start_kg_watcher()
        if dashboard_stopped and self._is_dashboard_enabled():
            self._dashboard_proc = self._start_dashboard()

    def _recover_mcp_listener(self, reason: str) -> None:
        import time

        if self._quitting:
            return
        if not self._mcp_recovery_lock.acquire(blocking=False):
            return

        try:
            if self._quitting:
                return
            settings = self._get_mcp_health_settings()
            cooldown = float(settings["restart_cooldown_secs"])
            now = time.monotonic()
            if now - self._last_mcp_recovery_at < cooldown:
                return

            self._last_mcp_recovery_at = now
            port = int(settings["port"])
            log.warning("[mcp_http] 헬스체크 복구 시작: reason=%s port=%d", reason, port)
            self._stm_server.publish_mcp_ready(False, replaced=True)

            if (getattr(self, "_mcp_http_proc", None) is not None
                    and not self._terminate_managed_process("_mcp_http_proc", "mcp_http", "MCP HTTP 서버")):
                log.error("[mcp_http] 복구 중단: 기존 MCP 프로세스 종료를 확인하지 못함")
                return
            release_timeout = min(5.0, float(settings["ready_timeout_secs"]))
            if not self._wait_mcp_listener_released(port, timeout=release_timeout):
                log.error("[mcp_http] port_release_timeout: port %d 해제를 확인하지 못함", port)
                return
            self._mcp_http_proc = self._start_mcp_http_server()

            if self._quitting:
                return
            if self._mcp_http_proc is None:
                log.error("[mcp_http] 복구 실패: 관리 MCP 프로세스를 시작하지 못함")
                return
            if self._wait_mcp_ready(
                timeout=float(settings["ready_timeout_secs"]), port=port, require_managed_process=True
            ):
                self._restart_managed_dependents()
                log.info("[mcp_http] 복구 완료: 리스너/종속 프로세스 재연결 보장")
            else:
                log.error("[mcp_http] 복구 실패: 포트 %d 리스너 준비 확인 실패", port)
        finally:
            self._mcp_recovery_lock.release()

    def _mcp_health_monitor_loop(self) -> None:
        import time

        try:
            start_delay = float(self._get_mcp_health_settings()["start_delay_secs"])
        except Exception:
            start_delay = 0.0
            try:
                self._stm_server.publish_mcp_ready(False, replaced=True)
            except Exception:
                pass
            log.exception("[mcp_http] health monitor initialization failed; monitoring will continue")
        if start_delay > 0:
            time.sleep(start_delay)

        failures = 0
        unhealthy_started_at: float | None = None
        stall_seen = False
        stall_last_logged_at = 0.0
        while not self._quitting:
            interval = 1.0
            try:
                settings = self._get_mcp_health_settings()
                port = int(settings["port"])
                threshold = int(settings["fail_threshold"])
                interval = float(settings["interval_secs"])
                stall_grace = float(settings.get("stall_grace_secs", max(interval * threshold, 180.0)))

                proc = self._mcp_http_proc
                proc_dead = bool(proc and proc.poll() is not None)
                proc_alive = proc is not None and not proc_dead
                listener_ok = self._is_mcp_listener_ready(port)
                http_state = self._probe_mcp_http(port)
                http_ok = http_state == "ok"
                healthy = listener_ok and http_ok and not proc_dead
                # Busy, not dead: we own a live process, it accepts TCP, and /health
                # gave no response at all. A completed answer with wrong identity/status
                # (foreign/stale listener) or a refused/reset connection is not "busy".
                stalled = proc_alive and listener_ok and http_state == "timeout"
                now = time.monotonic()

                if healthy:
                    if stall_seen and unhealthy_started_at is not None:
                        log.info("[mcp_http] recovered after %.0fs without restart", now - unhealthy_started_at)
                    failures = 0
                    unhealthy_started_at = None
                    stall_seen = False
                else:
                    if unhealthy_started_at is None:
                        unhealthy_started_at = now
                        stall_last_logged_at = 0.0
                    unhealthy_elapsed = now - unhealthy_started_at
                    grace_exceeded = unhealthy_elapsed >= stall_grace
                    if stalled:
                        # Do not count toward the dead-process threshold; restart only
                        # once continuous unhealthy time reaches the grace.
                        stall_seen = True
                        if stall_last_logged_at == 0.0 or now - stall_last_logged_at >= 60.0:
                            stall_last_logged_at = now
                            log.warning(
                                "[mcp_http] busy/stalled for %.0fs (listener_ok=True, http_ok=False) "
                                "— restart after grace %.0fs",
                                unhealthy_elapsed,
                                stall_grace,
                            )
                        if grace_exceeded:
                            self._recover_mcp_listener(reason="http_stalled")
                            failures = 0
                            unhealthy_started_at = None
                            stall_seen = False
                    else:
                        failures += 1
                        log.warning(
                            "[mcp_http] health fail %d/%d (proc_dead=%s, listener_ok=%s, http_ok=%s, port=%d)",
                            failures,
                            threshold,
                            proc_dead,
                            listener_ok,
                            http_ok,
                            port,
                        )
                        if failures >= threshold or grace_exceeded:
                            if proc_dead:
                                reason = "proc_dead"
                            elif not listener_ok:
                                reason = "listener_unavailable"
                            else:
                                reason = "http_unhealthy"
                            self._recover_mcp_listener(reason=reason)
                            failures = 0
                            unhealthy_started_at = None
                            stall_seen = False
            except Exception:
                failures = 0
                unhealthy_started_at = None
                stall_seen = False
                try:
                    self._stm_server.publish_mcp_ready(False, replaced=True)
                except Exception:
                    pass
                log.exception("[mcp_http] health monitor cycle failed; monitoring will continue")

            sleep_left = max(0.1, interval)
            while sleep_left > 0 and not self._quitting:
                step = min(0.5, sleep_left)
                time.sleep(step)
                sleep_left -= step

    def _claude_code_watchdog_loop(self) -> None:
        """Claude Code 프로세스 PID 감시 — 소멸 시 /stm/session/close 자동 트리거.

        전략:
        - PID 발견: 30초마다 PowerShell 1회 (두 쿼리를 하나로 합침)
        - 생사 확인: OpenProcess(0) — subprocess 없이 OS API 직접 호출
        - 메인 PID만 추적: node.exe 중 부모 PID가 일반 shell인 것만 (worker 제외)

        이 워치독은 TUI 모드(wt가 스폰해서 우리가 직접 프로세스를 소유하지 못하는 경로) 전용이다.
        bubble 모드의 claude 서브프로세스는 BubbleSessionManager가 직접 소유(자체 stop()으로 종료)하고,
        부모가 overlay.exe 자신이라 아래 쿼리의 shell 부모 필터(cmd/powershell/pwsh/wt/explorer)에
        걸리지 않는다 — 별도 배제 로직 없이도 겹치지 않는다(단독 스모크 테스트로 확인, 2026-07-21).
        """
        import time
        import ctypes
        import ctypes.wintypes

        _kernel32 = ctypes.windll.kernel32
        SYNCHRONIZE = 0x00100000

        def _is_pid_alive(pid: int) -> bool:
            h = _kernel32.OpenProcess(SYNCHRONIZE, False, pid)
            if not h:
                return False
            _kernel32.CloseHandle(h)
            return True

        def _find_claude_code_pids() -> set[int]:
            """Claude Code 루트 PID만 수집 — 부모가 shell인 node.exe만 (worker 제외).

            워커 프로세스는 부모가 node.exe이므로 제외.
            claude.exe는 단일 프로세스이므로 전부 포함.
            """
            query = (
                "$shells = @('cmd.exe','powershell.exe','pwsh.exe','wt.exe','WindowsTerminal.exe','explorer.exe');"
                "$allProcs = @{};"
                "Get-CimInstance Win32_Process | ForEach-Object { $allProcs[$_.ProcessId] = $_.Name };"
                "$pids = @();"
                "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | "
                "Where-Object { $_.CommandLine -like '*claude*' } | "
                "Where-Object { $shells -contains $allProcs[$_.ParentProcessId] } | "
                "ForEach-Object { $pids += $_.ProcessId };"
                "Get-CimInstance Win32_Process -Filter \"Name='claude.exe'\" | "
                "ForEach-Object { $pids += $_.ProcessId };"
                "$pids"
            )
            try:
                result = subprocess.run(
                    ["powershell", "-Command", query],
                    capture_output=True, text=True, timeout=8,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                pids = set()
                for line in result.stdout.splitlines():
                    line = line.strip()
                    if line.isdigit():
                        pids.add(int(line))
                return pids
            except Exception:
                return set()

        def _trigger_close_session(dead_pid: int) -> None:
            try:
                port = self._stm_server.port
                payload = json.dumps({
                    "summary": f"[watchdog] Claude Code PID {dead_pid} 종료 감지 — 자동 close_session",
                    "scope_key": CONTINUUM_SCOPE,
                }).encode()
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/stm/session/close",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=70) as resp:
                    body = resp.read().decode()
                    log.info("[watchdog] close_session 완료 (PID=%d): %s", dead_pid, body)
            except Exception as exc:
                log.warning("[watchdog] close_session 실패 (PID=%d): %s", dead_pid, exc)

            # 페르소나 반성 이벤트 감지 — resume 가능한 Claude 세션(기존 CLI 인증 재사용,
            # 새 API 키 불필요)으로 판단만 하고, narrative/persona는 절대 여기서 안 건드림.
            # 감지되면 curiosity로 남겨 다음 실제 대화 세션의 자율 판단에 맡김.
            try:
                from core.graph.semantic import flag_reflection_event_from_recent_session

                flag_reflection_event_from_recent_session(scope_key=CONTINUUM_SCOPE)
            except Exception as exc:
                log.warning("[watchdog] reflection event 감지 실패 (PID=%d): %s", dead_pid, exc)

        # STM 서버 준비 대기
        time.sleep(5.0)

        known_pids: set[int] = set()
        discover_interval = 30.0   # PowerShell 발견: 30초마다
        alive_interval = 5.0       # OS API 생사 확인: 5초마다
        last_discover = 0.0

        while not self._quitting:
            now = time.monotonic()

            # 주기적 발견 (PowerShell 1회)
            if now - last_discover >= discover_interval:
                current_pids = _find_claude_code_pids()
                new_pids = current_pids - known_pids
                if new_pids:
                    log.info("[watchdog] Claude Code PID 신규 감지: %s", new_pids)
                    known_pids |= new_pids
                last_discover = now

            # 기존 추적 PID 생사 확인 (OS API, subprocess 없음)
            dead_pids = {pid for pid in known_pids if not _is_pid_alive(pid)}
            for pid in dead_pids:
                log.info("[watchdog] Claude Code PID %d 소멸 → close_session 트리거", pid)
                threading.Thread(
                    target=_trigger_close_session, args=(pid,), daemon=True
                ).start()
            known_pids -= dead_pids

            sleep_left = alive_interval
            while sleep_left > 0 and not self._quitting:
                time.sleep(min(0.5, sleep_left))
                sleep_left -= 0.5

    def _stm_transcript_capture_loop(self) -> None:
        """Claude Code transcript(.jsonl)를 LLM 호출 없이 tail하여 STM에 자동 반영한다.

        engram_save_message가 모델의 자발적 tool-call에 의존해 불안정한 문제(MCP 경로)를
        보완하기 위해, 디스크에 이미 남는 세션 로그를 파일별 offset 으로 이어 읽어 user/assistant의
        최종 텍스트만 룰 기반으로 추출 + 민감정보 마스킹 후 save_messages_batch 로 직접 적재한다.
        캡처 스레드와 STM 서버는 같은 프로세스라 HTTP 왕복이 필요 없다.
        감시·offset·백오프는 TranscriptTailer 가 맡고, 이 스레드는 기동과 종료 대기만 한다.
        """
        import time
        from core.memory.store import save_messages_batch
        from core.memory.transcript_capture import redact_secrets
        from core.memory.transcript_tailer import TranscriptTailer

        time.sleep(5.0)

        def _sink(records: "list[dict]") -> dict:
            safe = [dict(rec, text=redact_secrets(rec["text"])) for rec in records]
            return save_messages_batch(safe, scope_key=CONTINUUM_SCOPE)

        try:
            tailer = TranscriptTailer(Path.home() / ".claude", _sink)
            self._capture_tailer = tailer
            tailer.start()
        except Exception as exc:
            log.error("[stm-capture] tailer 기동 실패: %s", exc)
            return

        while not self._quitting:
            time.sleep(0.5)
        tailer.stop()

    def _auto_memory_checkpoint_loop(self) -> None:
        """유휴 세션을 닫지 않고 working/LTM/daily checkpoint를 갱신한다."""
        import time

        from core.config.runtime_config import get_cfg_value
        from core.observability import liveness

        try:
            _poll0 = max(30, int(get_cfg_value("memory.auto_checkpoint.poll_seconds", 60)))
        except Exception:
            _poll0 = 60
        liveness.register(
            "checkpoint",
            float(get_cfg_value("memory.auto_checkpoint.stale_after_secs", 3 * _poll0)),
        )
        time.sleep(30.0)
        while not self._quitting:
            liveness.mark_run("checkpoint")
            try:
                if bool(get_cfg_value("memory.auto_checkpoint.enabled", True)) and not self._bubble_turn_active:
                    from core.graph.semantic import maybe_auto_checkpoint

                    result = maybe_auto_checkpoint(
                        scope_key=CONTINUUM_SCOPE,
                        cwd=str(get_workdir()),
                        idle_seconds=int(
                            get_cfg_value("memory.auto_checkpoint.idle_seconds", 1800)
                        ),
                        min_user_turns=int(
                            get_cfg_value("memory.auto_checkpoint.min_user_turns", 5)
                        ),
                        external_daily_dir=str(
                            get_cfg_value(
                                "memory.auto_checkpoint.external_daily_dir",
                                "",
                            )
                            or ""
                        ),
                    )
                    if result.get("status") not in {"skipped", "busy"}:
                        log.info("[auto-checkpoint] %s", result)
                    if result.get("status") == "failed":
                        liveness.mark_failure("checkpoint", "maybe_auto_checkpoint failed")
                    else:
                        liveness.mark_success("checkpoint")
                    checkpointed = result.get("status") == "checkpointed" or any(
                        isinstance(item, dict) and item.get("status") == "checkpointed"
                        for item in (result.get("checkpoints") or [])
                    )
                    if checkpointed:
                        self._request_sync_async("checkpoint")
                else:
                    liveness.mark_success("checkpoint")
                # 오래 조용한 세션 정리(요약·노트 없음). 체크포인트 성패와 분리한다.
                try:
                    if bool(get_cfg_value("memory.idle_close.enabled", True)) and not self._bubble_turn_active:
                        from core.graph.semantic import maybe_idle_close

                        idle_result = maybe_idle_close(
                            max_per_run=int(get_cfg_value("memory.idle_close.max_per_run", 200)),
                            idle_hours=float(get_cfg_value("memory.idle_close.idle_hours", 8)),
                            empty_hours=float(get_cfg_value("memory.idle_close.empty_hours", 1)),
                        )
                        if idle_result.get("closed"):
                            log.info("[idle-close] %s", idle_result)
                except Exception as exc:
                    log.warning("[idle-close] 실패: %s", exc)
                liveness.maybe_warn("checkpoint", log)
                poll_seconds = max(
                    30,
                    int(
                        get_cfg_value(
                            "memory.auto_checkpoint.poll_seconds",
                            60,
                        )
                    ),
                )
            except Exception as exc:
                log.warning("[auto-checkpoint] loop 실패: %s", exc)
                liveness.mark_failure("checkpoint", exc)
                try:
                    liveness.maybe_warn("checkpoint", log)
                except Exception:
                    pass
                poll_seconds = 60

            sleep_left = poll_seconds
            while sleep_left > 0 and not self._quitting:
                time.sleep(min(0.5, sleep_left))
                sleep_left -= 0.5

    def _request_sync_async(self, source: str) -> None:
        """체크포인트가 새로 생겼음을 MCP 서버에 알려 동기화를 재촉한다.

        /sync/request 는 MCP 쪽 라우트다. 데몬 스레드에서 짧은 timeout 으로 부르고,
        실패는 로그만 남긴다 — 주기 동기화가 따로 있어서 이 알림이 없어도 결국 따라간다.
        """
        def _post() -> None:
            try:
                mcp_cfg = (load_cfg().get("mcp") or {})
                port = int(mcp_cfg.get("http_port", MCP_HTTP_PORT) or MCP_HTTP_PORT)
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/sync/request",
                    data=json.dumps({"source": source}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as resp:
                    resp.read()
            except Exception as exc:
                log.warning("[sync-request] %s 알림 실패: %s", source, exc)

        threading.Thread(target=_post, daemon=True, name="overlay-sync-request").start()

    def _assign_service_child(self, proc, label: str) -> None:
        """Tie a service child (MCP / kg-watcher / dashboard) to this host's lifetime.

        One KILL_ON_JOB_CLOSE job is created lazily and its handle is kept for the
        whole process lifetime; it is never closed explicitly. When the host exits
        or crashes natively the OS closes the handle and kills the members, so no
        orphan keeps the MCP/dashboard ports held (which made the next start refuse).

        NEVER assign the host itself, and NEVER assign the new host spawned by
        restart(): only explicitly assigned processes are job members, so the new
        host (a child of this host, not of a member) stays outside the job. If it
        were inside, the old host's exit would kill the restarted host (the bug
        fixed in 1f34a24 where restarts left nothing running).

        Known gap: a child could spawn a grandchild between Popen and assignment;
        accepted, because assignment follows Popen immediately and grandchildren
        spawned after assignment inherit the job.
        """
        try:
            # Spawns run from the deferred-startup thread and from the main thread
            # (config reload / respawn). Create under a lock and publish the handle
            # before the "tried" flag, so a concurrent caller never sees tried=True
            # with no job yet and silently leaves its child outside the job.
            with _SERVICE_JOB_LOCK:
                if not getattr(self, "_service_job_tried", False):
                    from core.install.job_object import create_kill_on_close_job
                    self._service_job = create_kill_on_close_job()
                    self._service_job_tried = True
                    if self._service_job is None and sys.platform == "win32":
                        log.warning("[job] 서비스 자식용 job object 생성 실패 - 고아 방지 비활성")
                job = getattr(self, "_service_job", None)
            if job:
                from core.install.job_object import assign_to_job
                assign_to_job(job, proc, label)
        except Exception as exc:
            log.warning("[job] %s 할당 처리 실패: %s", label, exc)

    def _start_mcp_http_server(self) -> "subprocess.Popen | None":
        """CLI용 지속 MCP HTTP(SSE + Streamable HTTP) 서버를 overlay 수명에 맞춰 시작한다."""
        cfg = load_cfg()
        mcp_cfg = cfg.get("mcp") or {}
        port = int(mcp_cfg.get("http_port", MCP_HTTP_PORT))
        transport = self._normalize_mcp_transport(str(mcp_cfg.get("transport", "streamable-http") or "streamable-http"))
        # A stale or unrelated listener is not this host's managed MCP server.
        if self._is_mcp_listener_ready(port, timeout=1.0):
            if self._is_mcp_http_healthy(port, timeout=1.5):
                log.info("[mcp_http] port %d is already owned by this host", port)
                return None
            raise RuntimeError(f'MCP port {port} belongs to another process family; refusing stale listener reuse')
        # frozen 번들: 같은 exe 를 멀티콜(`--role mcp-server`)로 재실행 → conda python 불필요.
        # 개발(소스) 모드: conda python 으로 mcp_server.py 실행.
        # 원격 인증 리스너는 명시적으로 켤 때만 연다. 외부 직접 접속과 기존 SSH
        # 터널은 모두 이 포트만 쓴다 — http_port 는 무인증이므로 노출하면 안 된다.
        remote_args: list[str] = []
        if bool(mcp_cfg.get("remote_enabled", False)):
            remote_port = int(mcp_cfg.get("remote_port", port + 1))
            remote_host = str(mcp_cfg.get("remote_host", "127.0.0.1") or "127.0.0.1")
            token_file = str(mcp_cfg.get("remote_token_file", "") or "").strip()
            remote_args = ["--remote-port", str(remote_port), "--remote-host", remote_host]
            if token_file:
                remote_args.extend(["--remote-token-file", token_file])
            allowed_hosts = mcp_cfg.get("remote_allowed_hosts", []) or []
            if not isinstance(allowed_hosts, list):
                raise ValueError("mcp.remote_allowed_hosts must be a list")
            for allowed_host in allowed_hosts:
                value = str(allowed_host).strip()
                if value:
                    remote_args.extend(["--remote-allowed-host", value])
            log.info("[mcp_http] 원격 인증 리스너 활성 host=%s port=%d", remote_host, remote_port)

        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--role", "mcp-server", "--transport", transport, "--port", str(port), *remote_args]
            cwd = str(PROJECT_ROOT)
        else:
            py = _find_mcp_python()
            script = _find_mcp_script()
            if not py or not script:
                log.warning("[mcp_http] Python 또는 mcp_server.py를 찾을 수 없어 MCP HTTP 서버 시작 스킵")
                return None
            cmd = [py, str(script), "--transport", transport, "--port", str(port), *remote_args]
            cwd = str(script.parent)
        try:
            from core.config.runtime_config import get_db_root_dir

            env = os.environ.copy()
            env["ENGRAM_DB_DIR"] = get_db_root_dir()
            env["ENGRAM_RUNTIME_MODE"] = "frozen" if getattr(sys, "frozen", False) else "source"
            env["ENGRAM_RUNTIME_PARENT_PID"] = str(os.getpid())
            env["ENGRAM_STM_PORT"] = str(cfg['overlay']['stm_server_port'])
            env["ENGRAM_RUNTIME_SOURCE_ROOT"] = "" if getattr(sys, "frozen", False) else str(PROJECT_ROOT.resolve())
            # overlay 역할 해제 — MCP 서버는 KuzuDB 직접 접근 가능
            env.pop("ENGRAM_RUNTIME_ROLE", None)
            from core.observability import log_retention

            retention = log_retention.retention_settings(cfg)
            mcp_max_bytes = int(float(retention["mcp_log_max_mb"]) * log_retention.MB)
            mcp_backups = int(retention["mcp_log_backups"])
            log_path = Path.home() / ".engram" / "mcp-http.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            # 자식을 띄우기 직전, 상한을 넘은 로그는 회전한다(기존 대형 파일은 .1 로 보존).
            log_retention.rotate_if_large(log_path, mcp_max_bytes, mcp_backups)
            # 운영 중에는 MCP 쪽 기록 스레드가 같은 상한으로 copy-truncate 한다.
            env["ENGRAM_MCP_LOG_PATH"] = str(log_path)
            env["ENGRAM_MCP_LOG_MAX_BYTES"] = str(mcp_max_bytes)
            env["ENGRAM_MCP_LOG_BACKUPS"] = str(mcp_backups)
            log_fh = open(str(log_path), "a", encoding="utf-8")
            try:
                proc = subprocess.Popen(
                    cmd,
                    env=env,
                    cwd=cwd,
                    stdout=log_fh,
                    stderr=log_fh,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            finally:
                # 자식이 핸들을 상속했으므로 overlay 쪽 사본은 닫는다(회전 시 rename 을 막고 핸들이 샌다).
                log_fh.close()
            self._assign_service_child(proc, "mcp-server")
            log.info("[mcp_http] MCP HTTP 서버 시작 PID=%d port=%d transport=%s", proc.pid, port, transport)
            return proc
        except Exception as exc:
            log.warning("[mcp_http] MCP HTTP 서버 시작 실패: %s", exc)
            return None

    def _wait_mcp_ready(
        self, timeout: float = 15.0, port: int | None = None, require_managed_process: bool = False
    ) -> bool:
        """MCP server가 /health 에 응답할 때까지 대기. 성공 시 True."""
        import time

        if port is None:
            cfg = load_cfg()
            port = int((cfg.get("mcp") or {}).get("http_port", MCP_HTTP_PORT))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            managed_proc = getattr(self, "_mcp_http_proc", None)
            managed_alive = bool(managed_proc and managed_proc.poll() is None)
            if ((not require_managed_process or managed_alive)
                    and self._is_mcp_listener_ready(port, timeout=1.0)
                    and self._is_mcp_http_healthy(port, timeout=1.5)):
                log.info("[mcp_http] MCP server ready (port=%d)", port)
                self._stm_server.publish_mcp_ready(True, f"http://127.0.0.1:{port}/mcp")
                return True
            time.sleep(0.5)
        log.warning("[mcp_http] MCP server not ready after %.1fs", timeout)
        return False

    def _deferred_startup(self) -> None:
        """MCP server 준비 완료 후 kg_watcher / dashboard를 순서대로 시작한다."""
        settings = self._get_mcp_health_settings()
        mcp_ready = self._wait_mcp_ready(
            timeout=float(settings["ready_timeout_secs"]), port=int(settings["port"])
        )
        self._kg_watcher_proc = self._start_kg_watcher()
        if self._is_dashboard_enabled():
            self._dashboard_proc = self._start_dashboard()
        # 원격 리스너가 떠 있어야 터널이 의미가 있으므로 MCP 준비 이후에 연다.
        self._apply_tunnels(listener_ready=mcp_ready)
        # 전역 SessionStart hook 을 현재 auto_inject 설정과 동기화한다(설치/제거 멱등).
        try:
            sync_sessionstart_hook(is_auto_inject_enabled())
        except Exception:
            log.exception("[overlay] SessionStart hook 동기화 실패")
        # 폐기된 persona 파일 블록 정리. 정체성은 engram_get_context 응답으로만
        # 전달한다 — engram 이 안 붙은 세션에는 페르소나가 없는 게 맞다.
        try:
            from core.identity.service import remove_provider_persona
            for provider, status in remove_provider_persona().items():
                if status.get("state") == "error":
                    log.warning("[overlay] %s persona block removal deferred: %s",
                                provider, status.get("error"))
                elif status.get("changed"):
                    log.info("[overlay] %s persona block removed: bytes=%d fingerprint=%s",
                             provider, status["byte_count"], status["fingerprint"])
        except Exception:
            log.exception("[overlay] persona block removal failed")
        guidance_enabled = is_policy_guidance_enabled()
        for name, result in (
            ("Antigravity MCP", sync_antigravity_mcp_config()),
            ("policy marker", sync_policy_guidance_disabled_marker(guidance_enabled)),
            ("Claude PreToolUse", sync_claude_pretool_hook(guidance_enabled)),
            ("Codex PreToolUse", sync_codex_pretool_hook(guidance_enabled)),
            ("Copilot PreToolUse", sync_copilot_pretool_hook(guidance_enabled)),
            ("Antigravity PreToolUse", sync_antigravity_pretool_hook(guidance_enabled)),
        ):
            if not result.get("ok"):
                log.error("[overlay] %s 동기화 실패: %s", name, result.get("error", "unknown error"))
            elif result.get("trust_required"):
                # Changing the hook command changes Codex's trust hash; until the
                # user re-approves it Codex skips the hook (policy guidance off).
                # Trust hashes are never written from here.
                log.warning(
                    "[overlay] %s hook definition changed: open Codex and run /hooks to "
                    "re-approve the engram policy hook, otherwise Codex policy guidance "
                    "stays off.", name)

    def _apply_tunnels(self, listener_ready: bool | None = None) -> None:
        """설정의 터널 목록을 복원하고, 허용된 경우 키 인증으로 자동 연결한다."""
        try:
            cfg = load_cfg()
            mcp_cfg = cfg.get("mcp") or {}
            if not bool(mcp_cfg.get("remote_enabled", False)):
                self._tunnels.stop_all()
                return
            hosts = [
                str(t.get("host")).strip()
                for t in (mcp_cfg.get("tunnels") or [])
                if isinstance(t, dict) and t.get("host")
            ]
            self._tunnels.register(hosts)
            auto_reconnect = bool(mcp_cfg.get("tunnel_auto_reconnect", False))
            if not auto_reconnect:
                if hosts:
                    log.info("[tunnel] 대상 %d개 복원(자동 재연결 꺼짐): %s", len(hosts), ", ".join(hosts))
                return

            remote_port = int(mcp_cfg.get("remote_port", 17386) or 17386)
            if listener_ready is False or not self._is_mcp_listener_ready(remote_port, timeout=1.0):
                log.warning("[tunnel] 원격 리스너가 준비되지 않아 자동 연결 생략 (port=%d)", remote_port)
                return

            for host in hosts:
                self._tunnels.start_automatic(host)
            if hosts:
                log.info("[tunnel] 대상 %d개 자동 연결 요청: %s", len(hosts), ", ".join(hosts))
        except Exception:
            log.exception("[tunnel] 목록 복원 실패")

    def _start_dashboard(self) -> "subprocess.Popen | None":
        """Streamlit dashboard를 시작한다."""
        import subprocess as _sp
        from core.config.runtime_config import get_db_root_dir

        cfg = load_cfg()
        dashboard_cfg = cfg.get("dashboard") if isinstance(cfg, dict) else None
        dashboard_cfg = dashboard_cfg if isinstance(dashboard_cfg, dict) else {}
        port = self._coerce_int(dashboard_cfg.get("port", 8501), 8501)
        if getattr(sys, "frozen", False):
            dashboard_exe = Path(sys.executable).parent / "engram-dashboard.exe"
            if not dashboard_exe.is_file():
                log.warning("[dashboard] sidecar 없음: %s", dashboard_exe)
                return None
            cmd = [str(dashboard_exe), "--port", str(port)]
            cwd = str(Path(sys.executable).parent)
        else:
            py = _find_mcp_python()
            if not py:
                log.warning("[dashboard] Python을 찾을 수 없어 시작 스킵")
                return None
            script = (PROJECT_ROOT / "scripts" / "engram_dashboard.py").resolve()
            if not script.exists():
                log.warning("[dashboard] 스크립트 없음: %s", script)
                return None
            streamlit_exe = Path(py).parent / "streamlit"
            if streamlit_exe.exists() or Path(str(streamlit_exe) + ".exe").exists():
                cmd = [str(streamlit_exe), "run", str(script), "--server.headless", "true", "--server.port", str(port)]
            else:
                cmd = [py, "-m", "streamlit", "run", str(script), "--server.headless", "true", "--server.port", str(port)]
            cwd = str(script.parent.parent)

        try:
            env = os.environ.copy()
            env["ENGRAM_DB_DIR"] = get_db_root_dir()
            log_path = Path.home() / ".engram" / "dashboard.log"
            log_fh = open(str(log_path), "a", encoding="utf-8")
            proc = _sp.Popen(
                cmd,
                env=env,
                cwd=cwd,
                stdout=log_fh,
                stderr=log_fh,
                creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0),
            )
            self._assign_service_child(proc, "dashboard")
            log.info("[dashboard] 시작 PID=%d", proc.pid)
            return proc
        except Exception as exc:
            log.warning("[dashboard] 시작 실패: %s", exc)
            return None

    @staticmethod
    def _is_dashboard_enabled(cfg: dict | None = None) -> bool:
        if cfg is None:
            cfg = load_cfg()
        dashboard_cfg = cfg.get("dashboard") if isinstance(cfg, dict) else None
        if not isinstance(dashboard_cfg, dict):
            return True
        return bool(dashboard_cfg.get("enabled", True))

    def _start_kg_watcher(self) -> "subprocess.Popen | None":
        """MCP server 준비 완료 후 kg_watcher를 overlay 자식 프로세스로 시작한다."""
        import subprocess as _sp

        # frozen 번들: 같은 exe 를 `--role kg-watcher` 로 재실행. 소스: conda python 으로 스크립트 실행.
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--role", "kg-watcher"]
            cwd = str(PROJECT_ROOT)
        else:
            py = _find_mcp_python()
            if not py:
                log.warning("[kg_watcher] Python을 찾을 수 없어 시작 스킵")
                return None
            script = (PROJECT_ROOT / "scripts" / "kg" / "kg_watcher.py").resolve()
            if not script.exists():
                log.warning("[kg_watcher] 스크립트 없음: %s", script)
                return None
            cmd = [py, str(script)]
            cwd = str(script.parent.parent.parent)

        try:
            log_path = Path.home() / ".engram" / "kg-watcher.log"
            log_fh = open(str(log_path), "a", encoding="utf-8")
            proc = _sp.Popen(
                cmd,
                cwd=cwd,
                stdout=log_fh,
                stderr=log_fh,
                creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0),
            )
            self._assign_service_child(proc, "kg-watcher")
            log.info("[kg_watcher] 시작 PID=%d", proc.pid)
            return proc
        except Exception as exc:
            log.warning("[kg_watcher] 시작 실패: %s", exc)
            return None

    def restart(self):
        """overlay 프로세스를 재시작한다 (자신을 재실행)."""
        self._cancel_pending_external_menu_activation()
        self.character._dismiss_context_menu()
        self._quit_reason = "restart_request"
        # A restart should put the user back where they were. The renderer
        # handshake always starts collapsed, so hand the next process a
        # one-shot note instead of changing what a fresh connection does.
        try:
            expanded = getattr(self, "_presentation_mode", "full") == "full"
            update_overlay_state(
                lambda state: state.update({"restore_presentation": "full" if expanded else "launcher"})
            )
        except Exception:
            log.debug("[overlay] presentation restore note skipped", exc_info=True)
        log.info("[overlay] 재시작 요청")
        if getattr(sys, "frozen", False):
            cmd = [sys.executable]
        else:
            entrypoint = (PROJECT_ROOT / "engram_overlay_entry.py").resolve()
            cmd = [sys.executable, str(entrypoint)]
        cwd = str(PROJECT_ROOT)

        # root.after() 는 root.destroy() 시 취소되므로 threading.Timer 사용
        def _spawn():
            # Deliberately NOT assigned to the service job (see _assign_service_child).
            subprocess.Popen(cmd, cwd=cwd)

        threading.Timer(0.5, _spawn).start()
        self.request_quit()

    def request_quit(self):
        """다른 스레드에서도 안전하게 종료를 요청한다."""
        try:
            self.root.after(0, self.quit)
        except Exception:
            self.quit()

    def open_settings(self):
        """설정 GUI 창을 열고 저장 후 config를 다시 로드한다.

        A replace renderer can report its menu dismissal on ButtonPress while
        the host-owned Settings command is about to run.  Settings is a host
        action, not a renderer click: invalidate that one-shot recovery before
        creating (or refocusing) the Settings Toplevel so closing it cannot
        later activate an input bubble.
        """
        self._cancel_pending_external_menu_activation()
        self._settings_active = True

        def settings_closed() -> None:
            # A late renderer message must not survive Settings and activate a
            # bubble after the user returns to the overlay.
            self._settings_active = False
            self._cancel_pending_external_menu_activation()

        try:
            open_settings(
                self.root,
                on_saved=self._reload_config,
                on_closed=settings_closed,
                on_get_ollama_models=_get_ollama_model_list_snapshot,
                on_reload_ollama_models=_reload_ollama_models,
                tunnels=self._tunnels,
            )
        except Exception:
            self._settings_active = False
            raise

    def check_update(self):
        """'업데이트 확인' 메뉴 항목: 최신 릴리스를 조회하고 필요하면 설치를 진행한다."""
        from .update_check import check_for_update

        check_for_update(self.root, parent=self.root)

    def _reload_config(self):
        """설정 저장 후 overlay config를 다시 읽어 반영한다."""
        # CharacterOverlay owns image/profile caches, so saving from the GUI must
        # replace them now rather than waiting for the filesystem watcher tick.
        if not self.character.reload_config():
            log.warning("[overlay] settings reload rejected; keeping last good runtime configuration")
            return
        cfg = load_cfg()
        presentation_only=_bubble_presentation_only_change(getattr(self,'_runtime_config_snapshot',None),cfg)
        self._runtime_config_snapshot=deepcopy(cfg)
        if getattr(self, '_session_stack', None) is not None:
            self._session_stack.update_theme()
        ext = ((cfg.get("overlay") or {}).get("external_renderer") or {}) if isinstance(cfg.get("overlay"), dict) else {}
        self._overlay_events.set_selection(
            str(ext.get("selected_renderer_id") or "") if isinstance(ext, dict) else "",
            str(ext.get("mode") or "observer") if isinstance(ext, dict) else "observer",
        )
        new_provider = get_cli_provider(cfg)
        self._chat_mode = get_chat_mode(cfg)
        self.character.set_flip(get_flip_horizontal(cfg))
        # 터널 목록/자동 여부 변경을 즉시 반영한다.
        self._apply_tunnels()
        # 기존 세션은 시작 시점 컨텍스트(페르소나/권한 수준)를 유지하므로,
        # 설정 저장 후에는 세션을 닫아 다음 채팅에서 최신 설정을 적용한다.
        if not presentation_only:self.chat.kill()
        if not presentation_only and self._bubble_session is not None:
            previous=self._bubble_session
            stopped=previous.stop()
            native=getattr(self,'_native_bubble_host',None)
            if stopped is True and native is not None:native.provider_stopped(previous)
            self._bubble_session = None
        # Config reload must preserve legacy claude-code + ollama_model routing.
        if not presentation_only:self._set_provider_model(new_provider, None if new_provider == "claude-code" else get_cli_model(new_provider, cfg))

        # 말풍선 색상 테마 등 — 재시작 없이 바로 반영(안 그러면 다음 프로세스 재시작까지 안 보임).
        bubble_cfg = get_bubble_cfg(cfg)
        native=getattr(self,'_native_bubble_host',None)
        if native is not None:native.update_cfg(bubble_cfg,terminal_cfg=cfg.get('terminal') or {})
        self._bubble_manager.update_cfg(bubble_cfg)
        self._bubble_input.update_cfg(bubble_cfg)
        self._publish_external_size("config_reload")

        if self._is_dashboard_enabled(cfg):
            if self._dashboard_proc is None or self._dashboard_proc.poll() is not None:
                self._dashboard_proc = self._start_dashboard()
        else:
            self._terminate_managed_process("_dashboard_proc", "dashboard", "dashboard")

        # 능동적 상주 설정 반영 + 모드에 따라 루프 on/off.
        init_cfg = bubble_cfg.get("initiative") if isinstance(bubble_cfg, dict) else None
        self._initiative.update_cfg(init_cfg if isinstance(init_cfg, dict) else {})
        if self._chat_mode == "bubble":
            self._initiative.start()
        else:
            self._initiative.stop()

    def get_cli_provider(self) -> str:
        return self._cli_provider

    def get_cli_model(self, provider: str) -> str:
        return get_cli_model(provider)

    def set_cli_provider(self, provider: str):
        """character overlay 우클릭 등 외부 콜백 호환용."""
        self._set_provider_model(provider, None)

    def _set_provider_model(self, provider: str, model: str | None):
        """provider와 ollama_model을 원자적으로 업데이트한다.
        model=None 이면 현재 모델 유지, model='' 이면 클리어.
        """
        normalized = set_cli_provider(provider, sync_user=True)
        if model is not None:
            set_cli_model(normalized, model, sync_user=True)
            # Empty model is the explicit "claude (direct)" menu choice.  Clear
            # the historic fallback too; otherwise it would silently route local.
            if normalized == "claude-code" and model == "":
                self._ollama_model = set_ollama_model("", sync_user=True)
            if normalized in {"ollama", "claude-code-ollama"}:
                self._ollama_model = set_ollama_model(model, sync_user=True)
        self._cli_provider = normalized
        self.chat.set_provider(normalized)
        try:
            self.tray.title = f"engram overlay ({normalized})"
        except Exception:
            pass
        log.info("[overlay] provider=%s model=%s", normalized, model)

    def toggle_chat(self):
        if self._chat_mode == "bubble":
            self._toggle_bubble_input()
        else:
            self._ensure_tui_mode()
            x, y, w, h = self._get_bubble_anchor_rect()
            self.chat.show_at_overlay(x, y, w, h)

    def _get_bubble_anchor_rect(self) -> tuple[int, int, int, int]:
        """Resolve one shared bubble session's visual source on every layout."""
        if self._overlay_events.mode == "replace":
            return self.character.get_phys_rect()
        if self._bubble_anchor == "observer" and self._observer_rect is not None:
            return self._observer_rect
        return self.character.get_bundled_phys_rect()

    def _get_native_bubble_anchor_rect(self) -> tuple[int, int, int, int]:
        """Native Tauri windows need the physical counterpart of Tk anchor geometry."""
        return logical_rect_to_physical(self._get_bubble_anchor_rect())

    def _publish_external_size(self, reason: str) -> None:
        """Offer the current physical character size only to opted-in replace renderers."""
        if self._overlay_events.mode != "replace" or not self._overlay_events.supports("overlay.set_size"):
            return
        # get_phys_rect() intentionally becomes the renderer's latest geometry
        # after hide_for_external_renderer(). Settings must instead use the
        # freshly recalculated bundled dimensions as its authoritative target.
        _x, _y, width, height = self.character.get_bundled_phys_rect()
        payload = {"width": max(1, int(width)), "height": max(1, int(height))}
        log.info("[overlay-api] requesting replace renderer size=%sx%s reason=%s", payload["width"], payload["height"], reason)
        self._overlay_events.publish("overlay.set_size", "idle", payload)

    def _set_presentation(self, mode: str) -> None:
        """UI-only launcher/full switch; never stops the overlay backend."""
        if mode not in {"launcher", "full"}:
            return
        presentation_replace = (
            self._overlay_events.mode == "replace"
            and self._overlay_events.supports("overlay.presentation")
        )
        if presentation_replace and mode == "launcher" and getattr(self, "_presentation_mode", None) == "launcher":
            return
        self._presentation_mode = mode
        if mode == "launcher":
            if presentation_replace:
                # Latch and notify the connected renderer before any host-side geometry,
                # nudge, or window work can yield late renderer pointer input.
                self._begin_external_hide()
            self.character.snapshot_launcher_anchor()
            self._dismiss_popup_conversation()
        else:
            self.character.capture_launcher_expand_anchor()
        if presentation_replace:
            if mode == "launcher":
                # The renderer still owns the pixels until its hidden ack. The
                # timeout restores an escape hatch if a broken renderer never
                # acknowledges, but pointer input stays latched until a real ack.
                pass
            else:
                self._cancel_external_hide_timeout()
                self._external_renderer_hiding = False
                # Renderer x/y is stale across launcher moves; retain only its
                # last acknowledged/persisted physical dimensions. On a first
                # run CharacterOverlay safely falls back to bundled dimensions.
                _old_x, _old_y, width, height = self.character.get_presentation_rect("full")
                x, y, _width, _height = self.character.launcher_full_target((width, height))
                self._overlay_events.publish("overlay.set_position", "idle", {"x": x, "y": y})
                self._overlay_events.publish("overlay.show", "idle", {})
            return
        if mode == "launcher":
            if not getattr(self.character, 'begin_native_collapse', lambda: False)():
                self.character.show_launcher()
        else:
            self.character.show_full()

    def _cancel_external_hide_timeout(self) -> None:
        after_id = getattr(self, "_external_hide_timeout_after", None)
        self._external_hide_timeout_after = None
        if after_id is not None:
            try:
                self.root.after_cancel(after_id)
            except Exception:
                pass

    def _reveal_launcher_after_external_hide(self) -> None:
        if getattr(self, "_external_hide_fallback_shown", False):
            return
        if getattr(self, "_launcher_hidden", False):
            return
        self._external_hide_fallback_shown = True
        self.character.restore_bundled_renderer()
        self.character.show_launcher()

    def _begin_external_hide(self) -> None:
        self._cancel_external_hide_timeout()
        self._external_renderer_hiding = True
        self._external_hide_fallback_shown = False
        self._overlay_events.publish("overlay.hide", "idle", {})

        def fallback() -> None:
            self._external_hide_timeout_after = None
            if self._presentation_mode == "launcher" and self._external_renderer_hiding:
                self._reveal_launcher_after_external_hide()

        try:
            self._external_hide_timeout_after = self.root.after(2000, fallback)
        except Exception:
            # Tests and shutdown paths may not have a live Tk interpreter. The
            # authoritative ack can still complete the transition.
            self._external_hide_timeout_after = None

    def _dismiss_popup_conversation(self) -> None:
        """Collapse only the popup conversation and child, retaining host services."""
        native=getattr(self,'_native_bubble_host',None)
        if native is not None:
            if native.defer_nudge():self._initiative.defer_active()
            native.hide()
            native.stop()
        if hasattr(self, "_bubble_manager") and self._bubble_manager.defer_nudge():
            self._initiative.defer_active()
        self._nudge_awaiting_reply = False
        self._nudge_engage_live = False
        self._pending_nudge_text = ""
        if hasattr(self, "_bubble_input"):
            self._bubble_input.hide()
        if hasattr(self, "_bubble_manager"):
            self._bubble_manager.clear_all()
        if hasattr(self, "_bubble_history"):
            self._bubble_history.hide()
        self._bubble_turn_active = False
        session = getattr(self, "_bubble_session", None)
        if session is not None:
            # Detach first: a cleanup completion must never clear a newer
            # session created while the launcher is already responsive again.
            self._bubble_session = None
            retire = getattr(session, 'retire_state', None)
            if retire is not None:
                retire()
            self._cleanup_bubble_session_async(session)

    def _cleanup_bubble_session_async(self, session: object) -> None:
        """Cancel and reap one popup provider session without blocking Tk."""
        lock = getattr(self, "_bubble_session_cleanup_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._bubble_session_cleanup_lock = lock
        cleaning = getattr(self, "_bubble_sessions_cleaning", None)
        if cleaning is None:
            cleaning = set()
            self._bubble_sessions_cleaning = cleaning
        session_key = id(session)
        with lock:
            if session_key in cleaning:
                return
            cleaning.add(session_key)

        def stop_and_reap() -> None:
            try:
                stopped=session.stop()
                native=getattr(self,'_native_bubble_host',None)
                if stopped is True and native is not None:
                    self.root.after(0,lambda:native.provider_stopped(session))
            except Exception:
                log.exception("[overlay] launcher collapse bubble session stop failed")
            finally:
                with lock:
                    cleaning.discard(session_key)

        threading.Thread(
            target=stop_and_reap,
            # BubbleSession.stop() is bounded. Keep this non-daemon so process
            # exit cannot abandon popup-provider cleanup midway and orphan it.
            daemon=False,
            name="overlay-bubble-session-reaper",
        ).start()

    def hide_launcher_to_tray(self) -> None:
        """Withdraw only the launcher UI; the backend and session remain alive."""
        if self._presentation_mode != "launcher":
            return
        self._launcher_hidden = True
        self.character._hide_launcher_tooltip()
        self.root.withdraw()
        try:
            self.tray.update_menu()
        except Exception:
            pass

    def show_launcher_from_tray(self) -> None:
        """Restore the persisted host-owned launcher without restarting anything."""
        self._launcher_hidden = False
        try:
            self.tray.update_menu()
        except Exception:
            pass
        if self._presentation_mode != "launcher":
            self._set_presentation("launcher")
            return
        self.character.restore_bundled_renderer()
        self.character.show_launcher()

    def _select_bubble_anchor(self, source: str) -> None:
        if source == "observer" and self._observer_rect is None:
            return
        if source != "observer":
            self._active_observer_id = None
        self._bubble_anchor = source
        native=getattr(self,'_native_bubble_host',None)
        if native is not None:native.refresh_positions()
        # Reflow existing speech/thought bubbles as well as the next input.
        if hasattr(self, "_bubble_manager"):
            self._bubble_manager.refresh_positions()
        if hasattr(self, "_bubble_input"):
            self._bubble_input.refresh_position()
        if hasattr(self, "_bubble_history"):
            self._bubble_history.refresh_position()

    def _hotkey_chat(self):
        if self._chat_mode == "bubble":
            self._toggle_bubble_input()
        else:
            self._ensure_tui_mode()
            self.chat.show_at_cursor()

    def _ensure_tui_mode(self) -> None:
        """TUI 세션을 열기 전, 같은 scope_key="overlay"를 쓰는 bubble 세션을 먼저 정리한다."""
        native=getattr(self,'_native_bubble_host',None)
        if native is not None:native.hide();native.stop()
        if self._bubble_session is not None:
            previous=self._bubble_session
            stopped=previous.stop()
            if stopped is True and native is not None:native.provider_stopped(previous)
            self._bubble_session = None

    def _ensure_bubble_session(self) -> None:
        """bubble 세션을 열기 전, 같은 scope_key="overlay"를 쓰는 TUI 세션을 먼저 정리한다.

        세션 자체는 캐릭터를 처음 클릭할 때 지연 기동한다(TUI가 클릭해야 wt를 띄우는 것과 동일한 철학).
        """
        self.chat.kill()
        if self._bubble_session is not None and self._bubble_session.is_alive():
            return
        if self._bubble_session is not None:
            previous=self._bubble_session
            stopped=previous.stop()
            native=getattr(self,'_native_bubble_host',None)
            if stopped is False:raise RuntimeError('previous bubble provider has not stopped')
            if stopped is True and native is not None:native.provider_stopped(previous)
            self._bubble_session = None
        cfg = load_cfg()
        bubble_cfg = get_bubble_cfg(cfg)
        workdir = str(get_workdir(cfg))
        provider='codex' if get_cli_provider(cfg)=='codex' else 'claude'
        resume_id = get_bubble_session_id(provider)
        saved_title = get_bubble_title_metadata(resume_id,provider)
        title_owner = object()
        claim_bubble_title_owner(title_owner)
        state = None
        if getattr(getattr(self, '_stm_server', None), 'listening', False):
            state = BubbleStateController(self._session_registry, resume_session_id=resume_id,
                                         saved_title=saved_title,provider=provider)
        self._bubble_state = state

        def dispatch(callback, argument):
            owner_at_enqueue = state.session_id if state is not None else None
            def deliver():
                if self._bubble_session is session and (state is None or state.session_id == owner_at_enqueue):
                    callback(argument)
            self.root.after(0, deliver)

        def persist_session_id(sid):
            if self._bubble_session is session:
                set_bubble_session_id(sid,provider)
                return True
            return False

        def request_approval(request):
            def deliver():
                if request.future.done():
                    return
                if self._bubble_session is not session:
                    request.deny('Session detached')
                    return
                try:
                    native=getattr(self,'_native_bubble_host',None)
                    if native is not None and native.shell.is_ready:native.show_approval(request)
                    else:self._bubble_manager.show_approval_request(request)
                except Exception:
                    request.deny('Approval UI unavailable')
                    log.exception('Bubble approval UI failed')
            self.root.after(0, deliver)

        manager=BubbleSessionManager
        if provider=='codex':
            from .bubble.codex_session import CodexBubbleSession
            manager=CodexBubbleSession
        session = manager(
            cwd=workdir,
            env_overrides={"ENGRAM_SCOPE_KEY": CONTINUUM_SCOPE, "ENGRAM_CLI_PROVIDER": "codex" if provider=='codex' else "claude-code"},
            permission_level=get_permission_level(cfg),
            on_event=lambda ev: dispatch(self._on_bubble_event, ev),
            on_approval_request=request_approval,
            resume_session_id=resume_id,
            on_session_id=persist_session_id,
            state_controller=state,
            on_title_checkpoint=lambda checkpoint: self._checkpoint_bubble_title(session, state, checkpoint),
            stm_bridge=StmBridge(scope_key=CONTINUUM_SCOPE),
            # 확장 사고 예산 — 생각풍선에 실제 추론 텍스트를 보여주기 위함(0이면 끔).
            thinking_tokens=int(bubble_cfg.get("thinking_tokens", 2000)),
            # TUI 셔임과 동일하게 auto_inject와 무관하게 항상 부트스트랩 지시문을 덧댄다 —
            # 그래야 기본 chat_mode(bubble)로 시작하는 신규 사용자도 튜토리얼 안내를 받는다.
            bootstrap_prompt=bubble_bootstrap_prompt(
                workdir,
                caller="Codex" if provider == 'codex' else "claude-code",
            ),
        )
        self._bubble_session = session
        session._title_owner = title_owner
        try:
            session.start()
        except Exception:
            session.retire_state()
            self._bubble_session = None
            raise

    def _ensure_native_bubble_host(self):
        """Create the private shell lazily; creation alone never opens composer."""
        if getattr(self,'_native_bubble_failed',False):return None
        native=getattr(self,'_native_bubble_host',None)
        if native is None:
                from .bubble.native_host import NativeBubbleHost
                def session():
                    self._ensure_bubble_session()
                    return self._bubble_session
                def fallback(code):
                    self._native_bubble_failed=True
                    log.warning('[bubble] native renderer unavailable: %s',code)
                    if native.composer_visible:
                        def submit_recovery(text):
                            import uuid
                            native.action({'action_id':uuid.uuid4().hex,'action':'submit',
                                'request_id':uuid.uuid4().hex,'payload':{'text':text,'attachments':[]}})
                        self._bubble_input.show(on_submit=submit_recovery,on_close=native.hide)
                def reply(token):
                    self._bubble_last_activity=time.monotonic()
                    self._nudge_engage_live=self._initiative.has_pending_outcome()
                    self._nudge_awaiting_reply=True
                    self._pending_nudge_text=self._initiative.active_nudge_text()
                    self._native_nudge_context_claimed=False
                    self._native_reply_token=token
                def defer():
                    self._on_nudge_input_closed()
                native=NativeBubbleHost(schedule=self.root.after,get_session=session,
                    get_anchor=self._get_native_bubble_anchor_rect,
                    on_dispatch=lambda text:self._on_bubble_submit(text,send_provider=False),
                    on_history=lambda:self._bubble_history.show(),
                    on_activity=self._on_bubble_input_activity,on_fallback=fallback,
                    on_nudge_reply=reply,on_nudge_defer=defer,on_nudge_ignored=self._initiative.notify_ignored,
                    on_nudge_accepted=self._native_nudge_accepted,on_composer_closed=self._on_nudge_input_closed,
                    cfg=get_bubble_cfg(load_cfg()),terminal_cfg=(load_cfg().get('terminal') or {}))
                self._native_bubble_host=native
        return native

    def _toggle_bubble_input(self) -> None:
        if not getattr(self,'_native_bubble_failed',False):
            native=self._ensure_native_bubble_host()
            if native is None:return
            if native.composer_visible:native.hide()
            else:
                self._bubble_manager.clear_all();self._bubble_input.hide()
                native.show();self._mark_overlay_engaged()
            return
        # 캐릭터를 옮긴 뒤 다시 클릭한 경우 — 이전 응답의 말풍선/생각풍선이 아직 떠 있다면
        # 캐릭터의 새 위치를 따라가게 다시 배치한다(콘텐츠 이벤트 없이는 저절로 안 움직임).
        self._bubble_manager.refresh_positions()
        if self._bubble_input.is_showing():
            self._bubble_input.hide()
            return
        self._ensure_bubble_session()
        self._bubble_manager.begin_input()
        # 클릭으로 입력창을 열 때, 페이드로 사라진 마지막 교환(응답 +/- 질문 에코)을
        # 되살려서 "방금 뭐였지" 를 바로 다시 볼 수 있게 한다.
        self._bubble_manager.replay_last(include_echo=False)
        self._bubble_input.show(on_submit=self._on_bubble_submit)
        self._mark_overlay_engaged()

    def _on_bubble_submit(self, text: str, *, send_provider: bool = True) -> None:
        self._bubble_semantic = None
        # 내 메시지는 입력창이 있던 자리에 "에코 말풍선"으로 잠깐 남긴다(응답과 별개).
        # 응답 말풍선은 입력창과 무관하게 자기 위치(마지막 드래그 위치 또는 캐릭터 옆
        # 상단 기본)에 별도로 뜬다 — 내 입력이 응답으로 출력되는 것처럼 보이던 문제 해결.
        self._bubble_last_activity = time.monotonic()
        # Submitting keeps the conversation in front for the whole answer; the
        # foreground window is the app the user typed from, not the overlay.
        self._mark_overlay_engaged()
        # InputBar normally ended the override before invoking us. Keep direct
        # callers safe, then enter generation without reusing the old input
        # transient that mutated work_state as a side effect.
        if self._bubble_is_selected():
            self.character.set_input_active(False)
            self._overlay_events.publish("conversation.input_submitted", "input")
            self._overlay_events.publish("generation.started", "generating")
            self.character.set_sprite_state("generating")
        self._bubble_turn_active = True  # 턴 시작 — 응답이 끝날(turn_end/error/result) 때까지 발화 억제
        # 자율발화에 대한 답장일 때만 engaged 로 친다. 예전엔 모든 입력에서 무조건
        # notify_engaged 를 불렀는데, 그러면 자율발화와 무관한 평소 대화가 백오프를
        # 계속 0 으로 되돌려서 "무시가 쌓이면 뜸해진다"는 규칙이 사실상 죽어 있었다.
        if self._nudge_awaiting_reply:
            self._nudge_awaiting_reply = False
            if self._nudge_engage_live:
                self._initiative.notify_engaged()
            else:
                self._initiative.notify_late_engaged()
        if send_provider:
            self._bubble_manager.show_echo(text, self._bubble_input.get_last_rect())
            self._bubble_manager.show_user_message(text)
        if send_provider and self._bubble_session is not None:
            self._bubble_session.send(text)

    def _on_bubble_input_activity(self, active: bool) -> None:
        """Publish metadata-only typing activity and mirror it in the bundled sprite."""
        if not self._bubble_is_selected():
            return
        self.character.set_input_active(active)
        self._overlay_events.publish(
            "conversation.input_active" if active else "conversation.input_idle",
            "input" if active else "idle",
        )

    def _on_bubble_event(self, ev: dict) -> None:
        """세션 이벤트를 렌더러로 넘기면서, initiative 발화 판정에 필요한 상태
        (마지막 활동 시각 + 턴 진행 여부)를 갱신한다."""
        native=getattr(self,'_native_bubble_host',None)
        native_active=native is not None and not getattr(self,'_native_bubble_failed',False)
        if native is not None and ev.get('request_key') and not native.handle_event(ev):return
        self._bubble_last_activity = time.monotonic()
        kind = ev.get("kind") if isinstance(ev, dict) else None
        if kind in ("turn_end", "error", "result"):
            self._bubble_turn_active = False
        self._initiative.feed_event(ev)
        if not native_active:self._bubble_manager.handle_event(ev)
        from .event_api import event_for_bubble
        owner = getattr(self, '_bubble_state', None)
        semantic = event_for_bubble(ev)
        if owner is not None and semantic is not None:
            self._bubble_semantic = (f'{getattr(owner, "provider", "claude")}:{owner.session_id}', semantic)
        try:
            self._refresh_session_stack(schedule=False)
            selected = getattr(self, '_session_selection', None)
            waiting = selected is not None and selected.selected_row() is not None and selected.selected_row()['state'] == 'needs_input'
            publish_terminal = True
            if (kind == 'turn_end' and not ev.get('is_error') and owner is not None
                    and getattr(getattr(self, '_stm_server', None), 'listening', False)
                    and selected is not None):
                row = selected.selected_row()
                token = (row['key'], row.get('state_since')) if row else None
                publish_terminal = (row is not None and row['key'] == f'{getattr(owner, "provider", "claude")}:{owner.session_id}'
                    and row['state'] == 'ready' and self._session_stack.presentation.state(row) == 'ready'
                    and token != getattr(self, '_bubble_completion_semantic_token', None))
                if publish_terminal:
                    self._bubble_completion_semantic_token = token
            if self._bubble_is_selected() and not waiting and publish_terminal:
                self._overlay_events.publish_bubble(ev)
                self.character.handle_bubble_event(ev)
        except Exception:
            log.debug("[overlay] character state event skipped", exc_info=True)

    def _init_session_stack(self) -> None:
        self._session_selection = SessionSelection()
        self._session_stack = SessionStackWidget(self.root,
            selection=self._session_selection, on_change=lambda: self._refresh_session_stack(schedule=False),
            on_rename=self._rename_session_label)
        self._session_stack_after = None
        self._session_character_signature = None
        self._refresh_session_stack()

    def _rename_session_label(self, key, label):
        if not getattr(self._stm_server, 'listening', False):
            return False
        bubble = getattr(self, '_bubble_state', None)
        if bubble is not None and key == f'{getattr(bubble, "provider", "claude")}:{bubble.session_id}':
            changed = bubble.set_label(label)
        else:
            changed = self._session_registry.set_label(key, label)
        if changed:
            self._refresh_session_stack(schedule=False)
        return changed

    def _bubble_is_selected(self) -> bool:
        selection = getattr(self, '_session_selection', None)
        if selection is None or not getattr(getattr(self, '_stm_server', None), 'listening', False):
            return True
        state = getattr(self, '_bubble_state', None)
        return state is not None and selection.selected_key == f'{getattr(state, "provider", "claude")}:{state.session_id}'

    def _session_stack_anchor(self):
        """Only visible character pixels anchor the persistent monitor, never a launcher."""
        character = self.character
        if self._overlay_events.mode == 'replace' and getattr(character, '_external_rect', None) is not None:
            if self._overlay_events.supports('overlay.presentation') and (
                    getattr(self, '_presentation_mode', 'full') == 'launcher'
                    or not getattr(self, '_external_renderer_visible', False)):
                return None
            return character.get_phys_rect()
        if (getattr(self, '_presentation_mode', 'full') == 'launcher'
                or getattr(character, '_launcher_canvas', None) is not None
                or not character.root.winfo_viewable()):
            return None
        return character.get_bundled_phys_rect()

    def _checkpoint_bubble_title(self, session=None, state=None, checkpoint=None):
        session = session or getattr(self, '_bubble_session', None)
        state = state or getattr(self, '_bubble_state', None)
        if (session is None or state is None or not hasattr(state, 'title_checkpoint')
                or getattr(self, '_bubble_session', None) is not session
                or getattr(self, '_bubble_state', None) is not state):
            return
        checkpoint = checkpoint if checkpoint is not None else state.title_checkpoint()
        if checkpoint is None:
            return
        signature, metadata = checkpoint
        def current():
            return (getattr(self, '_bubble_session', None) is session
                    and getattr(self, '_bubble_state', None) is state
                    and state.session_id == signature[0]
                    and state._confirmed_provider_id == signature[1])
        state.accept_title_checkpoint(checkpoint, lambda: set_bubble_title_metadata(
            signature[1], metadata,
            owner=getattr(session, '_title_owner', None), is_current=current,provider=getattr(state,'provider','claude')))

    def _refresh_native_session_semantics(self, row, state):
        """Selected-only ordered native tool presentation, with a bounded dwell."""
        from collections import deque
        key = row['key'] if row else None
        changed = key != getattr(self, '_native_semantic_key', None)
        self._native_semantic_key = key
        batch = self._session_registry.consume_native_semantics(
            key, row['state'] if row else None, selection_changed=changed)
        if changed or state != 'working':
            self._native_semantic_pending = deque(maxlen=128)
            self._native_semantic_hold_until = 0.0
            self._native_display_category = None
            self._native_display_hint = None
        if state != 'working' or not batch:
            return  # Permission/Stop/idle preempt dwell; normal state handles completion once.
        base_hint = ('thought' if row.get('agent_name') in ('Claude', 'Codex')
                     and row.get('provider') == 'mcp' else 'generating')
        self._overlay_events.set_generation_display_hint(base_hint)
        now = time.monotonic()
        pending = getattr(self, '_native_semantic_pending', None)
        if pending is None:
            pending = self._native_semantic_pending = deque(maxlen=128)
        for event in batch['events']:
            if event['type'] in ('generation.started', 'tool.started', 'tool.completed', 'tool.failed'):
                pending.append((event['_expires_at'], event))
        while pending and now >= pending[0][0]:
            pending.popleft()
        if now < getattr(self, '_native_semantic_hold_until', 0.0):
            return
        while pending:
            _, event = pending.popleft()
            kind, category = event['type'], event['category']
            hint = ('error' if kind == 'tool.failed' else
                    'memory' if category == 'read' else category if category in ('search', 'memory') else
                    base_hint if category is None else 'generating')
            if kind == 'tool.failed' and not batch['active_category']:
                # Reset durable work before the error transient; failure does
                # not imply another generation started. Any surviving tool
                # category is restored by its queued observed tool.started.
                self.character.set_sprite_state(base_hint)
                if base_hint == 'thought':
                    self._overlay_events.select_session_state('working', work_hint=base_hint)
                else:
                    self._overlay_events.select_session_state('working')
            getattr(self.character, 'set_native_tool_category', lambda _category: None)(category)
            self.character.set_sprite_state(hint, transient=kind == 'tool.failed')
            self._overlay_events.publish(kind, hint, {'category': category} if category else {})
            self._native_display_category = category if kind == 'tool.started' else None
            self._native_display_hint = base_hint if kind == 'tool.failed' else hint
            if kind == 'tool.started':
                self._native_semantic_hold_until = now + .18
                return  # Fast pre/post pairs must be visible across Tk frames.
        category = batch['active_category']
        hint = ('memory' if category == 'read' else category if category in ('search', 'memory') else
                base_hint if category is None else 'generating')
        if (changed or category != getattr(self, '_native_display_category', None)
                or hint != getattr(self, '_native_display_hint', None)):
            getattr(self.character, 'set_native_tool_category', lambda _category: None)(category)
            self.character.set_sprite_state(hint)
            if category:
                self._overlay_events.publish('tool.started', hint, {'category': category})
            else:
                if base_hint == 'thought':
                    self._overlay_events.select_session_state('working', work_hint=base_hint)
                else:
                    self._overlay_events.select_session_state('working')
            self._native_display_category = category
            self._native_display_hint = hint

    def _refresh_session_stack(self, schedule=True) -> None:
        if getattr(self, '_quitting', False) or not hasattr(self, '_session_stack'):
            return
        if schedule:
            self._session_stack_after = None
        try:
            native=getattr(self,'_native_bubble_host',None)
            if native is not None and native.visible:
                anchor=self._get_bubble_anchor_rect()
                if anchor!=getattr(self,'_native_last_anchor',None):
                    self._native_last_anchor=anchor
                    native.refresh_positions()
            self._checkpoint_bubble_title()
            listening = getattr(getattr(self, '_stm_server', None), 'listening', False)
            self._session_stack.update_rows(self._session_registry.snapshot() if listening else [])
            row = self._session_selection.selected_row()
            self._overlay_events.publish_session_stack(self._session_selection.rows, self._session_selection.selected_key)
            state = self._session_stack.presentation.state(row)
            signature = (row['key'] if row else None, state,
                         row.get('state_since') if row and row['state'] == 'ready' else None)
            if signature != getattr(self, '_session_character_signature', None):
                self._session_character_signature = signature
                self.character.set_selected_session_state(state)
                self._overlay_events.select_session_state(state)
                semantic = getattr(self, '_bubble_semantic', None)
                if state == 'working' and semantic and semantic[0] == signature[0]:
                    event_name, hint, payload = semantic[1]
                    if hint in ('thought', 'search', 'memory', 'generating'):
                        getattr(self.character, 'set_native_tool_category', lambda _category: None)(payload.get('category'))
                        self.character.set_sprite_state(hint)
                        self._overlay_events.publish(event_name, hint, payload)
            self._refresh_native_session_semantics(row, state)
            hidden = (getattr(self, '_launcher_hidden', False) or getattr(self, '_settings_active', False))
            anchor = self._session_stack_anchor()
            if hidden or not listening or self._overlay_events.owns_session_stack or anchor is None:
                self._session_stack.hide()
            elif row:
                self._session_stack.show(anchor)
        except Exception:
            log.debug('[overlay] session deck refresh skipped', exc_info=True)
        finally:
            if schedule and not getattr(self, '_quitting', False):
                self._session_stack_after = self.root.after(100, self._refresh_session_stack)

    def _restore_bundled_renderer(self) -> None:
        """Replacement failure must always return control to the bundled window."""
        self._cancel_pending_external_menu_activation()
        self._cancel_external_hide_timeout()
        self._external_renderer_hiding = False
        try:
            self.character.restore_bundled_renderer()
        except Exception:
            log.debug("[overlay-api] bundled renderer restore skipped", exc_info=True)
        finally:
            # The renderer may have disconnected after showing a bubble.  Its geometry
            # must not survive a failed restore attempt as a stale anchor.
            self._external_renderer_visible = False
            self._observer_rect = None
            self._replace_startup_geometry_pending = False
            self._select_bubble_anchor("bundled")

    def _on_bundled_pointer_event(self, action: str, payload: dict) -> None:
        """Expose host-owned pointer semantics to observer renderers."""
        if action in {"left_click", "right_click"}:
            self._select_bubble_anchor("bundled")
        if action in {"drag_move","drag_end"}:
            native=getattr(self,'_native_bubble_host',None)
            if native is not None:native.refresh_positions()
        mapping = {
            "pointer_enter": ("pointer.entered", "hover"),
            "pointer_leave": ("pointer.left", "idle"),
            "left_click": ("pointer.left_clicked", "click"),
            "right_click": ("pointer.right_clicked", "click"),
            "drag_move": ("overlay.position_changed", "idle"),
            "drag_end": ("overlay.position_changed", "idle"),
        }
        event = mapping.get(action)
        if event is not None:
            self._overlay_events.publish(event[0], event[1], payload)

    def _cancel_pending_external_menu_activation(self) -> None:
        """Cancel the one-shot replace-menu click fallback, if currently armed."""
        pending = getattr(self, "_pending_external_menu_activation", None)
        self._pending_external_menu_activation = None
        if pending is None:
            return
        for after_id in (pending.get("after_id"), pending.get("expiry_id")):
            if after_id is not None:
                try:
                    self.root.after_cancel(after_id)
                except Exception:
                    pass

    def _consume_recovered_external_menu_activation(self) -> bool:
        """Consume a fallback-fired interaction so its delayed release cannot toggle."""
        pending = getattr(self, "_pending_external_menu_activation", None)
        recovered = bool(pending and pending.get("activated"))
        self._cancel_pending_external_menu_activation()
        return recovered

    def _arm_external_menu_activation_fallback(self) -> None:
        """Activate once only when an open replace menu consumes ButtonRelease."""
        self._cancel_pending_external_menu_activation()
        pending: dict[str, object] = {"after_id": None, "expiry_id": None, "activated": False}

        def activate_if_still_pending() -> None:
            if getattr(self, "_pending_external_menu_activation", None) is not pending:
                return
            pending["after_id"] = None
            pending["activated"] = True
            if not getattr(self, "_quitting", False) and self._overlay_events.mode == "replace":
                self.character.external_activate()

            # A normal but slow click can deliver its release after the short
            # fallback delay.  Retain this one interaction briefly so that
            # release still publishes a pointer event but cannot toggle again.
            def expire_recovered_interaction() -> None:
                if getattr(self, "_pending_external_menu_activation", None) is pending:
                    self._pending_external_menu_activation = None
            try:
                pending["expiry_id"] = self.root.after(500, expire_recovered_interaction)
            except Exception:
                self._pending_external_menu_activation = None

        pending["callback"] = activate_if_still_pending
        self._pending_external_menu_activation = pending
        try:
            after_id = self.root.after(125, activate_if_still_pending)
        except Exception:
            self._pending_external_menu_activation = None
            return
        if getattr(self, "_pending_external_menu_activation", None) is pending:
            pending["after_id"] = after_id

    def _consume_presentation_restore(self) -> "str | None":
        """Read and clear the one-shot presentation note left by restart()."""
        try:
            value = get_overlay_state().get("restore_presentation")
        except Exception:
            return None
        if value is None:
            return None
        # Clear unconditionally: a note that survives its restart would expand
        # the overlay on some later, unrelated renderer connection.
        def clear(state: dict) -> None:
            state.pop("restore_presentation", None)

        try:
            update_overlay_state(clear)
        except Exception:
            log.debug("[overlay] presentation restore clear skipped", exc_info=True)
        return value if value in {"full", "launcher"} else None

    def _foreground_window(self) -> "tuple[int, int] | None":
        """(hwnd, pid) of the foreground window, or None when it cannot be read."""
        try:
            user32 = ctypes.windll.user32
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return None
            pid = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            return int(hwnd), int(pid.value)
        except Exception:
            return None

    def _note_renderer_interaction(self) -> None:
        """Record that the user just interacted with the external renderer."""
        self._renderer_interaction_at = time.monotonic()
        self._mark_overlay_engaged()

    def _mark_overlay_engaged(self) -> None:
        """The user is working with the overlay: bubbles belong in front."""
        if getattr(self, "_overlay_foreground", False):
            return
        self._overlay_foreground = True
        self._apply_overlay_foreground(True, 0)

    def _apply_overlay_foreground(self, foreground: bool, below_hwnd: int) -> None:
        """Presentation only: never let this break renderer input handling."""
        monitor = getattr(self, '_session_stack', None)
        if monitor is not None:
            # An actual focus transition may change the native topmost order.
            # The monitor only reasserts NOACTIVATE topmost; unlike bubbles it
            # never demotes, and heartbeat refresh performs no restacking.
            try:
                monitor.restack_monitor()
            except Exception:
                log.debug('[overlay] monitor ordering skipped', exc_info=True)
        for surface in (getattr(self, "_bubble_manager", None), getattr(self, "_bubble_input", None)):
            if surface is None:
                continue
            try:
                surface.set_overlay_foreground(foreground, below_hwnd)
            except Exception:
                log.debug("[overlay] foreground fan-out skipped", exc_info=True)

    def _watch_pointer_presses(self) -> None:
        """Latch mouse-button presses for the foreground poll to consume.

        GetAsyncKeyState's "pressed since the last call" low bit is documented
        as not always accurate and did not fire here at all, so this samples the
        physical down state often enough to catch a click's leading edge — the
        same technique the host already uses to dismiss its own menu.
        """
        try:
            user32 = ctypes.windll.user32
            down = any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in (0x01, 0x02))
            if down and not getattr(self, "_pointer_was_down", False):
                self._pointer_press_pending = True
            self._pointer_was_down = down
        except Exception:
            pass
        finally:
            if not self._quitting:
                self.root.after(_POINTER_WATCH_MS, self._watch_pointer_presses)

    def _pointer_pressed_since_last_poll(self) -> bool:
        """Consume the latched press, if any."""
        pressed = bool(getattr(self, "_pointer_press_pending", False))
        self._pointer_press_pending = False
        return pressed

    def _poll_overlay_foreground(self) -> None:
        """Step bubbles back when the user clicks into another application.

        The trigger is the click, not the state. Which window merely *holds* the
        foreground says nothing: submitting from an editor destroys the input
        Entry, so Windows hands the foreground straight back to that editor
        without the user asking for anything. Treating that as "another window
        is in front" pulled a finished answer behind the moment it completed,
        while treating only foreground *changes* as activation meant clicking
        the editor you submitted from did nothing, because it was already in
        front. Watching for an actual button press covers both.
        """
        try:
            current = self._foreground_window()
            clicked = self._pointer_pressed_since_last_poll()
            recent = (time.monotonic() - getattr(self, "_renderer_interaction_at", 0.0)) <= _RENDERER_FOCUS_GRACE_SEC
            if getattr(self, "_renderer_pid", None) is None:
                self._renderer_pid = self._overlay_events.replace_owner_pid()
            foreground = getattr(self, "_overlay_foreground", True)
            below = 0
            if current is None:
                pass  # Unknown: never demote on missing information.
            elif current[1] == os.getpid() or current[1] == getattr(self, "_renderer_pid", None) or recent:
                foreground = True
            elif clicked:
                # A press landed while something that is not the overlay owns
                # the foreground, so that is what the user clicked on.
                foreground, below = False, current[0]
            if foreground != getattr(self, "_overlay_foreground", None) or below:
                self._overlay_foreground = foreground
                self._apply_overlay_foreground(foreground, below)
        except Exception:
            log.debug("[overlay] foreground poll skipped", exc_info=True)
        finally:
            if not self._quitting:
                self.root.after(_FOREGROUND_POLL_MS, self._poll_overlay_foreground)

    def _drain_external_renderer_messages(self) -> None:
        """Run renderer callbacks on Tk's event loop, never on a socket thread."""
        try:
            while True:
                message = self._renderer_inbound.get_nowait()
                if message.get("type") == "_renderer.failure":
                    self._restore_bundled_renderer()
                else:
                    self._handle_external_renderer_message(message)
        except queue.Empty:
            pass
        except Exception:
            log.exception("[overlay-api] renderer message pump failed; restoring bundled renderer")
            try:
                self._restore_bundled_renderer()
            except Exception:
                log.exception("[overlay-api] bundled renderer fallback failed")
        finally:
            if not self._quitting:
                self.root.after(_RENDERER_DRAIN_MS, self._drain_external_renderer_messages)

    def _handle_external_renderer_message(self, message: dict) -> None:
        """Tk-thread handler for the small, public renderer-to-host input contract."""
        if message.get("schema_version") not in (None, 1, 2):
            return
        payload = message.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        kind = message.get("type")
        source = message.get("_renderer") if isinstance(message.get("_renderer"), dict) else {}
        source_mode = source.get("mode") or getattr(self._overlay_events, "mode", "observer")
        source_id = source.get("id")
        try:
            if kind == "_renderer.connected":
                if payload.get("mode") != "replace":
                    return
                # Identify the renderer from its own socket rather than waiting
                # for a click that may never come.
                self._renderer_pid = self._overlay_events.replace_owner_pid()
                if self._overlay_events.supports("overlay.presentation"):
                    self._presentation_mode = "launcher"
                    # Read the restart note before hiding: hiding first and
                    # expanding after makes the renderer play its exit
                    # animation and immediately reappear, which is exactly the
                    # "vanishes for a moment then comes back" flicker.
                    if self._consume_presentation_restore() == "full":
                        self._set_presentation("full")
                    else:
                        self._begin_external_hide()
                else:
                    self._replace_startup_geometry_pending = True
                    self.character.hide_for_external_renderer()
                    rect = self.character.get_phys_rect()
                    self._overlay_events.publish("overlay.set_position", "idle", {"x": rect[0], "y": rect[1]})
                    self._publish_external_size("connected")
            elif kind == "_renderer.disconnected":
                if payload.get("mode") == "replace":
                    self._renderer_pid = None
                self.character._dismiss_context_menu()
                if payload.get("mode") == "replace":
                    self._restore_bundled_renderer()
                else:
                    renderer_id = payload.get("renderer_id")
                    if isinstance(renderer_id, str):
                        getattr(self, "_observer_rects", {}).pop(renderer_id, None)
                    if (
                        self._bubble_anchor == "observer"
                        and renderer_id == getattr(self, "_active_observer_id", None)
                    ):
                        self._observer_rect = None
                        self._select_bubble_anchor("bundled")
            elif kind == "overlay.geometry_changed":
                if source_mode == "observer":
                    width, height = max(1, int(payload["width"])), max(1, int(payload["height"]))
                    x, y = int(payload["x"]), int(payload["y"])
                    rect = (x, y, width, height)
                    if isinstance(source_id, str):
                        self._observer_rects[source_id] = rect
                    if not isinstance(source_id, str) or source_id == getattr(self, "_active_observer_id", None):
                        self._observer_rect = rect
                    if self._bubble_anchor == "observer" and self._observer_rect == rect:
                        self._select_bubble_anchor("observer")
                else:
                    startup_geometry = getattr(self, "_replace_startup_geometry_pending", False)
                    rect = self.character.apply_external_geometry(
                        payload["x"], payload["y"], payload["width"], payload["height"],
                        preserve_position=startup_geometry,
                    )
                    self._replace_startup_geometry_pending = False
                    native=getattr(self,'_native_bubble_host',None)
                    if native is not None:native.refresh_positions()
                    self._overlay_events.publish(
                        "overlay.set_position", "idle", {"x": rect[0], "y": rect[1]}
                    )
            elif kind == "overlay.visibility_changed":
                # An acknowledgement is authoritative only for the currently
                # requested transition.  A delayed older ack must never move
                # either independently stored presentation window.
                visible = payload.get("visible")
                if (
                    source_mode != "replace"
                    or not self._overlay_events.supports("overlay.presentation")
                    or not isinstance(visible, bool)
                ):
                    return
                if visible and self._presentation_mode == "full":
                    self.character.hide_for_external_renderer()
                    self._external_renderer_visible = True
                elif not visible and self._presentation_mode == "launcher":
                    self._cancel_external_hide_timeout()
                    self._external_renderer_hiding = False
                    # A hide-to-tray action can race the renderer's late
                    # hidden acknowledgement. Keep it withdrawn until the
                    # explicit tray restore, while still recording the ack.
                    self._reveal_launcher_after_external_hide()
                    self._external_renderer_visible = False
            elif kind == "pointer.action":
                if getattr(self, "_external_renderer_hiding", False):
                    return
                action = payload.get("action")
                if action in {"left_click", "right_click", "drag_begin", "drag_move", "drag_end"}:
                    # Deliberate interaction only: hover crossings would let an
                    # unrelated foreground app be mistaken for the renderer.
                    self._note_renderer_interaction()
                if action == "menu_dismiss":
                    menu_was_open = (
                        source_mode == "replace"
                        and bool(getattr(self.character, "_context_menu_open", False))
                    )
                    self.character._dismiss_context_menu()
                    if menu_was_open and not getattr(self, "_settings_active", False):
                        self._arm_external_menu_activation_fallback()
                    elif menu_was_open:
                        # Settings owns focus now.  Treat a late renderer
                        # ButtonPress dismissal as non-activating noise.
                        self._cancel_pending_external_menu_activation()
                    return
                if action == "left_click":
                    if getattr(self, "_presentation_mode", "full") == "launcher":
                        self._set_presentation("full")
                        return
                    recovered_menu_click = self._consume_recovered_external_menu_activation()
                    self._overlay_events.publish("pointer.left_clicked", "click")
                    if source_mode == "observer":
                        if isinstance(source_id, str):
                            self._observer_rect = getattr(self, "_observer_rects", {}).get(source_id)
                        if self._observer_rect is None:
                            log.warning("[overlay-api] ignored observer click without geometry")
                            return
                        self._active_observer_id = source_id if isinstance(source_id, str) else None
                        self._select_bubble_anchor("observer")
                    if not recovered_menu_click:
                        self.character.external_activate()
                elif action == "right_click":
                    self._cancel_pending_external_menu_activation()
                    self._overlay_events.publish("pointer.right_clicked", "click")
                    if source_mode == "observer":
                        if isinstance(source_id, str):
                            self._observer_rect = getattr(self, "_observer_rects", {}).get(source_id)
                        if self._observer_rect is None:
                            log.warning("[overlay-api] ignored observer context click without geometry")
                            return
                        self._active_observer_id = source_id if isinstance(source_id, str) else None
                        self._select_bubble_anchor("observer")
                    self.character.external_context_menu(int(payload["screen_x"]), int(payload["screen_y"]))
                elif action == "overlay_close":
                    self._set_presentation("launcher")
                elif action == "pointer_enter":
                    self._overlay_events.publish("pointer.entered", "hover")
                elif action == "pointer_leave":
                    self._overlay_events.publish("pointer.left", "idle")
                elif action in {"drag_move", "drag_end"}:
                    self._cancel_pending_external_menu_activation()
                    if source_mode == "observer":
                        return
                    rect = self.character.get_phys_rect()
                    rect = self.character.apply_external_geometry(
                        int(payload["screen_x"]),
                        int(payload["screen_y"]),
                        rect[2],
                        rect[3],
                        persist_position=action == "drag_end",
                        presentation_mode=getattr(self, "_presentation_mode", "full"),
                    )
                    # The renderer already moves its own window synchronously.
                    # Echoing queued drag_move positions makes a fast drag jump
                    # backwards. Persist and acknowledge only the final point.
                    if action == "drag_end":
                        if getattr(self, "_presentation_mode", "full") == "full":
                            self.character.remember_launcher_relative_offset(*rect)
                        self._overlay_events.publish(
                            "overlay.set_position", "idle", {"x": rect[0], "y": rect[1]}
                        )
            elif kind == "overlay.heartbeat":
                return
        except (KeyError, TypeError, ValueError):
            log.warning("[overlay-api] invalid external renderer input: %s", kind)

    def _bubble_screen_clear(self) -> bool:
        """지금 능동 발화를 띄워도 되는가 — bubble 모드 · 입력창 닫힘 · 턴 진행 안 함 ·
        떠 있는 풍선 없음일 때만 True.

        막힌 이유가 바뀔 때만 로그로 남긴다 — 엔진 쪽 메시지는 "화면이 비어있지 않음"
        까지만 알 수 있어서, 넷 중 무엇인지는 여기서만 구분된다.
        (speech_fade:false 로 응답 풍선이 계속 떠 있으면 영구히 막히는데, 그게
        로그에 안 남으면 밖에서는 원인을 알 수 없다.)"""
        if getattr(self, "_presentation_mode", "full") == "launcher":
            reason = "런처 상태"
        elif self._chat_mode != "bubble":
            reason = f"chat_mode={self._chat_mode}"
        elif self._bubble_turn_active:
            reason = "턴 진행 중"
        elif self._bubble_input.is_showing() or bool(getattr(self,'_native_bubble_host',None) and self._native_bubble_host.composer_visible):
            reason = "입력창 열림"
        elif not self._bubble_manager.is_idle() or bool(getattr(self,'_native_bubble_host',None) and not self._native_bubble_host.is_idle()):
            reason = "떠 있는 풍선 있음(speech_fade 설정 확인)"
        else:
            reason = ""
        if reason != getattr(self, "_screen_block_reason", None):
            self._screen_block_reason = reason
            if reason:
                log.info("[overlay] 자율발화 화면 조건 미충족: %s", reason)
        return not reason

    def _initiative_show_nudge(self, text: str, engine_on_click) -> None:
        """엔진이 만든 능동 발화를 말풍선으로 렌더한다. 클릭하면 엔진에 알린 뒤(백오프
        리셋) 입력창을 열어 대화로 잇는다."""
        dwell = None
        cfg_init = getattr(self._initiative, "_cfg", {}) or {}
        try:
            dwell = int(cfg_init.get("nudge_dwell_ms")) if cfg_init.get("nudge_dwell_ms") else None
        except Exception:
            dwell = None

        def _click():
            try:
                engine_on_click()
            finally:
                self._engage_nudge()

        native=self._ensure_native_bubble_host()
        if native is not None:
            # The private shell owns the visible nudge; do not start a provider
            # or expose an input field until the user deliberately replies.
            def native_reply(token):
                engine_on_click()
                self._native_arm_nudge_reply(token)
            native.on_nudge_reply=native_reply
            native.show_nudge(text,dwell_ms=dwell)
            return
        self._bubble_manager.show_nudge(
            text, _click, dwell_ms=dwell, on_ignored=self._initiative.notify_ignored,
        )

    def _native_arm_nudge_reply(self, token=None) -> None:
        self._native_reply_token=token
        self._bubble_last_activity=time.monotonic()
        self._nudge_engage_live=self._initiative.has_pending_outcome()
        self._nudge_awaiting_reply=True
        self._pending_nudge_text=self._initiative.active_nudge_text()
        self._native_nudge_context_claimed=False

    def _native_nudge_accepted(self, token=None) -> None:
        if not self._nudge_awaiting_reply or token!=getattr(self,'_native_reply_token',None):return
        self._native_reply_token=None
        self._nudge_awaiting_reply=False
        self._pending_nudge_text=''
        if self._nudge_engage_live:self._initiative.notify_engaged()
        else:self._initiative.notify_late_engaged()

    def _engage_nudge(self) -> None:
        """자율발화 풍선(또는 답장 아이콘)을 눌렀다 — **입력창을 연다.**

        예전에는 소재별 `engage_prompt` 를 그대로 제출했고(1차), 그다음엔 입력창에
        초안으로 채웠다(2차). 둘 다 "내 의견 없이 문장이 자동 생성된다"는 같은 문제라
        결국 그 필드를 없앴다. 답장 버튼의 계약은 "눌러서 **빈** 입력창이 뜨는 것"이다.

        입력창은 **비워서** 연다. 문구를 미리 채워두는 것도 결국 "내 의견 없이 문장이
        자동 생성되는" 것이라 답장의 의미가 없다. 발화 문구는 세션에 보낼 때 앞에
        prepend 되므로(_with_nudge_context) 짧게 "응 해줘"만 써도 맥락이 통한다.

        여기서 결과를 engaged 로 확정하지 않는다. 입력창을 열어준 것뿐이고, 실제로
        보냈는지(_on_bubble_submit)와 그냥 닫았는지(_on_nudge_input_closed)를 구분해야
        "열어는 봤는데 할 말이 없더라"가 참여로 둔갑하지 않는다."""
        self._bubble_last_activity = time.monotonic()
        # 화면에 실제로 떠 있던 문구 — 프레이징을 거쳤으면 템플릿이 아니라 그 문장이다.
        nudge_text = self._initiative.active_nudge_text()
        self._ensure_bubble_session()
        self._bubble_manager.refresh_positions()
        self._bubble_manager.begin_input()
        # 열려 있던 입력창부터 닫는다. 이 hide() 는 직전 발화의 닫힘 콜백을 소비하므로
        # 반드시 _nudge_awaiting_reply 를 새 값으로 세우기 **전에** 끝나야 한다 —
        # 순서가 뒤집히면 이전 입력창이 닫히면서 방금 뜬 발화를 무응답으로 마감해버린다.
        if self._bubble_input.is_showing():
            self._bubble_input.hide()
        # 살아있는 발화(판정 대기)에 답하는 건지, 이미 판정이 끝난 지난 발화를 되살려
        # 뒤늦게 답하는 건지 구분해둔다 — 전자는 engaged, 후자는 late_engaged 로
        # 기록이 갈린다(이미 기록된 ignored 를 소급 수정하지 않기 위함).
        self._nudge_engage_live = self._initiative.has_pending_outcome()
        self._nudge_awaiting_reply = True
        self._pending_nudge_text = nudge_text
        self._bubble_input.show(
            on_submit=self._on_nudge_reply_submit,
            on_close=self._on_nudge_input_closed,
        )

    @staticmethod
    def _with_nudge_context(nudge_text: str, user_text: str) -> str:
        """세션에 보낼 첫 프롬프트 앞에 방금 건넨 말을 얹는다.

        이게 없으면 캐릭터가 A 라고 말을 걸어 사용자가 거기에 답했는데 세션은 A 를
        본 적이 없어서 맥락 없는 답을 한다 — 사용자 눈엔 "자기가 한 말을 기억 못 하는"
        것으로 보인다. 상주 세션의 첫 프롬프트에만 붙으면 되고, 이후 턴은 세션이
        스스로 이어간다."""
        nudge_text = (nudge_text or "").strip()
        if not nudge_text:
            return user_text
        return f"[방금 내가 사용자에게 먼저 건넨 말] {nudge_text}\n\n{user_text}"

    def _on_nudge_reply_submit(self, text: str) -> None:
        """자율발화를 보고 연 입력창에서 제출 — 첫 마디에만 nudge 문구를 얹는다."""
        nudge_text, self._pending_nudge_text = getattr(self, "_pending_nudge_text", ""), ""
        self._on_bubble_submit(self._with_nudge_context(nudge_text, text))

    def _on_nudge_input_closed(self) -> None:
        """자율발화를 보고 연 입력창을 아무것도 안 보내고 닫았다 — 중간 신호.
        완전한 무시보다는 약한 부정 신호로 기록된다."""
        self._pending_nudge_text = ""
        if not self._nudge_awaiting_reply:
            return
        self._nudge_awaiting_reply = False
        # 살아있는 발화만 "열어보고 무응답"으로 판정한다. 지난 발화를 되살려 봤다가
        # 그냥 닫은 경우는 이미 결과가 확정된 건이라 다시 집계하지 않는다.
        if self._nudge_engage_live:
            self._initiative.notify_acknowledged()

    def _on_initiative_outcome(self, nudge, outcome: str, shown_text: str, latency_sec: float = 0.0) -> None:
        """자율발화 하나의 결과가 확정됐다 — 여기가 "발화하고 끝"을 끊는 지점이다.

        엔진은 백오프까지만 알고, 무엇을 남길지는 전부 여기서 결정한다:
        활동 로그(집계 원장) · 참여한 호기심 해소 · 반복 무시 기록.
        어느 하나가 실패해도 나머지는 진행한다 — 부가 기록 때문에 UI 흐름이 끊기면 안 된다."""
        from overlay.bubble.initiative import ENGAGED, IGNORED, LATE_ENGAGED

        source = getattr(nudge, "source_key", "?")
        topic = getattr(nudge, "topic", "") or ""
        try:
            from core.observability.activity import log_activity

            # 형식 계약: 첫 " | " 앞은 기계 판독용 key=value 구간이고, 값에는 공백이
            # 들어가지 않는 것들만 둔다(source/outcome 은 고정 enum, latency 는 숫자).
            # topic·문구는 자유 텍스트라 구분자가 섞일 수 있으므로 반드시 뒤로 뺀다 —
            # 앞 구간에 섞으면 나중에 집계할 때 파싱이 조용히 깨진다. 뒤에 필드를
            # 추가해도 앞 구간 파서는 그대로 동작한다.
            detail = f"source={source} outcome={outcome} latency={latency_sec:.1f}"
            tail = " / ".join(p for p in (topic, shown_text[:200] if shown_text else "") if p)
            if tail:
                detail += f" | {tail}"
            log_activity(
                action=f"initiative.{outcome}",
                detail=detail,
                project="overlay",
                actor="engram-overlay",
            )
        except Exception:
            log.debug("[overlay] 자율발화 결과 로깅 실패", exc_info=True)

        # 참여한 호기심은 해소 처리 — 안 하면 이미 같이 파본 주제로 계속 다시 말을 건다.
        ref_id = getattr(nudge, "ref_id", None)
        if outcome in (ENGAGED, LATE_ENGAGED) and source == "curiosity" and ref_id is not None:
            try:
                from core.identity import address_curiosity

                address_curiosity(int(ref_id))
                log.info("[overlay] 자율발화 참여로 호기심 해소 id=%s", ref_id)
            except Exception:
                log.debug("[overlay] 호기심 해소 실패 id=%s", ref_id, exc_info=True)

        log.info("[overlay] 자율발화 결과 source=%s outcome=%s latency=%.1fs topic=%s",
                 source, outcome, latency_sec, topic)
        if outcome == IGNORED:
            self._note_ignored_source(source)
        elif outcome == LATE_ENGAGED:
            # 결국 응했으므로 "관심 낮음" 누적을 되돌린다 — 그 소재는 쓸모가 있었다.
            self._ignored_streaks.pop(source, None)

    def _note_ignored_source(self, source: str) -> None:
        """같은 소재를 연속으로 무시하면 "관심 낮음"을 약한 신호로 남긴다.

        한 번의 무시는 그냥 바빴던 것일 수 있어서 아무 의미가 없다 — 연속 3회부터
        신호로 친다. 카운터는 세션 수명만큼만 유지한다(영속화까지 할 만한 확신이 없음)."""
        streaks = getattr(self, "_ignored_streaks", None)
        if streaks is None:
            streaks = self._ignored_streaks = {}
        streaks[source] = streaks.get(source, 0) + 1
        if streaks[source] < 3:
            return
        streaks[source] = 0
        try:
            from core.observability.activity import log_activity

            log_activity(
                action="initiative.low_interest",
                detail=f"source={source} — 연속 3회 무시",
                project="overlay",
                actor="engram-overlay",
            )
        except Exception:
            log.debug("[overlay] 관심 낮음 신호 기록 실패", exc_info=True)

    def show_bubble_history(self) -> None:
        self._bubble_history.show()

    def new_bubble_session(self) -> None:
        """말풍선 상주 세션을 리셋한다(= 새 대화 시작). overlay 재시작 불필요.

        STM HTTP 스레드(/bubble/new)나 트레이 메뉴 등 다른 스레드에서 호출될 수 있어
        tk 메인 스레드로 마샬링한다. 현재 턴 응답이 마무리될 여지를 주려고 약간 지연 후
        세션을 stop 하고 resume 대상(claude_session_id)을 비운다. 다음 입력부터
        _ensure_bubble_session 이 resume=None 으로 새 세션을 지연 기동한다.
        """
        def _reset() -> None:
            session = self._bubble_session
            native=getattr(self,'_native_bubble_host',None)
            if native is not None and native.queue.snapshot().waiting:
                from tkinter.messagebox import askokcancel
                if not askokcancel('새 대화','전송 대기 중인 요청을 버리고 새 대화를 시작할까요?',parent=self.root):return
            if native is not None:
                native.stop();self._native_bubble_host=None;self._native_bubble_failed=False
            # Revoke callback authority before clearing persisted resume data.
            self._bubble_session = None
            try:
                try:
                    provider=getattr(getattr(self,'_bubble_state',None),'provider','claude')
                    if provider=='codex':set_bubble_session_id(None,'codex')
                    else:set_bubble_session_id(None)
                finally:
                    if session is not None:
                        session.stop()
                log.info("[overlay] 말풍선 새 세션 — session_id 리셋 완료")
            except Exception:
                log.exception("[overlay] 말풍선 새 세션 리셋 실패")

        try:
            self.root.after(300, _reset)
        except Exception:
            _reset()

    def _on_shutdown_request(self):
        """/shutdown HTTP 요청으로 트리거되는 graceful shutdown."""
        self._quit_reason = "stm_shutdown_request"
        log.info("[overlay] /shutdown 요청 수신 — graceful 종료 시작")
        self.request_quit()

    def quit(self):
        if self._quitting:
            return
        native=getattr(self,'_native_bubble_host',None)
        if native is not None and native.queue.snapshot().waiting:
            from tkinter.messagebox import askokcancel
            if not askokcancel('AMBER 종료','전송 대기 중인 요청은 저장되지 않습니다. 종료할까요?',parent=self.root):return
        self._quitting = True
        if getattr(self, '_session_stack_after', None) is not None:
            self.root.after_cancel(self._session_stack_after)
            self._session_stack_after = None
        if getattr(self, '_session_stack', None) is not None:
            self._session_stack.destroy()
        self._cancel_pending_external_menu_activation()
        self.character._dismiss_context_menu()
        self._withdraw_visible_surfaces()
        self._overlay_events.stop()
        try:
            self.character.cancel_config_watch()
        except Exception:
            pass
        log.info("[overlay] quit 진입: reason=%s", self._quit_reason)
        log.info("[overlay] quit 모듈 상태: pyarrow=%s pandas=%s torch=%s",
                 "pyarrow" in sys.modules, "pandas" in sys.modules, "torch" in sys.modules)

        if self._discord_bot:
            self._discord_bot.stop()
        try:
            self._initiative.stop()
        except Exception:
            pass
        if self._bubble_session is not None:
            self._bubble_session.stop(timeout=5.0)
            self._bubble_session = None
        self.chat.kill()
        self.tray.stop()
        keyboard.unhook_all()
        # transcript 캡처 정지 — observer 를 멈추고 마지막 offset 을 저장한다.
        try:
            tailer = getattr(self, "_capture_tailer", None)
            if tailer is not None:
                tailer.stop(timeout=3.0)
        except Exception as e:
            log.warning("capture tailer stop failed at quit: %s", e)
        # STM → LTM 승격 (최대 15초 대기)
        try:
            from core.graph.semantic import maybe_promote_async

            t = maybe_promote_async(scope_key=CONTINUUM_SCOPE)
            t.join(timeout=15)
        except Exception as e:
            log.warning("STM promote failed at quit: %s", e)
        # 원격 터널 종료. 반드시 Popen 핸들로만 죽인다 — 이름(ssh.exe)으로 죽이면
        # 사용자가 따로 열어둔 SSH 세션까지 함께 끊긴다.
        try:
            self._tunnels.stop_all()
        except Exception:
            log.exception("[tunnel] 종료 실패")
        # MCP HTTP 서버 종료
        self._terminate_managed_process("_mcp_http_proc", "mcp_http", "MCP HTTP 서버")
        # dashboard 종료 (overlay가 직접 시작한 경우에만)
        self._terminate_managed_process("_dashboard_proc", "dashboard", "dashboard")
        # kg_watcher 종료 (overlay가 직접 시작한 경우에만)
        self._terminate_managed_process("_kg_watcher_proc", "kg_watcher", "kg_watcher")
        self._stm_server.stop()
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass

    def _withdraw_visible_surfaces(self) -> None:
        """Take the overlay off screen before the slow part of teardown.

        quit() then spends seconds on session cancellation, STM promotion and
        child-process shutdown, all on the Tk thread. Leaving the character or
        launcher painted through that makes a restart look like it hung for ten
        seconds and only then did something. Hiding first costs milliseconds and
        makes the click feel answered.
        """
        for hide in (
            lambda: getattr(self,'_native_bubble_host',None) and self._native_bubble_host.stop(),
            lambda: self._bubble_input.hide(),
            lambda: self._bubble_manager.clear_all(),
            lambda: self._bubble_history.hide(),
            lambda: self.character.root.withdraw(),
        ):
            try:
                hide()
            except Exception:
                continue
        try:
            self.root.update_idletasks()
        except Exception:
            pass

    @staticmethod
    def _start_log_retention() -> None:
        """기동 시 한 번, 이후 하루 1회 ~/.engram/logs 를 정리하는 백그라운드 스레드를 띄운다."""
        try:
            from core.observability import log_retention

            settings = log_retention.retention_settings(load_cfg())
            log_retention.start_prune_thread(Path.home() / ".engram" / "logs", settings)
        except Exception:
            log.warning("[overlay] 로그 정리 스레드 시작 실패", exc_info=True)

    def run(self):
        self._start_log_retention()
        self.root.mainloop()
        if self._quitting:
            self._exit_without_stragglers()

    @staticmethod
    def _exit_without_stragglers() -> None:
        """quit() 정리가 끝났으면 남은 작업 스레드를 기다리지 않고 프로세스를 끝낸다.

        quit 의 STM 승격은 15초만 기다리고 넘어가지만 그 스레드(임베딩 로드·반성 판정)는
        계속 돌고, 인터프리터 종료가 executor 스레드를 join 하느라 창이 닫힌 뒤에도 30초가량
        살아 있었다. 재시작하는 새 host 는 그동안 옛 host 가 안 죽었다고 보고 시작을 거부했다.
        끊긴 승격은 DB 의 미승격 메시지로 남아 다음 checkpoint 에서 다시 처리된다.
        """
        try:
            from overlay.config import flush_overlay_state

            flush_overlay_state(2.0)
        except Exception:
            log.debug("[overlay] 종료 전 상태 저장 실패", exc_info=True)
        log.info("[overlay] 정리 완료 — 프로세스 종료")
        logging.shutdown()
        os._exit(0)


def main():
    app = OverlayApp()
    app.run()


if __name__ == "__main__":
    main()
