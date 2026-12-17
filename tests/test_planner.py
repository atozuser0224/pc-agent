import json
import unittest

import httpx

from pc_agent.config import Settings
from pc_agent.planner import (
    DeepSeekPlanner,
    MockPlanner,
    PlannerError,
    _user_prompt,
    build_planner,
    normalize_action,
    normalize_plan,
    parse_model_json,
)
from pc_agent.protocol import HistoryEntry, ScreenInfo, StepRequest, UiNode


def _settings(**overrides) -> Settings:
    base = dict(
        deepseek_api_key="sk-test-key-123456",
        deepseek_base_url="https://example.test/v1",
        deepseek_model="test-model",
        agent_mode="live",
        effort="low",
    )
    base.update(overrides)
    return Settings(**base)


def _request(**overrides) -> StepRequest:
    base = dict(
        goal="메모장에 오늘 할 일을 입력해줘",
        step=1,
        max_steps=5,
        screen=ScreenInfo(
            width=768,
            height=432,
            screen_width=1920,
            screen_height=1080,
            image_base64="aGVsbG8=" * 8,
            mime_type="image/jpeg",
        ),
        history=[HistoryEntry(step=1, action="tap (500,500)", result="동작 완료", status="진행 중")],
        follow_ups=["짧게 써"],
        previous_reply="이전 답변",
        effort="low",
        installed_apps=["메모장|notepad.exe", "설정|ms-settings:"],
        ui_nodes=[UiNode(id=0, label="저장", view_id="saveButton", clickable=True, x=500, y=500)],
        foreground_app="Test App (test.exe)",
    )
    base.update(overrides)
    return StepRequest(**base)


class NormalizeActionTests(unittest.TestCase):
    def test_aliases_and_basic_actions(self):
        self.assertEqual(normalize_action({"action": "click", "x": 500, "y": 250}), {"type": "tap", "x": 500.0, "y": 250.0})
        self.assertEqual(normalize_action({"type": "longpress", "point": [100, 200]}), {"type": "long_press", "x": 100.0, "y": 200.0})
        self.assertEqual(normalize_action({"kind": "drag", "from": {"x": 10, "y": 20}, "to": [800, 900]}), {
            "type": "swipe", "x1": 10.0, "y1": 20.0, "x2": 800.0, "y2": 900.0, "duration_ms": 350
        })
        self.assertEqual(normalize_action({"type": "launch_app", "name": "메모장"}), {"type": "open_app", "app": "메모장"})
        self.assertEqual(normalize_action({"type": "tap_node", "id": 3}), {"type": "click_node", "node_id": 3})
        self.assertEqual(normalize_action({"type": "screenshot"}), {"type": "need_screen"})
        self.assertEqual(normalize_action({"type": "sleep", "seconds": 1}), {"type": "wait", "ms": 1000})
        self.assertEqual(normalize_action({"type": "clear"}), {"type": "clear_ink"})
        self.assertEqual(normalize_action({"type": "done"}), None)
        self.assertEqual(normalize_action({"type": "finish"}), None)

    def test_tap_and_bounds(self):
        with self.assertRaises(ValueError):
            normalize_action({"type": "tap", "x": 1001, "y": 0})
        with self.assertRaises(ValueError):
            normalize_action({"type": "tap", "x": "abc", "y": 0})
        with self.assertRaises(ValueError):
            normalize_action({"type": "tap", "x": True, "y": 0})

    def test_swipe_duration_and_scroll(self):
        act = normalize_action({"type": "swipe", "x1": 0, "y1": 0, "x2": 100, "y2": 100, "duration": 10})
        self.assertEqual(act["duration_ms"], 120)
        act = normalize_action({"type": "swipe", "x1": 0, "y1": 0, "x2": 100, "y2": 100, "duration_ms": 9999})
        self.assertEqual(act["duration_ms"], 1800)
        act = normalize_action({"type": "scroll", "x": 500, "y": 500, "direction": "down", "amount": 5})
        self.assertEqual(act, {"type": "scroll", "x": 500.0, "y": 500.0, "direction": "down", "amount": 1.0})
        with self.assertRaises(ValueError):
            normalize_action({"type": "scroll", "direction": "left"})

    def test_type_and_key(self):
        self.assertEqual(normalize_action({"type": "type", "text": "우유 사기", "clear": True}), {"type": "type", "text": "우유 사기", "clear": True})
        self.assertEqual(normalize_action({"type": "key", "key": "space"}), {"type": "type", "text": " ", "clear": False})
        self.assertEqual(normalize_action({"type": "key", "key": "ESC"}), {"type": "key", "key": "back"})
        with self.assertRaises(ValueError):
            normalize_action({"type": "key", "key": "f13"})
        with self.assertRaises(ValueError):
            normalize_action({"type": "type", "text": ""})
        with self.assertRaises(ValueError):
            normalize_action({"type": "type", "text": "x" * 601})

    def test_draw_and_clear(self):
        act = normalize_action({"type": "draw", "points": [[10, 20], [30, 40]], "label": "여기", "color": "neon", "size": 100})
        self.assertEqual(act["type"], "draw")
        self.assertEqual(act["label"], "여기")
        self.assertEqual(act["color"], "cyan")  # unknown colors fall back
        self.assertEqual(act["size"], 64.0)
        self.assertEqual(act["points"], [[10.0, 20.0], [30.0, 40.0]])
        default_colored = normalize_action({"type": "draw", "points": [[1, 2]], "label": "라벨"})
        self.assertEqual(default_colored["color"], "primary")
        self.assertEqual(default_colored["size"], 22.0)
        with self.assertRaises(ValueError):
            normalize_action({"type": "draw", "points": []})

    def test_unknown_action(self):
        with self.assertRaises(ValueError):
            normalize_action({"type": "explode"})


class NormalizePlanTests(unittest.TestCase):
    def test_plan_defaults_and_limits(self):
        raw = {
            "thought": "t" * 600,
            "status": "s" * 100,
            "reply": "r" * 1000,
            "done": "true",
            "actions": [{"type": "wait", "ms": 80}] * 9,
        }
        plan = normalize_plan(raw)
        self.assertTrue(plan["done"])
        self.assertEqual(len(plan["actions"]), 5)
        self.assertEqual(len(plan["thought"]), 500)
        self.assertEqual(len(plan["status"]), 60)
        self.assertEqual(len(plan["reply"]), 900)

    def test_no_actions_not_done_is_invalid(self):
        with self.assertRaises(ValueError):
            normalize_plan({"done": False, "actions": []})
        plan = normalize_plan({"done": True, "actions": [{"type": "done"}]})
        self.assertTrue(plan["done"])
        self.assertEqual(plan["actions"], [])
        self.assertEqual(plan["status"], "완료")

    def test_parse_fenced_json(self):
        deck = '이것은 설명\n```json\n{"done": true, "actions": []}\n```\n끝'
        self.assertEqual(parse_model_json(deck)["done"], True)
        plain = '앞 텍스트 {"ok": 1} 뒤 텍스트'
        self.assertEqual(parse_model_json(plain), {"ok": 1})
        with self.assertRaises(ValueError):
            parse_model_json("")


class DeepSeekPlannerTests(unittest.TestCase):
    def _planner(self, handler, settings=None):
        transport = httpx.MockTransport(handler)
        planner = DeepSeekPlanner(settings or _settings(), transport=transport)
        self.addCleanup(planner.close)
        return planner

    def test_request_payload_and_retry(self):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            calls.append({"headers": dict(request.headers), "body": body, "url": str(request.url)})
            if len(calls) == 1:
                content = "설명이 섞여서 JSON이 아닙니다"
            else:
                content = json.dumps(
                    {
                        "thought": "저장 클릭",
                        "status": "저장하는 중",
                        "reply": "",
                        "done": False,
                        "actions": [{"type": "click_node", "node_id": 0}],
                    },
                    ensure_ascii=False,
                )
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}], "usage": {"prompt_tokens": 10}})

        planner = self._planner(handler)
        result = planner.plan_step(_request())
        self.assertTrue(result["ok"])
        self.assertEqual(result["provider"], "deepseek")
        self.assertEqual(result["model"], "test-model")
        self.assertEqual(result["usage"], {"prompt_tokens": 10})
        self.assertEqual(result["plan"]["actions"], [{"type": "click_node", "node_id": 0}])
        self.assertEqual(len(calls), 2)

        first = calls[0]
        self.assertEqual(first["url"], "https://example.test/v1/chat/completions")
        self.assertEqual(first["headers"]["authorization"], "Bearer sk-test-key-123456")
        self.assertEqual(first["body"]["model"], "test-model")
        self.assertEqual(first["body"]["temperature"], 0.1)
        self.assertEqual(first["body"]["max_tokens"], 900)
        self.assertEqual(first["body"]["response_format"], {"type": "json_object"})
        self.assertEqual(first["body"]["reasoning_effort"], "low")
        user_content = first["body"]["messages"][1]["content"]
        self.assertEqual(user_content[0]["type"], "text")
        self.assertIn("data:image/jpeg;base64,", user_content[1]["image_url"]["url"])
        prompt_text = user_content[0]["text"]
        self.assertIn("현재 목표:\n메모장에 오늘 할 일을 입력해줘", prompt_text)
        self.assertIn("단계: 1 / 5", prompt_text)
        self.assertIn("[0] 저장 (saveButton) [클릭] @(500,500)", prompt_text)
        self.assertIn("메모장|notepad.exe", prompt_text)
        self.assertIn("현재 포그라운드 앱(창): Test App (test.exe)", prompt_text)
        self.assertIn("사용자 추가 지시:", prompt_text)
        self.assertIn("이전 최종 답변:", prompt_text)

        second = calls[1]
        self.assertNotIn("reasoning_effort", second["body"])
        self.assertEqual(second["body"]["messages"][-2]["role"], "assistant")
        self.assertIn("스키마와 맞지 않습니다", second["body"]["messages"][-1]["content"])

    def test_http_error_mapping(self):
        cases = [
            (401, "인증", 502),
            (403, "권한", 502),
            (429, "한도", 429),
            (500, "HTTP 500", 502),
        ]
        for status, needle, expected in cases:
            with self.subTest(status=status):
                planner = self._planner(lambda req, s=status: httpx.Response(s, json={"error": {"message": "detail"}}))
                with self.assertRaises(PlannerError) as ctx:
                    planner.plan_step(_request())
                self.assertEqual(ctx.exception.status_code, expected)
                self.assertIn(needle, ctx.exception.message)

    def test_timeout_maps_to_504(self):
        def handler(request):
            raise httpx.ReadTimeout("slow", request=request)

        planner = self._planner(handler)
        with self.assertRaises(PlannerError) as ctx:
            planner.plan_step(_request())
        self.assertEqual(ctx.exception.status_code, 504)

    def test_health_and_unconfigured(self):
        planner = DeepSeekPlanner(_settings(deepseek_api_key=""))
        health = planner.health()
        self.assertFalse(health["ok"])
        self.assertFalse(health["configured"])
        with self.assertRaises(PlannerError) as ctx:
            planner.plan_step(_request())
        self.assertEqual(ctx.exception.status_code, 503)
        planner.close()

    def test_requires_image_or_nodes(self):
        planner = self._planner(lambda req: httpx.Response(500, json={}))
        req = _request(screen=ScreenInfo(10, 10, 10, 10, "", "image/jpeg"), ui_nodes=[])
        with self.assertRaises(PlannerError) as ctx:
            planner.plan_step(req)
        self.assertEqual(ctx.exception.status_code, 400)

    def test_tree_only_prompt_has_no_image(self):
        captured = []

        def handler(request):
            captured.append(json.loads(request.content))
            content = json.dumps({"thought": "", "status": "ok", "reply": "끝", "done": True, "actions": []})
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

        planner = self._planner(handler)
        req = _request(screen=ScreenInfo(768, 432, 1920, 1080, "", "image/jpeg"))
        planner.plan_step(req)
        user_content = captured[0]["messages"][1]["content"]
        self.assertIsInstance(user_content, str)
        self.assertNotIn("reasoning_effort", captured[0])


class MockAndConfigTests(unittest.TestCase):
    def test_mock_planner_script(self):
        planner = MockPlanner([{"done": False, "actions": [{"type": "wait", "ms": 80}]}, {"done": True, "actions": [], "reply": "끝"}])
        self.assertTrue(planner.health()["ok"])
        first = planner.plan_step(_request())
        self.assertEqual(first["plan"]["actions"], [{"type": "wait", "ms": 80}])
        second = planner.plan_step(_request())
        self.assertTrue(second["plan"]["done"])
        self.assertEqual(second["plan"]["reply"], "끝")
        # clamp to last script item
        third = planner.plan_step(_request())
        self.assertTrue(third["plan"]["done"])

    def test_build_planner_modes(self):
        mock = build_planner(Settings(agent_mode="mock"))
        self.assertIsInstance(mock, MockPlanner)
        live = build_planner(_settings())
        self.assertIsInstance(live, DeepSeekPlanner)
        # never call remote in this test
        live.close()

    def test_env_precedence(self):
        env = {"OPEN_GATEWAY_API_KEY": "og-key-12345678", "DEEPSEEK_API_KEY": "ds-key-12345678"}
        s = Settings.from_env(env=env, load_env_files=False)
        self.assertEqual(s.deepseek_api_key, "og-key-12345678")
        self.assertEqual(s.deepseek_base_url, "https://apis.opengateway.ai/v1")
        self.assertEqual(s.deepseek_model, "deepseek/deepseek-v4.1-flash-eco")
        env2 = {"DEEPSEEK_API_KEY": "ds-key-12345678", "DEEPSEEK_MODEL": "custom-model", "AGENT_MODE": "nonsense", "PC_AGENT_EFFORT": "extreme", "PC_AGENT_MAX_SIDE": "99999"}
        s2 = Settings.from_env(env=env2, load_env_files=False)
        self.assertEqual(s2.deepseek_base_url, "https://api.deepseek.com/v1")
        self.assertEqual(s2.deepseek_model, "custom-model")
        self.assertEqual(s2.agent_mode, "auto")
        self.assertEqual(s2.effort, "low")
        self.assertEqual(s2.max_side, 1600)
        s3 = Settings.from_env(env={"DEEPSEEK_API_KEY": "your_deepseek_api_key"}, load_env_files=False)
        self.assertFalse(s3.has_deepseek_key)
        self.assertNotIn("api_key", s3.as_public_dict())

    def test_user_prompt_empty_history(self):
        req = _request(history=[], ui_nodes=[], installed_apps=[], follow_ups=[], previous_reply=None, foreground_app="")
        text = _user_prompt(req)
        self.assertIn("이전 실행 기록:\n(없음)", text)
        self.assertNotIn("현재 화면 UI 요소 목록", text)
        self.assertNotIn("PC에 설치된 앱 목록", text)


if __name__ == "__main__":
    unittest.main()
