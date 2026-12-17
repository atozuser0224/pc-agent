"""PC Agent session: capture, UI nodes, action execution, HUD/ink, screen-change wait.

Faithful port of aical's `PhoneAgentSession` + `executeAction` moved to Windows.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Any

from . import apps as apps_mod
from . import win32
from .config import Settings
from .input_controls import InputController, key_label
from .overlay import InputVisual, PcOverlay
from .screen import CapturedScreen, Display, ScreenBackend, display_fallback
from .ui_nodes import UiNodeCandidate, dump_ui_nodes

LOGGER = logging.getLogger("pc_agent.session")


@dataclass
class ActionResult:
    kind: str
    detail: str
    ok: bool = True


class PcAgentSession:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        overlay: PcOverlay | None = None,
        screen_backend: ScreenBackend | None = None,
        input_backend: InputController | None = None,
        app_index: apps_mod.AppIndex | None = None,
        use_ui_nodes: bool = True,
        show_hud: bool = True,
        show_ink: bool = True,
        show_input: bool = True,
        owns_overlay: bool | None = None,
    ):
        self.settings = settings or Settings.from_env()
        self.screen_backend = screen_backend or ScreenBackend()
        self.input = input_backend or InputController()
        self.apps = app_index or apps_mod.default_app_index()
        self.use_ui_nodes = bool(use_ui_nodes)
        self._display: Display | None = None
        if overlay is not None:
            self.overlay = overlay
            self._owns_overlay = bool(owns_overlay)
        elif self.settings.hud and (show_hud or show_ink or show_input):
            self.overlay = PcOverlay(enabled=True, show_hud=show_hud, show_ink=show_ink, show_input=show_input)
            try:
                self.overlay.start()
            except Exception as exc:
                LOGGER.warning("overlay start failed: %s", exc)
            self._owns_overlay = True
        else:
            self.overlay = None
            self._owns_overlay = False
        self._last_external_hwnd: int = 0
        self._last_external_info: dict | None = None
        self.effects = 0

    # -- overlay/HUD -----------------------------------------------------
    def show_working(self, status: str, tone: str = "acting", warning: bool = False) -> None:
        if self.overlay is not None:
            self.overlay.show_working(status, tone, warning)

    def show_reply(self, text: str) -> None:
        if self.overlay is not None:
            self.overlay.show_reply(text)

    def show_stop_reason(self, reason: str) -> None:
        if self.overlay is not None:
            self.overlay.show_stop_reason(reason)

    def show_input(self, visual: InputVisual) -> None:
        if self.overlay is not None:
            self.overlay.show_input(visual)

    def draw_mark(self, normalized_points: list[tuple[float, float]], color: str, size: float, label: str | None) -> None:
        if self.overlay is not None:
            self.overlay.draw(normalized_points, color, size, label)

    def clear_ink(self) -> None:
        if self.overlay is not None:
            self.overlay.clear_ink()

    # -- display / capture ----------------------------------------------
    @property
    def display(self) -> Display:
        if self._display is None:
            self._display = self.current_display_fallback()
        return self._display

    def current_display_fallback(self) -> Display:
        try:
            if isinstance(self.screen_backend, ScreenBackend):
                return display_fallback()
        except Exception:
            pass
        getter = getattr(self.screen_backend, "fallback_display", None)
        if callable(getter):
            return getter()
        return display_fallback()

    def capture_screen(self) -> CapturedScreen:
        captured = self.screen_backend.capture_jpeg(max_side=self.settings.max_side)
        self._display = captured.display
        return captured

    def screen_version(self) -> str:
        fingerprint = getattr(self.screen_backend, "fingerprint", None)
        if callable(fingerprint):
            try:
                return str(fingerprint())
            except Exception:
                return ""
        return ""

    def await_screen_change(self, since: str, timeout_ms: int = 450) -> None:
        fingerprint = getattr(self.screen_backend, "fingerprint", None)
        if not callable(fingerprint) or not since:
            time.sleep(max(0.0, timeout_ms / 1000.0))
            return
        deadline = time.monotonic() + max(0.0, timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            try:
                if str(fingerprint()) != since:
                    return
            except Exception:
                break
            time.sleep(0.08)

    # -- desktop introspection --------------------------------------------
    def _foreground_info(self) -> dict:
        try:
            info = win32.foreground_window_info()
        except Exception as exc:
            LOGGER.debug("foreground info failed: %s", exc)
            return dict(self._last_external_info or {"hwnd": 0, "title": "", "pid": 0, "process": "", "rect": [0, 0, 0, 0]})
        if info.get("pid") == os.getpid():
            return dict(self._last_external_info or info)
        self._last_external_info = info
        self._last_external_hwnd = int(info.get("hwnd") or 0)
        return info

    def foreground_app(self) -> str:
        info = self._foreground_info()
        title = str(info.get("title") or "").strip()
        process = str(info.get("process") or "").strip()
        if title and process:
            return f"{title} ({process})"
        return title or process or ""

    def foreground_hwnd(self) -> int:
        info = self._foreground_info()
        return int(info.get("hwnd") or 0)

    def dump_ui_nodes(self) -> list[UiNodeCandidate]:
        if not self.use_ui_nodes:
            return []
        hwnd = self.foreground_hwnd()
        try:
            return dump_ui_nodes(hwnd)
        except Exception as exc:
            LOGGER.debug("dump_ui_nodes failed: %s", exc)
            return []

    def installed_apps(self) -> list[str]:
        try:
            return self.apps.strings(280)
        except Exception:
            return []

    def open_app(self, app_name: str) -> bool:
        self.show_working(f"{app_name} 여는 중", "acting")
        try:
            return bool(self.apps.open(app_name))
        except Exception as exc:
            LOGGER.debug("open_app failed: %s", exc)
            return False

    # -- action execution -------------------------------------------------
    def _point(self, x: float, y: float) -> tuple[int, int]:
        return self.display.screen_point(x, y)

    def perform(self, action: dict[str, Any], ui_nodes: list[UiNodeCandidate] | None = None) -> ActionResult:
        ui_nodes = ui_nodes or []
        kind = str(action.get("type") or "")
        try:
            if kind == "tap":
                px, py = self._point(action.get("x", 500), action.get("y", 500))
                self.show_input(InputVisual("tap", ((px, py),)))
                self.input.click(px, py)
                self.effects += 1
                return ActionResult("tap", f"탭 ({px}, {py})")

            if kind == "long_press":
                px, py = self._point(action.get("x", 500), action.get("y", 500))
                self.show_input(InputVisual("long_press", ((px, py),), 1000))
                self.input.long_press(px, py, 1000)
                self.effects += 1
                return ActionResult("long_press", f"길게 누름 ({px}, {py})")

            if kind == "swipe":
                x1, y1 = self._point(action.get("x1", 500), action.get("y1", 500))
                x2, y2 = self._point(action.get("x2", 500), action.get("y2", 500))
                duration = int(action.get("duration_ms") or 350)
                self.show_input(InputVisual("swipe", ((x1, y1), (x2, y2)), duration))
                self.input.drag(x1, y1, x2, y2, duration)
                self.effects += 1
                return ActionResult("swipe", f"스와이프 ({x1}, {y1}) → ({x2}, {y2})")

            if kind == "scroll":
                px, py = self._point(action.get("x", 500), action.get("y", 500))
                direction = str(action.get("direction") or "down")
                amount = float(action.get("amount", 0.5))
                if direction == "down":
                    visual_points = ((px, py - 34), (px, py + 34))
                else:
                    visual_points = ((px, py + 34), (px, py - 34))
                self.show_input(InputVisual("swipe", visual_points, 300))
                self.input.scroll(px, py, direction, amount)
                self.effects += 1
                return ActionResult("scroll", f"스크롤 {direction} ({px}, {py})")

            if kind == "type":
                text = action.get("text") or ""
                if not text:
                    return ActionResult("type", "입력할 텍스트 없음", False)
                clear = bool(action.get("clear", False))
                self.input.type_text(str(text), clear)
                self.effects += 1
                preview = str(text)[:28] + ("…" if len(str(text)) > 28 else "")
                return ActionResult("type", f"텍스트 입력: {preview}")

            if kind == "key":
                key = str(action.get("key") or "").strip().lower()
                if key not in {"enter", "back", "home", "delete", "tab", "recents"}:
                    return ActionResult("key", f"지원하지 않는 키: {key or '없음'}", False)
                ok = self.input.press_key(key)
                if not ok:
                    return ActionResult("key", f"지원하지 않는 키: {key}", False)
                self.effects += 1
                return ActionResult("key", key_label(key))

            if kind == "open_app":
                app_name = str(action.get("app") or "")
                ok = self.open_app(app_name)
                if ok:
                    self.effects += 1
                    time.sleep(0.65)
                return ActionResult("open_app", f"{app_name} 실행" if ok else f"{app_name} 앱을 찾지 못했습니다", ok)

            if kind == "click_node":
                node_id = int(action.get("node_id", -1))
                node = next((n for n in ui_nodes if n.id == node_id), None)
                if node is None:
                    return ActionResult("click_node", f"노드 #{node_id}을 찾지 못했습니다", False)
                self.show_input(InputVisual("tap", ((node.px, node.py),)))
                self.input.click(node.px, node.py)
                self.effects += 1
                return ActionResult("click_node", f"'{node.label[:20]}' 클릭")

            if kind == "need_screen":
                return ActionResult("need_screen", "화면 캡처 전환")

            if kind == "wait":
                ms = int(action.get("ms") or 500)
                time.sleep(max(0.08, min(5.0, ms / 1000.0)))
                return ActionResult("wait", f"{ms}ms 대기")

            if kind == "draw":
                points = action.get("points") or []
                color = str(action.get("color") or "cyan")
                size = float(action.get("size") or (22 if action.get("label") else 5))
                label = action.get("label")
                self.draw_mark([(float(p[0]), float(p[1])) for p in points], color, size, label)
                if label:
                    return ActionResult("draw", f"주석: {str(label)[:60]}")
                return ActionResult("draw", "화면 잉크 표시")

            if kind == "clear_ink":
                self.clear_ink()
                return ActionResult("clear_ink", "잉크 지움")

            return ActionResult(kind or "unknown", f"지원하지 않는 동작: {kind or '없음'}", False)
        except Exception as exc:
            LOGGER.debug("action execution failed (%s): %s", kind, exc)
            return ActionResult(kind or "unknown", str(exc) or "동작을 실행할 수 없습니다.", False)

    def close(self) -> None:
        if self.overlay is not None and self._owns_overlay:
            try:
                self.overlay.clear_ink()
                self.overlay.close()
            except Exception:
                pass
