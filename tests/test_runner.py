import threading
import unittest

from pc_agent.apps import AppEntry, AppIndex
from pc_agent.config import Settings
from pc_agent.planner import normalize_plan
from pc_agent.runner import (
    OUTCOME_CANCELLED,
    OUTCOME_COMPLETED,
    PHASE_ACTING,
    PHASE_CONNECTING,
    PHASE_LISTENING,
    PHASE_THINKING,
    PcAgentRunner,
    _max_steps_for,
    fast_local_nav_key,
    fast_local_open_app,
    preview_action_text,
)
from pc_agent.screen import CapturedScreen, Display
from pc_agent.session import PcAgentSession
from pc_agent.ui_nodes import UiNodeCandidate


class FakeScreenBackend:
    def __init__(self):
        self.captures = 0
        self.fp = 0
        self.display = Display(width=768, height=432, screen_width=1920, screen_height=1080)

    def fallback_display(self) -> Display:
        return self.display

    def capture_jpeg(self, max_side: int = 768, quality: int = 65) -> CapturedScreen:
        self.captures += 1
        return CapturedScreen(self.display, b"fake-jpeg-bytes")

    def fingerprint(self) -> str:
        self.fp += 1
        return f"fp-{self.fp}"


class FakeInput:
    def __init__(self):
        self.clicks = []
        self.long_presses = []
        self.drags = []
        self.scrolls = []
        self.types = []
        self.keys = []

    def click(self, x, y, button="left", hold_ms=50):
        self.clicks.append((x, y))

    def long_press(self, x, y, hold_ms=1000):
        self.long_presses.append((x, y, hold_ms))

    def drag(self, x1, y1, x2, y2, duration_ms=350):
        self.drags.append((x1, y1, x2, y2, duration_ms))

    def scroll(self, x, y, direction="down", amount=0.5):
        self.scrolls.append((x, y, direction, amount))

    def type_text(self, text, clear=False):
        self.types.append((text, clear))

    def press_key(self, key):
        if key not in {"enter", "back", "home", "delete", "tab", "recents"}:
            return False
        self.keys.append(key)
        return True


class FakeOverlay:
    def __init__(self):
        self.working = []
        self.replies = []
        self.stop_reasons = []
        self.inputs = []
        self.draws = []
        self.clears = 0

    def show_working(self, status, tone="acting", warning=False):
        self.working.append((status, tone, warning))

    def show_reply(self, text):
        self.replies.append(text)

    def show_stop_reason(self, reason):
        self.stop_reasons.append(reason)

    def show_input(self, visual):
        self.inputs.append(visual)

    def draw(self, normalized_points, color="cyan", size=5.0, label=None):
        self.draws.append((normalized_points, color, size, label))

    def clear_ink(self):
        self.clears += 1

    def close(self):
        pass


class FakeApps(AppIndex):
    def __init__(self):
        super().__init__([AppEntry("메모장", "notepad.exe", "exe", "notepad.exe")])
        self.opened = []
        self.launch_result = True

    def open(self, query):
        self.opened.append(query)
        return self.launch_result


class TestSession(PcAgentSession):
    def __init__(self, *, use_ui_nodes=False, nodes=None, foreground="Test App (test.exe)"):
        self.screen = FakeScreenBackend()
        self.input = FakeInput()
        self.overlay = FakeOverlay()
        self.apps = FakeApps()
        self._nodes = list(nodes or [])
        self._foreground = foreground
        settings = Settings(agent_mode="mock", hud=False)
        super().__init__(
            settings,
            overlay=self.overlay,
            screen_backend=self.screen,
            input_backend=self.input,
            app_index=self.apps,
            use_ui_nodes=use_ui_nodes,
            show_hud=False,
            show_ink=False,
            show_input=False,
            owns_overlay=False,
        )

    def foreground_app(self):
        return self._foreground

    def dump_ui_nodes(self):
        if not self.use_ui_nodes:
            return []
        return list(self._nodes)


class RecordingPlanner:
    def __init__(self, plans=None, fn=None):
        self.plans = list(plans or [])
        self.fn = fn
        self.requests = []
        self.calls = 0

    def health(self):
        return {"ok": True, "configured": True, "provider": "test"}

    def plan_step(self, req):
        self.requests.append(req)
        idx = self.calls
        self.calls += 1
        if self.fn is not None:
            raw = self.fn(req, idx)
        else:
            raw = self.plans[min(idx, len(self.plans) - 1)]
        plan = normalize_plan(raw)
        return {"ok": True, "provider": "test", "model": "test", "plan": plan}


class RunnerLoopTests(unittest.TestCase):
    def _make(self, plans=None, fn=None, *, use_ui_nodes=False, nodes=None, **runner_kwargs):
        session = TestSession(use_ui_nodes=use_ui_nodes, nodes=nodes)
        planner = RecordingPlanner(plans, fn=fn)
        runner = PcAgentRunner(session, planner, **runner_kwargs)
        return session, planner, runner

    def test_loop_executes_actions_and_records_history(self):
        plans = [
            {
                "thought": "입력",
                "status": "입력하는 중",
                "reply": "",
                "done": False,
                "actions": [
                    {"type": "tap", "x": 500, "y": 500},
                    {"type": "wait", "ms": 80},
                    {"type": "type", "text": "우유 사기", "clear": True},
                ],
            },
            {"thought": "끝", "status": "완료", "reply": "할 일을 추가했어요.", "done": True, "actions": []},
        ]
        session, planner, runner = self._make(plans)
        progress = []
        result = runner.run("할 일 추가", progress.append)

        self.assertEqual(result.outcome, OUTCOME_COMPLETED)
        self.assertEqual(result.summary, "할 일을 추가했어요.")
        self.assertEqual(result.effects, 2)  # tap + type (+ wait has no effect)
        self.assertEqual([s.kind for s in result.steps], ["tap", "wait", "type"])
        self.assertTrue(all(s.status == "ok" for s in result.steps))
        self.assertEqual(session.input.clicks, [(960, 540)])
        self.assertEqual(session.input.types, [("우유 사기", True)])
        self.assertEqual(list(dict.fromkeys(session.overlay.replies)), ["할 일을 추가했어요."])
        self.assertTrue(any(getattr(v, "kind", "") == "tap" for v in session.overlay.inputs))
        phases = [p.phase for p in progress]
        self.assertIn(PHASE_CONNECTING, phases)
        self.assertIn(PHASE_THINKING, phases)
        self.assertIn(PHASE_ACTING, phases)
        self.assertEqual(phases[-1], PHASE_LISTENING)

        self.assertEqual(len(planner.requests), 2)
        first = planner.requests[0]
        self.assertEqual(first.goal, "할 일 추가")
        self.assertEqual(first.step, 1)
        self.assertEqual(first.max_steps, 14)
        self.assertEqual(first.screen.width, 768)
        self.assertEqual(first.screen.screen_width, 1920)
        self.assertNotEqual(first.screen.image_base64, "")
        self.assertEqual(first.foreground_app, "Test App (test.exe)")
        self.assertEqual(first.installed_apps, ["메모장|notepad.exe"])
        self.assertEqual(first.ui_nodes, [])
        self.assertIsNone(first.previous_reply)

        second = planner.requests[1]
        self.assertEqual(second.step, 2)
        self.assertEqual(len(second.history), 1)
        entry = second.history[0]
        self.assertEqual(entry.step, 1)
        self.assertIn("탭 (960, 540)", entry.action)
        self.assertIn("80ms 대기", entry.action)
        self.assertIn("텍스트 입력: 우유 사기", entry.action)
        self.assertEqual(entry.result, "동작 완료. 현재 화면을 확인하세요.")
        self.assertEqual(entry.status, "입력하는 중")
        self.assertIsNone(second.previous_reply)
        self.assertEqual(session.screen.captures, 2)

    def test_tree_only_then_need_screen_forces_capture(self):
        nodes = [
            UiNodeCandidate(0, "저장", "save", True, False, False, 100, 100, 192, 108),
            UiNodeCandidate(1, "취소", "cancel", True, False, False, 200, 100, 384, 108),
            UiNodeCandidate(2, "목록", "list", False, False, True, 500, 500, 960, 540),
        ]
        plans = [
            {"thought": "", "status": "화면 필요", "reply": "", "done": False, "actions": [{"type": "need_screen"}]},
            {"thought": "", "status": "완료", "reply": "화면 확인 완료", "done": True, "actions": []},
        ]
        session, planner, runner = self._make(plans, use_ui_nodes=True, nodes=nodes)
        result = runner.run("테스트")
        self.assertEqual(result.outcome, OUTCOME_COMPLETED)
        self.assertEqual(result.summary, "화면 확인 완료")
        self.assertEqual(len(planner.requests), 2)
        first = planner.requests[0]
        self.assertEqual(first.screen.image_base64, "")
        self.assertEqual(len(first.ui_nodes), 3)
        self.assertEqual(first.ui_nodes[0].label, "저장")
        second = planner.requests[1]
        self.assertNotEqual(second.screen.image_base64, "")
        self.assertEqual(session.screen.captures, 1)

    def test_few_nodes_still_capture_screen(self):
        nodes = [UiNodeCandidate(0, "저장", "save", True, False, False, 100, 100, 192, 108)]
        plans = [{"thought": "", "status": "완료", "reply": "끝", "done": True, "actions": []}]
        session, planner, runner = self._make(plans, use_ui_nodes=True, nodes=nodes)
        result = runner.run("테스트")
        self.assertEqual(result.outcome, OUTCOME_COMPLETED)
        self.assertNotEqual(planner.requests[0].screen.image_base64, "")
        self.assertEqual(len(planner.requests[0].ui_nodes), 1)
        self.assertEqual(session.screen.captures, 1)

    def test_click_node_and_draw_label(self):
        nodes = [UiNodeCandidate(0, "저장 버튼", "saveBtn", True, False, False, 250, 250, 123, 456)]
        plans = [
            {
                "thought": "",
                "status": "클릭",
                "reply": "",
                "done": False,
                "actions": [
                    {"type": "click_node", "node_id": 0},
                    {"type": "draw", "points": [[100, 200], [500, 200]], "color": "cyan", "size": 6, "label": "여기를 클릭"},
                ],
            },
            {"thought": "", "status": "완료", "reply": "끝", "done": True, "actions": []},
        ]
        session, planner, runner = self._make(plans, use_ui_nodes=True, nodes=nodes)
        progress = []
        result = runner.run("테스트", progress.append)
        self.assertEqual(result.outcome, OUTCOME_COMPLETED)
        self.assertEqual(session.input.clicks, [(123, 456)])
        self.assertEqual(len(session.overlay.draws), 1)
        points, color, size, label = session.overlay.draws[0]
        self.assertEqual(points, [(100.0, 200.0), (500.0, 200.0)])
        self.assertEqual(color, "cyan")
        self.assertEqual(size, 6.0)
        self.assertEqual(label, "여기를 클릭")
        self.assertIn("여기를 클릭", session.overlay.replies)
        self.assertIn("끝", session.overlay.replies)
        acting = [p for p in progress if p.phase == PHASE_ACTING]
        self.assertTrue(any("'저장 버튼' 클릭" in p.status_line for p in acting))

    def test_failed_action_recorded_in_history(self):
        plans = [
            {"thought": "", "status": "시도", "reply": "", "done": False, "actions": [{"type": "click_node", "node_id": 99}]},
            {"thought": "", "status": "완료", "reply": "끝", "done": True, "actions": []},
        ]
        session, planner, runner = self._make(plans)
        result = runner.run("테스트")
        self.assertEqual(result.outcome, OUTCOME_COMPLETED)
        self.assertEqual(result.steps[0].status, "failed")
        self.assertIn("찾지 못했습니다", result.steps[0].detail)
        history = planner.requests[1].history
        self.assertEqual(len(history), 1)
        self.assertIn("일부 동작을 실행하지 못했습니다", history[0].result)

    def test_open_app_and_nav_fast_paths(self):
        session, planner, runner = self._make([{"done": True, "actions": [], "reply": "unused"}])
        result = runner.run("메모장 열어줘")
        self.assertEqual(result.outcome, OUTCOME_COMPLETED)
        self.assertEqual(session.apps.opened, ["메모장"])
        self.assertEqual(result.summary, "메모장 앱을 열었어요.")
        self.assertEqual(len(planner.requests), 0)

        session2, planner2, runner2 = self._make([{"done": True, "actions": [], "reply": "unused"}])
        result2 = runner2.run("홈")
        self.assertEqual(result2.outcome, OUTCOME_COMPLETED)
        self.assertEqual(session2.input.keys, ["home"])
        self.assertIn("홈 완료했어요.", result2.summary)
        self.assertEqual(len(planner2.requests), 0)

    def test_max_steps_limit(self):
        plans = [{"thought": "", "status": "대기", "reply": "", "done": False, "actions": [{"type": "wait", "ms": 80}]}]
        session, planner, runner = self._make(plans, effort="none", max_steps=2)
        result = runner.run("테스트")
        self.assertEqual(result.outcome, OUTCOME_COMPLETED)
        self.assertIn("최대 2단계", result.summary)
        self.assertEqual(len(planner.requests), 2)
        self.assertEqual(len(result.steps), 2)

    def test_stop_cancels_run(self):
        holder = {}
        plans = [{"done": False, "actions": [{"type": "wait", "ms": 80}]}]

        def fn(req, idx):
            if idx == 1:
                holder["runner"].stop()
            return plans[0]

        session, planner, runner = self._make(fn=fn)
        holder["runner"] = runner
        result = runner.run("테스트")
        self.assertEqual(result.outcome, OUTCOME_CANCELLED)
        self.assertEqual(result.summary, "세션을 중지했습니다.")

    def test_follow_up_session_loop(self):
        plans = [
            {"thought": "", "status": "완료", "reply": "첫 목표 완료", "done": True, "actions": []},
            {"thought": "", "status": "완료", "reply": "두 번째 완료", "done": True, "actions": []},
        ]
        session, planner, runner = self._make(plans)
        sent = {"first": False}
        progress = []

        def on_progress(p):
            progress.append(p)
            if p.phase == PHASE_LISTENING and p.latest_reply == "첫 목표 완료" and not sent["first"]:
                sent["first"] = True
                runner.send_follow_up("두 번째 목표")
            elif p.phase == PHASE_LISTENING and p.latest_reply == "두 번째 완료":
                runner.stop()

        holder = {}
        thread = threading.Thread(target=lambda: holder.setdefault("result", runner.run("첫 목표", on_progress, wait_for_follow_ups=True)))
        thread.start()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        result = holder["result"]
        self.assertEqual(result.outcome, OUTCOME_CANCELLED)
        self.assertEqual(result.latest_reply, "두 번째 완료")
        self.assertEqual([r.goal for r in planner.requests], ["첫 목표", "두 번째 목표"])
        self.assertEqual(list(dict.fromkeys(session.overlay.replies)), ["첫 목표 완료", "두 번째 완료"])


class HelperTests(unittest.TestCase):
    def test_max_steps_for(self):
        self.assertEqual(_max_steps_for("none"), 10)
        self.assertEqual(_max_steps_for("xlow"), 10)
        self.assertEqual(_max_steps_for("low"), 14)
        self.assertEqual(_max_steps_for("medium"), 20)
        self.assertEqual(_max_steps_for("high"), 28)
        self.assertEqual(_max_steps_for("unknown"), 14)

    def test_fast_local_nav_key(self):
        self.assertEqual(fast_local_nav_key("홈"), "home")
        self.assertEqual(fast_local_nav_key("바탕화면 보기"), "home")
        self.assertEqual(fast_local_nav_key("go back"), "back")
        self.assertEqual(fast_local_nav_key("최근 앱"), "recents")
        self.assertIsNone(fast_local_nav_key("메모장 열어줘"))

    def test_fast_local_open_app(self):
        self.assertEqual(fast_local_open_app("메모장 열어줘"), "메모장")
        self.assertEqual(fast_local_open_app("open notepad"), "notepad")
        self.assertEqual(fast_local_open_app("카카오톡 실행해줘"), "카카오톡")
        self.assertIsNone(fast_local_open_app("open chrome and search cats"))
        self.assertIsNone(fast_local_open_app("메모장에서 검색해줘"))
        self.assertIsNone(fast_local_open_app("메모장 열고 검색하고"))
        self.assertIsNone(fast_local_open_app("그냥 질문"))

    def test_preview_action_text(self):
        self.assertEqual(preview_action_text(None), "다음 동작 준비 중")
        self.assertEqual(preview_action_text({"type": "open_app", "app": "메모장"}), "메모장 앱을 열게요")
        self.assertEqual(preview_action_text({"type": "click_node", "node_id": 2}), "화면 항목(#2)을 누를게요")
        self.assertEqual(preview_action_text({"type": "type", "text": "abcdefghijklmnopqrstuvwxyz"}), "'abcdefghijklmnop' 입력할게요")
        self.assertEqual(preview_action_text({"type": "draw"}), "화면에 표시할게요")


if __name__ == "__main__":
    unittest.main()
