"""Tkinter control panel for PC Agent (the desktop equivalent of PhoneAgentActivity).

Controls a long-lived PcAgentRunner session with follow-up instructions and a
stop button. HUD/ink overlays are hosted on the same Tk root via
`InlinePcOverlay`, avoiding multiple Tk interpreters in one process.
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import tkinter as tk

from . import win32
from .config import EFFORTS, Settings
from .overlay import BORDER, BRAND_COBALT, CARD, MUTED, SURFACE, TEXT, InlinePcOverlay
from .planner import build_planner
from .runner import (
    OUTCOME_COMPLETED,
    OUTCOME_FAILED,
    PHASE_ACTING,
    PHASE_LISTENING,
    PHASE_THINKING,
    PcAgentRunner,
    SessionProgress,
    SessionResult,
)
from .session import PcAgentSession

LOGGER = logging.getLogger("pc_agent.ui")

BODY_PT = 10  # ~13.3px at 96 DPI
SMALL_PT = 9
TITLE_PT = 20
FONT = "Malgun Gothic"

TONE_PILL = {
    "listening": ("#EFF6FF", "#1D4ED8"),
    "acting": ("#FFF7ED", "#C2410C"),
    "warn": ("#FFFBEB", "#B45309"),
    "error": ("#FEF2F2", "#B91C1C"),
    "success": ("#F0FDF4", "#15803D"),
    "muted": ("#F5F3EF", MUTED),
}


class PcAgentControlApp:
    def __init__(self, settings: Settings, *, initial_goal: str = "", effort: str | None = None):
        self.settings = settings
        self.initial_goal = initial_goal
        self.root = tk.Tk()
        self.root.title("PC Agent — 하루")
        self.root.geometry("620x720")
        self.root.minsize(600, 680)
        self.root.configure(bg=SURFACE)

        self.planner = build_planner(settings)
        overlay = None
        if settings.hud:
            overlay = InlinePcOverlay(
                self.root,
                enabled=True,
                show_hud=True,
                show_ink=True,
                show_input=True,
            )
        self.session = PcAgentSession(
            settings,
            overlay=overlay,
            show_hud=settings.hud,
            show_ink=settings.hud,
            show_input=settings.hud,
            owns_overlay=overlay is not None,
        )
        self.runner: PcAgentRunner | None = None
        self.worker: threading.Thread | None = None
        self.ui_queue: "queue.Queue[tuple]" = queue.Queue()
        self.last_external_hwnd: int = 0
        self.last_external_title: str = ""
        self._shown_steps: int = 0
        self._latest_reply: str = ""
        self.effort = effort if effort in EFFORTS else settings.effort

        self._build_ui()
        self._set_pill("대기 중", "muted")
        self._check_health()
        self._poll_foreground()
        self._poll_queue()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        if initial_goal:
            self.root.after(450, self._start_clicked)

    @property
    def status_text(self) -> str:
        return str(self.status_label.cget("text"))

    @property
    def reply_text(self) -> str:
        return str(self.reply_label.cget("text"))

    # -- UI construction -------------------------------------------------
    def _build_ui(self) -> None:
        root = self.root
        outer = tk.Frame(root, bg=SURFACE, padx=20, pady=16)
        outer.pack(fill="both", expand=True)

        # Header
        header = tk.Frame(outer, bg=SURFACE)
        header.pack(fill="x")
        titles = tk.Frame(header, bg=SURFACE)
        titles.pack(side="left", fill="x", expand=True)
        tk.Label(titles, text="PC Agent", font=(FONT, TITLE_PT, "bold"), bg=SURFACE, fg=TEXT, anchor="w").pack(anchor="w")
        tk.Label(
            titles,
            text="화면을 보고, 마우스와 키보드로 Windows PC를 조작합니다.",
            font=(FONT, BODY_PT),
            bg=SURFACE,
            fg=MUTED,
            anchor="w",
        ).pack(anchor="w", pady=(2, 0))
        self.status_label = tk.Label(
            header,
            text="대기 중",
            font=(FONT, SMALL_PT, "bold"),
            bg="#F5F3EF",
            fg=MUTED,
            padx=12,
            pady=6,
        )
        self.status_label.pack(side="right", anchor="n")

        # Goal card
        goal_card = tk.Frame(outer, bg=CARD, highlightthickness=1, highlightbackground=BORDER, padx=16, pady=14)
        goal_card.pack(fill="x", pady=(14, 10))
        tk.Label(goal_card, text="무엇을 할까요?", font=(FONT, BODY_PT, "bold"), bg=CARD, fg=TEXT, anchor="w").pack(anchor="w")
        goal_row = tk.Frame(goal_card, bg=CARD)
        goal_row.pack(fill="x", pady=(8, 0))
        self.goal_entry = tk.Entry(
            goal_row,
            font=(FONT, BODY_PT),
            bg=SURFACE,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=BRAND_COBALT,
        )
        self.goal_entry.pack(side="left", fill="x", expand=True, ipady=9, padx=(0, 10))
        self.goal_entry.bind("<Return>", lambda _e: self._start_clicked())
        self.start_button = tk.Button(
            goal_row,
            text="시작",
            font=(FONT, BODY_PT, "bold"),
            bg=BRAND_COBALT,
            fg="#FFFFFF",
            disabledforeground=TEXT,
            activebackground="#1D4ED8",
            activeforeground="#FFFFFF",
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            padx=20,
            pady=9,
            command=self._start_clicked,
        )
        self.start_button.pack(side="right")

        # Follow-up card
        follow_card = tk.Frame(outer, bg=CARD, highlightthickness=1, highlightbackground=BORDER, padx=16, pady=12)
        follow_card.pack(fill="x", pady=(0, 10))
        tk.Label(follow_card, text="추가 지시", font=(FONT, BODY_PT, "bold"), bg=CARD, fg=TEXT, anchor="w").pack(anchor="w")
        follow_row = tk.Frame(follow_card, bg=SURFACE)
        follow_row.pack(fill="x", pady=(8, 0))
        self.follow_entry = tk.Entry(
            follow_row,
            font=(FONT, BODY_PT),
            bg=SURFACE,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=BRAND_COBALT,
        )
        self.follow_entry.pack(side="left", fill="x", expand=True, ipady=8, padx=(0, 10))
        self.follow_entry.bind("<Return>", lambda _e: self._send_follow_up())
        self.follow_button = tk.Button(
            follow_row,
            text="보내기",
            font=(FONT, BODY_PT, "bold"),
            bg="#F0ECE4",
            fg=TEXT,
            activebackground="#E5DFD5",
            activeforeground=TEXT,
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            padx=16,
            pady=7,
            command=self._send_follow_up,
        )
        self.follow_button.pack(side="right")
        self.follow_button.configure(state="disabled")

        # Controls row
        controls = tk.Frame(outer, bg=SURFACE)
        controls.pack(fill="x", pady=(0, 10))
        tk.Label(controls, text="강도", font=(FONT, SMALL_PT), bg=SURFACE, fg=MUTED).pack(side="left", padx=(0, 6))
        self.effort_button = tk.Menubutton(
            controls,
            text=self.effort,
            font=(FONT, SMALL_PT),
            bg=CARD,
            fg=TEXT,
            activebackground="#F0ECE4",
            activeforeground=TEXT,
            highlightthickness=1,
            highlightbackground=BORDER,
            relief="flat",
            bd=0,
            padx=10,
            pady=6,
            cursor="hand2",
        )
        effort_menu = tk.Menu(self.effort_button, tearoff=0, font=(FONT, SMALL_PT), bg=CARD, fg=TEXT)
        for value in EFFORTS:
            effort_menu.add_command(label=value, command=lambda v=value: self._set_effort(v))
        self.effort_button.configure(menu=effort_menu)
        self.effort_button.pack(side="left", padx=(0, 12))
        self.stop_button = tk.Button(
            controls,
            text="중지",
            font=(FONT, SMALL_PT, "bold"),
            bg="#FEF2F2",
            fg="#B91C1C",
            activebackground="#FEE2E2",
            activeforeground="#B91C1C",
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            padx=14,
            pady=6,
            command=self._stop_clicked,
            state="disabled",
        )
        self.stop_button.pack(side="left", padx=(0, 8))
        self.clear_ink_button = tk.Button(
            controls,
            text="잉크 지우기",
            font=(FONT, SMALL_PT),
            bg=CARD,
            fg=TEXT,
            activebackground="#F0ECE4",
            activeforeground=TEXT,
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER,
            cursor="hand2",
            padx=12,
            pady=6,
            command=lambda: self.session.clear_ink(),
        )
        self.clear_ink_button.pack(side="left")

        # Reply card
        reply_card = tk.Frame(outer, bg=CARD, highlightthickness=1, highlightbackground=BORDER, padx=16, pady=12)
        reply_card.pack(fill="x", pady=(0, 10))
        tk.Label(reply_card, text="응답", font=(FONT, BODY_PT, "bold"), bg=CARD, fg=TEXT, anchor="w").pack(anchor="w")
        self.reply_label = tk.Label(
            reply_card,
            text="",
            font=(FONT, BODY_PT),
            bg=CARD,
            fg="#2B2620",
            anchor="w",
            justify="left",
            wraplength=540,
        )
        self.reply_label.pack(fill="x", pady=(6, 0))
        reply_card.bind("<Configure>", lambda e: self.reply_label.configure(wraplength=max(200, e.width - 40)))

        # Steps card
        steps_card = tk.Frame(outer, bg=CARD, highlightthickness=1, highlightbackground=BORDER, padx=16, pady=12)
        steps_card.pack(fill="both", expand=True)
        tk.Label(steps_card, text="실행 기록", font=(FONT, BODY_PT, "bold"), bg=CARD, fg=TEXT, anchor="w").pack(anchor="w")
        text_row = tk.Frame(steps_card, bg=CARD)
        text_row.pack(fill="both", expand=True, pady=(6, 0))
        self.steps_text = tk.Text(
            text_row,
            font=(FONT, SMALL_PT),
            bg=SURFACE,
            fg=TEXT,
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER,
            wrap="word",
            height=8,
            state="disabled",
            padx=8,
            pady=6,
        )
        self.steps_text.pack(side="left", fill="both", expand=True)
        scrollbar = tk.Scrollbar(text_row, command=self.steps_text.yview)
        scrollbar.pack(side="right", fill="y")
        self.steps_text.configure(yscrollcommand=scrollbar.set)

        # Footer safety note
        tk.Label(
            outer,
            text="민감한 화면(비밀번호·OTP·결제·송금·계정 삭제·보안 설정)은 자동 조작하지 않고 확인을 요청합니다.",
            font=(FONT, SMALL_PT),
            bg=SURFACE,
            fg=MUTED,
            anchor="w",
            justify="left",
            wraplength=560,
        ).pack(fill="x", pady=(10, 0))

    # -- status helpers --------------------------------------------------
    def _set_pill(self, text: str, tone: str) -> None:
        bg, fg = TONE_PILL.get(tone, TONE_PILL["muted"])
        self.status_label.configure(bg=bg, fg=fg, text=text)

    def _set_reply(self, text: str) -> None:
        self._latest_reply = text
        self.reply_label.configure(text=text)

    def _append_step_line(self, line: str) -> None:
        self.steps_text.configure(state="normal")
        self.steps_text.insert("end", line + "\n")
        self.steps_text.see("end")
        self.steps_text.configure(state="disabled")

    def _clear_log(self) -> None:
        self.steps_text.configure(state="normal")
        self.steps_text.delete("1.0", "end")
        self.steps_text.configure(state="disabled")
        self._shown_steps = 0

    def _set_effort(self, value: str) -> None:
        if value in EFFORTS:
            self.effort = value
            self.effort_button.configure(text=value)

    def _set_start_enabled(self, enabled: bool) -> None:
        if enabled:
            self.start_button.configure(state="normal", bg=BRAND_COBALT)
        else:
            self.start_button.configure(state="disabled", bg="#F0ECE4")

    def _check_health(self) -> None:
        health = self.planner.health()
        if self.settings.agent_mode == "mock":
            self._set_pill("Mock 모드 · 대기 중", "warn")
            self._set_reply("Mock 플래너로 동작합니다. 시작을 누르면 고정 응답을 반환합니다.")
            return
        if not health.get("configured"):
            self._set_pill("API 키 필요", "warn")
            self._set_reply(
                "DeepSeek API 키가 설정되지 않았습니다. .env 에 DEEPSEEK_API_KEY 또는 OPEN_GATEWAY_API_KEY를 설정하거나, --mock 으로 실행하세요."
            )

    # -- foreground tracking / focus restore ------------------------------
    def _poll_foreground(self) -> None:
        try:
            info = win32.foreground_window_info()
            if info.get("hwnd") and info.get("pid") != os.getpid():
                self.last_external_hwnd = int(info["hwnd"])
                self.last_external_title = str(info.get("title") or "")
        except Exception:
            pass
        try:
            self.root.after(300, self._poll_foreground)
        except Exception:
            pass

    def _focus_target(self) -> None:
        if self.last_external_hwnd and win32.is_window(self.last_external_hwnd):
            win32.force_foreground(self.last_external_hwnd)

    # -- actions ---------------------------------------------------------
    def _start_clicked(self) -> None:
        if self.worker is not None and self.worker.is_alive():
            if self.follow_entry.get().strip():
                self._send_follow_up()
            return
        goal = self.goal_entry.get().strip() or self.initial_goal.strip()
        if not goal:
            self._set_pill("목표 필요", "warn")
            self._set_reply("먼저 무엇을 할지 입력하세요. 예: '메모장을 열어 오늘 할 일을 입력해줘'")
            return
        health = self.planner.health()
        if not health.get("configured"):
            self._set_pill("API 키 필요", "warn")
            self._set_reply("DeepSeek API 키가 없어 실행할 수 없습니다. .env 설정 또는 --mock 을 사용하세요.")
            return
        self.initial_goal = ""
        self._set_reply("")
        self._clear_log()
        self._set_pill("준비 중…", "acting")
        self._set_start_enabled(False)
        self.follow_button.configure(state="normal")
        self.stop_button.configure(state="normal")
        self._focus_target()

        def worker_target() -> None:
            runner = PcAgentRunner(self.session, self.planner, effort=self.effort)
            self.runner = runner

            def on_progress(progress: SessionProgress) -> None:
                self.ui_queue.put(("progress", progress))

            try:
                result = runner.run(goal, on_progress=on_progress, wait_for_follow_ups=True)
                self.ui_queue.put(("result", result))
            except Exception as exc:  # pragma: no cover - defensive
                LOGGER.exception("control UI worker failed")
                self.ui_queue.put(("error", str(exc)))
            finally:
                self.ui_queue.put(("worker_done",))

        self.worker = threading.Thread(target=worker_target, name="pc-agent-runner", daemon=True)
        self.worker.start()

    def _send_follow_up(self) -> None:
        text = self.follow_entry.get().strip()
        if not text:
            return
        runner = self.runner
        if runner is None or self.worker is None or not self.worker.is_alive():
            self._set_pill("실행 중 아님", "warn")
            return
        self._focus_target()
        runner.send_follow_up(text)
        self.follow_entry.delete(0, "end")
        self._set_pill("추가 지시 전달됨", "acting")
        self._focus_target()

    def _stop_clicked(self) -> None:
        if self.runner is not None:
            self.runner.stop()
        self._set_pill("중지 중…", "muted")
        self.stop_button.configure(state="disabled")
        self.follow_button.configure(state="disabled")
        self._focus_target()

    def _on_close(self) -> None:
        try:
            if self.runner is not None:
                self.runner.stop()
        except Exception:
            pass
        if self.worker is not None and self.worker.is_alive():
            self.worker.join(timeout=1.5)
        self.worker = None
        self.runner = None
        try:
            self.session.close()
        except Exception:
            pass
        close = getattr(self.planner, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
        try:
            self.root.destroy()
        except Exception:
            pass
        try:
            import tkinter as tk

            if getattr(tk, "_default_root", None) is self.root:
                tk._default_root = None
        except Exception:
            pass

    # -- queue pump ------------------------------------------------------
    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "progress":
                    self._handle_progress(payload)
                elif kind == "result":
                    self._handle_result(payload)
                elif kind == "error":
                    self._set_pill("오류", "error")
                    self._set_reply(str(payload))
                    self._append_step_line(f"[오류] {payload}")
                elif kind == "worker_done":
                    self._set_start_enabled(True)
                    self.follow_button.configure(state="disabled")
                    self.stop_button.configure(state="disabled")
                    self.runner = None
        except queue.Empty:
            pass
        try:
            self.root.after(60, self._poll_queue)
        except Exception:
            pass

    def _handle_progress(self, progress: SessionProgress) -> None:
        if len(progress.steps) > self._shown_steps:
            for step in progress.steps[self._shown_steps :]:
                mark = "OK" if step.status == "ok" else "FAIL"
                self._append_step_line(f"[{mark}] {step.kind}: {step.detail}")
            self._shown_steps = len(progress.steps)
        if progress.latest_reply:
            self._set_reply(progress.latest_reply)
        if progress.phase == PHASE_THINKING:
            self._set_pill(progress.status_line[:40], "acting")
        elif progress.phase == PHASE_ACTING:
            self._set_pill("동작 중", "acting")
        elif progress.phase == PHASE_LISTENING:
            if progress.latest_reply:
                self._set_pill("완료 · 추가 지시 대기", "success")
            else:
                self._set_pill("대기 중", "listening")
        else:
            self._set_pill(progress.status_line[:40], "muted")

    def _handle_result(self, result: SessionResult) -> None:
        if result.outcome == OUTCOME_FAILED:
            self._set_pill("오류", "error")
            self._set_reply(result.summary)
            self._append_step_line(f"[ERROR] {result.summary}")
        elif result.outcome == OUTCOME_COMPLETED:
            self._set_pill("완료", "success")
            if result.summary and result.summary != self._latest_reply:
                self._set_reply(result.summary)
        else:
            self._set_pill("중지됨", "muted")
            if result.summary:
                self._append_step_line(f"[STOP] {result.summary}")

    def run(self) -> int:
        self.root.mainloop()
        return 0


def run_control_ui(settings: Settings | None = None, *, initial_goal: str = "", effort: str | None = None) -> int:
    win32.enable_dpi_awareness()
    settings = settings or Settings.from_env()
    app = PcAgentControlApp(settings, initial_goal=initial_goal, effort=effort)
    return app.run()
