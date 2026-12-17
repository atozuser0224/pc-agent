"""Live Windows tests (real screen, real mouse/keyboard, real UI Automation).

Skipped unless PC_AGENT_LIVE=1 and running on Windows with an interactive desktop.

    $env:PC_AGENT_LIVE = "1"
    python -m unittest discover -s tests -p "test_windows_live.py" -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

LIVE = sys.platform == "win32" and os.environ.get("PC_AGENT_LIVE") == "1"

if LIVE:
    from pc_agent import win32
    from pc_agent.apps import AppIndex
    from pc_agent.config import Settings
    from pc_agent.control_ui import PcAgentControlApp
    from pc_agent.overlay import PcOverlay
    from pc_agent.planner import normalize_plan
    from pc_agent.runner import OUTCOME_COMPLETED, PcAgentRunner
    from pc_agent.screen import ScreenBackend
    from pc_agent.session import PcAgentSession
    from pc_agent.ui_nodes import dump_ui_nodes

TEST_APP_CODE = r'''
import json, os, pathlib, sys, tkinter as tk
state = pathlib.Path(os.environ["PC_AGENT_TEST_STATE"])
root = tk.Tk()
root.title("PC Agent Live Test")
root.geometry("520x300+220+180")
root.configure(bg="#F6F7FB")
count = 0
label = tk.Label(root, text="0", font=("Malgun Gothic", 20, "bold"), bg="#F6F7FB", fg="#111827")
label.place(x=24, y=24, width=200, height=44)
entry = tk.Entry(root, font=("Malgun Gothic", 13), relief="flat", highlightthickness=1)
entry.place(x=24, y=96, width=300, height=42)
btn = tk.Button(root, text="추가", font=("Malgun Gothic", 12, "bold"), bg="#2563EB", fg="white", relief="flat")
btn.place(x=340, y=96, width=120, height=42)
def rect(w):
    root.update_idletasks()
    return [w.winfo_rootx(), w.winfo_rooty(), w.winfo_width(), w.winfo_height()]
def publish():
    state.parent.mkdir(parents=True, exist_ok=True)
    tmp = state.with_suffix(".tmp")
    tmp.write_text(json.dumps({"count": count, "text": entry.get(), "rects": {"entry": rect(entry), "add": rect(btn), "label": rect(label)}}, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, state)
def add():
    global count
    if entry.get().strip():
        count += 1
        label.config(text=str(count))
        entry.delete(0, "end")
        publish()
btn.config(command=add)
root.bind("<Return>", lambda e: add())
root.after(100, publish); root.after(400, publish); root.after(900, publish)
root.mainloop()
'''


@unittest.skipUnless(LIVE, "set PC_AGENT_LIVE=1 on Windows with an interactive desktop")
class LiveWindowsTests(unittest.TestCase):
    def _make_settings(self, *, hud: bool = False) -> Settings:
        return Settings(agent_mode="mock", hud=hud, effort="low", max_side=768)

    def _spawn_test_app(self) -> tuple[subprocess.Popen, Path]:
        tmp = Path(tempfile.mkdtemp(prefix="pcagent-live-"))
        state = tmp / "state.json"
        env = os.environ.copy()
        env["PC_AGENT_TEST_STATE"] = str(state)
        proc = subprocess.Popen([sys.executable, "-c", TEST_APP_CODE], env=env)
        self.addCleanup(self._terminate, proc)
        for _ in range(60):
            if state.exists():
                try:
                    data = json.loads(state.read_text(encoding="utf-8"))
                    entry = data.get("rects", {}).get("entry", [0, 0, 0, 0])
                    if entry[2] > 10 and entry[3] > 10:
                        return proc, state
                except Exception:
                    pass
            time.sleep(0.1)
        self.fail("test app did not write its state file")

    @staticmethod
    def _terminate(proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except Exception:
                proc.kill()

    def _focus_test_window(self) -> int:
        import uiautomation as auto

        win = auto.WindowControl(searchDepth=1, Name="PC Agent Live Test")
        self.assertTrue(win.Exists(3), "test window not found")
        hwnd = int(win.NativeWindowHandle)
        win32.force_foreground(hwnd)
        time.sleep(0.35)
        return hwnd

    def test_capture_and_uia_nodes(self):
        proc, state = self._spawn_test_app()
        hwnd = self._focus_test_window()
        backend = ScreenBackend()
        captured = backend.capture_jpeg(max_side=640)
        self.assertTrue(captured.jpeg.startswith(b"\xff\xd8\xff"))
        self.assertLessEqual(max(captured.display.width, captured.display.height), 640)
        self.assertEqual(captured.display.screen_width, win32.virtual_screen_rect()[2])
        nodes = dump_ui_nodes(hwnd)
        self.assertIsInstance(nodes, list)
        for n in nodes:
            self.assertGreaterEqual(n.nx, 0)
            self.assertLessEqual(n.nx, 1000)
            self.assertGreaterEqual(n.ny, 0)
            self.assertLessEqual(n.ny, 1000)

    def test_runner_real_click_type_and_screenshot(self):
        proc, state = self._spawn_test_app()
        self._focus_test_window()
        data = json.loads(state.read_text(encoding="utf-8"))
        vx, vy, vw, vh = win32.virtual_screen_rect()

        def norm(rect):
            x, y, w, h = rect
            cx, cy = x + w / 2, y + h / 2
            return round((cx - vx) * 1000 / vw, 1), round((cy - vy) * 1000 / vh, 1)

        entry_nx, entry_ny = norm(data["rects"]["entry"])
        add_nx, add_ny = norm(data["rects"]["add"])
        plans = [
            {
                "thought": "입력 후 추가",
                "status": "할 일 입력 중",
                "reply": "",
                "done": False,
                "actions": [
                    {"type": "tap", "x": entry_nx, "y": entry_ny},
                    {"type": "wait", "ms": 250},
                    {"type": "type", "text": "우유 사기", "clear": True},
                    {"type": "tap", "x": add_nx, "y": add_ny},
                ],
            },
            {"thought": "완료", "status": "완료", "reply": "할 일을 추가했어요.", "done": True, "actions": []},
        ]

        class ScriptPlanner:
            def __init__(self):
                self.calls = 0
                self.requests = []

            def health(self):
                return {"ok": True, "provider": "script"}

            def plan_step(self, req):
                self.requests.append(req)
                raw = plans[min(self.calls, len(plans) - 1)]
                self.calls += 1
                return {"ok": True, "provider": "script", "model": "script", "plan": normalize_plan(raw)}

        settings = self._make_settings(hud=False)
        session = PcAgentSession(
            settings,
            app_index=AppIndex([]),
            use_ui_nodes=False,  # force real captures for both steps
            show_hud=False,
            show_ink=False,
            show_input=False,
        )
        self.addCleanup(session.close)
        planner = ScriptPlanner()
        runner = PcAgentRunner(session, planner, effort="low")
        result = runner.run("테스트 앱에 우유 사기 추가")
        self.assertEqual(result.outcome, OUTCOME_COMPLETED)
        self.assertEqual(result.summary, "할 일을 추가했어요.")
        self.assertEqual(len(planner.requests), 2)
        self.assertNotEqual(planner.requests[0].screen.image_base64, "")
        self.assertNotEqual(planner.requests[1].screen.image_base64, "")
        self.assertIn("PC Agent Live Test", planner.requests[0].foreground_app)
        self.assertEqual(len(planner.requests[1].history), 1)

        deadline = time.monotonic() + 3
        final = {}
        while time.monotonic() < deadline:
            final = json.loads(state.read_text(encoding="utf-8"))
            if final.get("count") == 1:
                break
            time.sleep(0.1)
        self.assertEqual(final.get("count"), 1, final)
        self.assertEqual(win32.foreground_window_info().get("process") != "", True)

    def test_overlay_starts_draws_and_closes_cleanly(self):
        win32.enable_dpi_awareness()
        ov = PcOverlay(enabled=True, show_hud=True, show_ink=True, show_input=True, exclude_from_capture=True)
        self.assertTrue(ov.start(), ov.error)
        self.addCleanup(ov.close)
        self.assertEqual(len(ov.hwnds), 2)
        styles = [win32.get_window_long(h, -20) for h in ov.hwnds]
        self.assertTrue(any(s & win32.WS_EX_TRANSPARENT for s in styles), "ink overlay must be click-through")
        self.assertTrue(any(s & win32.WS_EX_LAYERED for s in styles))
        ov.show_working("라이브 오버레이 테스트", "acting")
        ov.show_reply("오버레이가 정상적으로 표시됩니다.")
        ov.draw([(100, 100), (800, 100)], "cyan", 6, "라이브 라벨")
        ov.show_input(__import__("pc_agent.overlay", fromlist=["InputVisual"]).InputVisual("tap", ((960, 540),)))
        time.sleep(0.4)
        ov.clear_ink()
        ov.hide_hud()
        ov.close()
        self.assertIsNone(ov._thread)

    def test_control_ui_mock_session(self):
        settings = self._make_settings(hud=True)
        app = PcAgentControlApp(settings, initial_goal="테스트 목표", effort="low")
        outcome = {}

        def check_and_close():
            outcome["status"] = app.status_text
            outcome["reply"] = app.reply_text
            outcome["worker_alive"] = bool(app.worker is not None and app.worker.is_alive())
            overlay = app.session.overlay
            outcome["overlay_error"] = overlay.error if overlay is not None else "no-overlay"
            outcome["overlay_hwnds"] = len(overlay.hwnds) if overlay is not None else 0
            app._on_close()

        app.root.after(2400, check_and_close)
        app.root.mainloop()
        self.assertTrue(outcome.get("worker_alive"), outcome)
        self.assertEqual(outcome.get("status"), "완료 · 추가 지시 대기", outcome)
        self.assertIn("mock", outcome.get("reply", ""), outcome)
        self.assertEqual(outcome.get("overlay_error"), "", outcome)
        self.assertEqual(outcome.get("overlay_hwnds"), 2, outcome)


if __name__ == "__main__":
    unittest.main()
