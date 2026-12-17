"""Observe -> DeepSeek plan -> execute loop for Windows PC.

Direct port of aical `PhoneAgentRunner.kt`:
- effort-dependent max steps (none/xlow 10, low 14, medium 20, high 28)
- fast local navigation / app-open shortcuts on step 0
- UI-tree-only steps when >= 3 UIA nodes are available (`need_screen` forces capture)
- 1-4 actions per step, `done`/`reply` semantics, follow-ups after completion
"""

from __future__ import annotations

import logging
import queue
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .config import EFFORTS
from .planner import PlannerError
from .protocol import HistoryEntry, StepRequest
from .session import ActionResult, PcAgentSession
from .screen import jpeg_to_base64

LOGGER = logging.getLogger("pc_agent.runner")

PHASE_CONNECTING = "connecting"
PHASE_LISTENING = "listening"
PHASE_THINKING = "thinking"
PHASE_ACTING = "acting"

OUTCOME_COMPLETED = "completed"
OUTCOME_CANCELLED = "cancelled"
OUTCOME_FAILED = "failed"


@dataclass
class ActionStep:
    number: int
    kind: str
    detail: str
    status: str
    duration_ms: int = 0

    def to_dict(self) -> dict:
        return {
            "number": self.number,
            "kind": self.kind,
            "detail": self.detail,
            "status": self.status,
            "duration_ms": self.duration_ms,
        }


@dataclass
class SessionProgress:
    phase: str
    status_line: str
    latest_reply: str | None = None
    steps: list[ActionStep] = field(default_factory=list)
    effects: int = 0

    def to_dict(self) -> dict:
        return {
            "phase": self.phase,
            "status_line": self.status_line,
            "latest_reply": self.latest_reply,
            "steps": [s.to_dict() for s in self.steps],
            "effects": self.effects,
        }


@dataclass
class SessionResult:
    outcome: str
    summary: str
    effects: int
    steps: list[ActionStep] = field(default_factory=list)
    latest_reply: str | None = None

    def to_dict(self) -> dict:
        return {
            "outcome": self.outcome,
            "summary": self.summary,
            "effects": self.effects,
            "steps": [s.to_dict() for s in self.steps],
            "latest_reply": self.latest_reply,
        }


class PcAgentRunner:
    def __init__(
        self,
        session: PcAgentSession,
        planner,
        *,
        effort: str = "low",
        max_steps: int | None = None,
        initial_follow_ups: list[str] | None = None,
    ):
        self.session = session
        self.planner = planner
        self.effort = effort if effort in EFFORTS else "low"
        self.max_steps_override = int(max_steps) if max_steps else None
        self._initial_follow_ups = [str(x).strip() for x in (initial_follow_ups or []) if str(x).strip()]
        self._follow_ups: "queue.Queue[str | None]" = queue.Queue()
        self._stop_event = threading.Event()
        self.steps: list[ActionStep] = []
        self.latest_reply: str | None = None
        self._progress_cb: Callable[[SessionProgress], None] | None = None

    # -- control ---------------------------------------------------------
    def send_follow_up(self, text: str) -> None:
        clean = (text or "").strip()
        if clean and not self._stop_event.is_set():
            self._follow_ups.put(clean)

    def stop(self) -> None:
        self._stop_event.set()
        try:
            self._follow_ups.put_nowait(None)
        except Exception:
            pass

    @property
    def stopped(self) -> bool:
        return self._stop_event.is_set()

    # -- main loop -------------------------------------------------------
    def run(
        self,
        goal: str,
        on_progress: Callable[[SessionProgress], None] | None = None,
        *,
        wait_for_follow_ups: bool = False,
    ) -> SessionResult:
        self._progress_cb = on_progress
        self._stop_event.clear()
        self.steps.clear()
        self.latest_reply = None
        self.session.effects = 0
        self._progress(PHASE_CONNECTING, "PC Agent 준비 중…")
        try:
            current_goal = (goal or "").strip()
            previous_reply: str | None = None
            while True:
                if self._stop_event.is_set():
                    return self._finish(OUTCOME_CANCELLED, "세션을 중지했습니다.")
                outcome = self._execute_goal(current_goal, previous_reply, lambda r: setattr(self, "latest_reply", r))
                if outcome[0] == "failed":
                    message = outcome[1]
                    self.session.show_stop_reason(message)
                    return self._finish(OUTCOME_FAILED, message)
                if outcome[0] == "cancelled":
                    return self._finish(OUTCOME_CANCELLED, "세션을 중지했습니다.")
                reply = outcome[1] or None
                if reply:
                    self.latest_reply = reply
                    self.session.show_reply(reply)
                previous_reply = reply or previous_reply
                self._progress(PHASE_LISTENING, reply or "대기 중 · 추가 지시를 기다립니다.")
                short = re.sub(r"\s+", " ", reply or "대기 중")[:22]
                self.session.show_working(short, "listening")
                if not wait_for_follow_ups:
                    return self._finish(OUTCOME_COMPLETED, reply or "목표를 완료했습니다.")
                next_goal = self._wait_for_follow_up()
                if next_goal is None or self._stop_event.is_set():
                    return self._finish(OUTCOME_CANCELLED, "세션을 중지했습니다.")
                self.steps.clear()
                self.session.effects = 0
                self.latest_reply = None
                current_goal = next_goal
        except PlannerError as exc:
            message = str(exc)
            self.session.show_stop_reason(message)
            return self._finish(OUTCOME_FAILED, message)
        except Exception as exc:  # pragma: no cover - defensive
            LOGGER.exception("runner failed")
            message = str(exc) or f"{type(exc).__name__}: PC Agent 세션에 실패했습니다."
            self.session.show_stop_reason(message)
            return self._finish(OUTCOME_FAILED, message)

    def _wait_for_follow_up(self) -> str | None:
        while True:
            if self._stop_event.is_set():
                return None
            try:
                item = self._follow_ups.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                return None
            clean = item.strip()
            if clean:
                return clean

    def _drain_follow_ups(self) -> tuple[list[str], bool]:
        out: list[str] = []
        while True:
            try:
                item = self._follow_ups.get_nowait()
            except queue.Empty:
                break
            if item is None:
                return out, True
            if item.strip():
                out.append(item.strip())
        return out, False

    def _execute_goal(
        self,
        goal: str,
        initial_previous_reply: str | None,
        on_final_reply: Callable[[str], None],
    ) -> tuple[str, str]:
        max_steps = self.max_steps_override or _max_steps_for(self.effort)
        max_steps = max(1, min(60, int(max_steps)))
        previous_reply = initial_previous_reply
        history: list[HistoryEntry] = []
        goal_follow_ups: list[str] = list(self._initial_follow_ups)
        installed_apps = self.session.installed_apps()
        force_screen = False
        step = 0

        while step < max_steps:
            if self._stop_event.is_set():
                return ("cancelled", "")
            drained, stopped = self._drain_follow_ups()
            if stopped:
                self._stop_event.set()
                return ("cancelled", "")
            for item in drained:
                if item not in goal_follow_ups:
                    goal_follow_ups.append(item)

            if step == 0:
                fast_key = fast_local_nav_key(goal)
                if fast_key:
                    result = self.session.perform({"type": "key", "key": fast_key})
                    self.steps.append(ActionStep(len(self.steps) + 1, result.kind, result.detail, "ok" if result.ok else "failed", 2))
                    self._progress(PHASE_ACTING, result.detail)
                    if result.ok:
                        return ("done", f"{result.detail} 완료했어요.")
                fast_app = fast_local_open_app(goal)
                if fast_app:
                    result = self.session.perform({"type": "open_app", "app": fast_app})
                    self.steps.append(ActionStep(len(self.steps) + 1, result.kind, result.detail, "ok" if result.ok else "failed", 2))
                    self._progress(PHASE_ACTING, result.detail)
                    if result.ok:
                        return ("done", f"{fast_app} 앱을 열었어요.")

            step += 1
            self._progress(
                PHASE_THINKING,
                "화면을 보고 있어요…" if step == 1 else f"다음 동작을 고르고 있어요… ({step}/{max_steps})",
            )
            self.session.show_working(f"화면 보는 중 · {step}/{max_steps}", "acting")

            foreground_app = self.session.foreground_app()
            ui_nodes = self.session.dump_ui_nodes()
            use_tree_only = (not force_screen) and len(ui_nodes) >= 3
            force_screen = False
            captured = None if use_tree_only else self.session.capture_screen()
            if captured is not None:
                display = captured.display
                screen_info = display.to_info(image_base64=jpeg_to_base64(captured.jpeg), mime_type="image/jpeg")
            else:
                display = self.session.current_display_fallback()
                screen_info = display.to_info(image_base64="", mime_type="image/jpeg")

            req = StepRequest(
                goal=goal,
                step=step,
                max_steps=max_steps,
                screen=screen_info,
                history=list(history),
                follow_ups=list(goal_follow_ups),
                previous_reply=previous_reply,
                effort=self.effort,
                installed_apps=installed_apps,
                ui_nodes=[n.to_protocol() for n in ui_nodes],
                foreground_app=foreground_app,
            )
            response = self.planner.plan_step(req)
            plan = response.get("plan") if isinstance(response, dict) else response
            if not isinstance(plan, dict):
                raise PlannerError("planner returned an invalid plan", 502)
            actions: list[dict[str, Any]] = list(plan.get("actions") or [])
            plan_status = str(plan.get("status") or "")
            plan_reply = str(plan.get("reply") or "")
            plan_done = bool(plan.get("done"))

            preview = plan_status[:36] or preview_action_text(actions[0] if actions else None)
            self.session.show_working(f"다음: {preview}", "acting")
            if actions:
                time.sleep(0.38)
            if plan_reply:
                self.latest_reply = plan_reply
                previous_reply = plan_reply
                on_final_reply(plan_reply)
                self.session.show_reply(plan_reply)
            if not actions:
                return ("done", plan_reply or plan_status)

            before_version = self.session.screen_version()
            details: list[str] = []
            failed = False
            for action in actions:
                if self._stop_event.is_set():
                    return ("cancelled", "")
                started = time.perf_counter()
                if action.get("type") == "need_screen":
                    force_screen = True
                    details.append("화면 이미지 요청")
                    continue
                result: ActionResult = self.session.perform(action, ui_nodes)
                details.append(result.detail)
                if not result.ok:
                    failed = True
                if action.get("type") == "draw" and action.get("label"):
                    label = str(action["label"]).strip()
                    if label:
                        self.latest_reply = label
                        previous_reply = label
                        on_final_reply(label)
                        self.session.show_reply(label)
                self.steps.append(
                    ActionStep(
                        number=len(self.steps) + 1,
                        kind=result.kind,
                        detail=result.detail,
                        status="ok" if result.ok else "failed",
                        duration_ms=int(round((time.perf_counter() - started) * 1000)),
                    )
                )
                self._progress(PHASE_ACTING, result.detail)
                if not result.ok:
                    time.sleep(0.18)

            history.append(
                HistoryEntry(
                    step=step,
                    action="; ".join(details)[:420],
                    result=(
                        "일부 동작을 실행하지 못했습니다. 현재 화면을 다시 보고 다음 동작을 결정하세요."
                        if failed
                        else "동작 완료. 현재 화면을 확인하세요."
                    ),
                    status=plan_status,
                )
            )
            if plan_done:
                return ("done", plan_reply or plan_status)
            if self.steps and step < max_steps:
                self.session.await_screen_change(before_version, 450)

        return (
            "done",
            f"최대 {max_steps}단계에 도달했습니다. 원하는 결과가 나오지 않았으면 추가 지시를 입력하세요.",
        )

    # -- progress/finish -------------------------------------------------
    def _progress(self, phase: str, status_line: str) -> None:
        if self._progress_cb is None:
            return
        try:
            self._progress_cb(
                SessionProgress(
                    phase=phase,
                    status_line=status_line,
                    latest_reply=self.latest_reply,
                    steps=list(self.steps),
                    effects=int(getattr(self.session, "effects", 0)),
                )
            )
        except Exception:
            LOGGER.debug("progress callback failed", exc_info=True)

    def _finish(self, outcome: str, summary: str) -> SessionResult:
        return SessionResult(
            outcome=outcome,
            summary=summary,
            effects=int(getattr(self.session, "effects", 0)),
            steps=list(self.steps),
            latest_reply=self.latest_reply,
        )


def _max_steps_for(effort: str) -> int:
    value = (effort or "").lower()
    if value in {"none", "xlow"}:
        return 10
    if value == "medium":
        return 20
    if value == "high":
        return 28
    return 14


def fast_local_nav_key(goal: str) -> str | None:
    g = (goal or "").strip().lower()
    if g in {
        "홈", "홈으로", "홈으로 가", "홈으로 가줘", "홈 화면",
        "바탕화면", "바탕화면 보기", "바탕화면으로", "go home", "home", "show desktop",
    }:
        return "home"
    if g in {"뒤로", "뒤로 가", "뒤로 가줘", "이전", "go back", "back"}:
        return "back"
    if g in {"최근 앱", "앱 전환", "recents", "alt tab", "alt+tab"}:
        return "recents"
    return None


def fast_local_open_app(goal: str) -> str | None:
    raw = (goal or "").strip()
    lower = raw.lower()
    en = re.match(r"^(?:open|launch|start)\s+(.+?)(?:\s+app)?[.!]?$", raw, re.IGNORECASE)
    ko = re.match(r"^(.+?)\s*(?:앱\s*)?(?:열어줘|열어|켜줘|켜|실행해줘|실행해|실행)[.!]?$", raw)
    candidate: str | None = None
    if en is not None:
        c = en.group(1).strip()
        if " and " not in c.lower() and " then " not in c.lower():
            candidate = c
    elif ko is not None:
        c = ko.group(1).strip()
        if not any(x in lower for x in ("에서", "검색", "하고")):
            candidate = c
    if not candidate:
        return None
    norm = re.sub(r"[\s._-]+", "", candidate.lower())
    if not norm:
        return None
    return candidate


def preview_action_text(action: dict[str, Any] | None) -> str:
    if not isinstance(action, dict):
        return "다음 동작 준비 중"
    kind = action.get("type")
    if kind == "open_app":
        return f"{action.get('app', '')} 앱을 열게요"
    if kind == "click_node":
        return f"화면 항목(#{action.get('node_id', '?')})을 누를게요"
    if kind == "need_screen":
        return "화면을 자세히 볼게요"
    if kind == "tap":
        return "화면을 누를게요"
    if kind == "long_press":
        return "길게 누를게요"
    if kind == "swipe":
        return "화면을 밀어 넘길게요"
    if kind == "scroll":
        return "화면을 스크롤할게요"
    if kind == "type":
        return f"'{str(action.get('text', ''))[:16]}' 입력할게요"
    if kind == "key":
        return f"{action.get('key', '')} 키를 누를게요"
    if kind == "wait":
        return "잠시 기다릴게요"
    if kind == "draw":
        return "화면에 표시할게요"
    if kind == "clear_ink":
        return "표시를 지울게요"
    return "다음 동작 준비 중"
