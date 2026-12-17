import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from pc_agent.apps import AppEntry, AppIndex
from pc_agent.config import Settings
from pc_agent.mcp_server import PcAgentMCPServer
from pc_agent.planner import MockPlanner, PlannerError, normalize_plan
from pc_agent.screen import CapturedScreen, Display
from pc_agent.session import PcAgentSession
from pc_agent.ui_nodes import UiNodeCandidate

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class FakeScreen:
    def __init__(self):
        self.display = Display(width=768, height=432, screen_width=1920, screen_height=1080)
        self.captures = 0

    def fallback_display(self):
        return self.display

    def capture_jpeg(self, max_side=768, quality=65):
        self.captures += 1
        return CapturedScreen(self.display, b"fake-jpeg-bytes")

    def fingerprint(self):
        return "fp"


class FakeInput:
    def __init__(self):
        self.clicks = []
        self.types = []

    def click(self, x, y, button="left", hold_ms=50):
        self.clicks.append((x, y))

    def long_press(self, x, y, hold_ms=1000):
        pass

    def drag(self, x1, y1, x2, y2, duration_ms=350):
        pass

    def scroll(self, x, y, direction="down", amount=0.5):
        pass

    def type_text(self, text, clear=False):
        self.types.append((text, clear))

    def press_key(self, key):
        return True


class FakeOverlay:
    def __init__(self):
        self.replies = []
        self.draws = []
        self.clears = 0

    def show_working(self, status, tone="acting", warning=False):
        pass

    def show_reply(self, text):
        self.replies.append(text)

    def show_stop_reason(self, reason):
        pass

    def show_input(self, visual):
        pass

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

    def open(self, query):
        self.opened.append(query)
        return True


class FakeSession(PcAgentSession):
    def __init__(self, nodes=None):
        self.screen = FakeScreen()
        self.input = FakeInput()
        self.overlay = FakeOverlay()
        self.apps = FakeApps()
        self._nodes = list(
            nodes
            if nodes is not None
            else [UiNodeCandidate(0, "저장", "save", True, False, False, 500, 500, 960, 540)]
        )
        super().__init__(
            Settings(agent_mode="mock", hud=False),
            overlay=self.overlay,
            screen_backend=self.screen,
            input_backend=self.input,
            app_index=self.apps,
            use_ui_nodes=True,
            show_hud=False,
            show_ink=False,
            show_input=False,
            owns_overlay=False,
        )

    def foreground_app(self):
        return "Test App (test.exe)"

    def foreground_hwnd(self):
        return 0

    def dump_ui_nodes(self):
        return list(self._nodes)


class RecordingPlanner:
    def __init__(self, plans=None, error=None):
        self.plans = list(plans or [])
        self.error = error
        self.requests = []

    def health(self):
        return {"ok": True, "provider": "test", "model": "test", "configured": True, "base_url": "", "error": ""}

    def plan_step(self, req):
        self.requests.append(req)
        if self.error is not None:
            raise self.error
        if not self.plans:
            raw = {"thought": "", "status": "완료", "reply": "테스트 완료", "done": True, "actions": []}
        else:
            raw = self.plans[min(len(self.requests) - 1, len(self.plans) - 1)]
        return {"ok": True, "provider": "test", "model": "test", "latency_ms": 1, "plan": normalize_plan(raw), "usage": {}}


def _read_text(result: dict) -> dict:
    return json.loads(result["content"][0]["text"])


class McpProtocolTests(unittest.TestCase):
    def setUp(self):
        self.server = PcAgentMCPServer(Settings(agent_mode="mock", hud=False), planner=RecordingPlanner(), session=FakeSession())
        self.addCleanup(self.server.close)

    def test_initialize_and_ping(self):
        resp = self.server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
        )
        self.assertEqual(resp["id"], 1)
        self.assertEqual(resp["result"]["protocolVersion"], "2025-03-26")
        self.assertIn("tools", resp["result"]["capabilities"])
        self.assertEqual(resp["result"]["serverInfo"]["name"], "pc-agent")
        self.assertIn("Never automate passwords", resp["result"]["instructions"])

        resp2 = self.server.handle_message(
            {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}}
        )
        self.assertEqual(resp2["result"]["protocolVersion"], "2025-06-18")

        self.assertIsNone(self.server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        ping = self.server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "ping"})
        self.assertEqual(ping["result"], {})

    def test_tools_list_and_errors(self):
        resp = self.server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = {t["name"] for t in resp["result"]["tools"]}
        self.assertEqual(
            names,
            {
                "pc_agent_health",
                "pc_agent_capture",
                "pc_agent_ui_nodes",
                "pc_agent_apps",
                "pc_agent_plan",
                "pc_agent_run_goal",
                "pc_agent_act",
                "pc_agent_stop",
            },
        )
        for tool in resp["result"]["tools"]:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertTrue(tool["description"])

        unknown = self.server.handle_message({"jsonrpc": "2.0", "id": 9, "method": "no/such"})
        self.assertEqual(unknown["error"]["code"], -32601)
        self.assertIsNone(self.server.handle_message({"jsonrpc": "2.0", "method": "no/such"}))
        bad = self.server.handle_message({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": 1}})
        self.assertEqual(bad["error"]["code"], -32602)
        invalid = self.server.handle_message("not-an-object")  # type: ignore[arg-type]
        self.assertEqual(invalid["error"]["code"], -32600)

    def test_health_tool(self):
        resp = self.server.call_tool("pc_agent_health", {})
        data = _read_text(resp)
        self.assertTrue(data["ok"])
        self.assertEqual(data["planner"]["provider"], "test")
        self.assertEqual(data["display"]["screen_width"], 1920)
        self.assertEqual(data["foreground_app"], "Test App (test.exe)")

    def test_capture_and_apps_tools(self):
        resp = self.server.call_tool("pc_agent_capture", {"include_image": True, "include_ui_nodes": True, "include_apps": True})
        self.assertEqual(len(resp["content"]), 2)
        meta = json.loads(resp["content"][0]["text"])
        self.assertTrue(meta["ok"])
        self.assertEqual(meta["width"], 768)
        self.assertEqual(meta["screen_width"], 1920)
        self.assertNotIn("image_base64", meta)
        image = resp["content"][1]
        self.assertEqual(image["type"], "image")
        self.assertEqual(image["mimeType"], "image/jpeg")
        self.assertEqual(base64.b64decode(image["data"]), b"fake-jpeg-bytes")
        self.assertEqual(len(meta["ui_nodes"]), 1)
        self.assertEqual(meta["apps"], ["메모장|notepad.exe"])

        apps = _read_text(self.server.call_tool("pc_agent_apps", {"limit": 5}))
        self.assertEqual(apps["apps"], ["메모장|notepad.exe"])

    def test_plan_tool_auto_context_and_explicit(self):
        planner: RecordingPlanner = self.server.planner  # type: ignore[assignment]
        resp = self.server.call_tool("pc_agent_plan", {"goal": "메모장 작성", "step": 2, "max_steps": 9, "effort": "medium"})
        data = _read_text(resp)
        self.assertTrue(data["ok"])
        self.assertEqual(len(planner.requests), 1)
        req = planner.requests[0]
        self.assertEqual(req.goal, "메모장 작성")
        self.assertEqual(req.step, 2)
        self.assertEqual(req.max_steps, 9)
        self.assertEqual(req.effort, "medium")
        self.assertNotEqual(req.screen.image_base64, "")
        self.assertEqual(len(req.ui_nodes), 1)
        self.assertEqual(req.installed_apps, ["메모장|notepad.exe"])
        self.assertEqual(req.foreground_app, "Test App (test.exe)")

        explicit_screen = {
            "width": 100,
            "height": 100,
            "screen_width": 100,
            "screen_height": 100,
            "image_base64": "A" * 32,
            "mime_type": "image/png",
        }
        explicit_nodes = [{"id": 7, "label": "확인", "clickable": True, "x": 250, "y": 750}]
        resp2 = self.server.call_tool(
            "pc_agent_plan",
            {
                "goal": "명시 입력",
                "screen": explicit_screen,
                "ui_nodes": explicit_nodes,
                "installed_apps": ["A|a.exe"],
                "foreground_app": "Explicit",
                "history": [{"step": 1, "action": "tap", "result": "ok", "status": "s"}],
                "follow_ups": ["추가"],
                "previous_reply": "이전",
            },
        )
        self.assertTrue(_read_text(resp2)["ok"])
        req2 = planner.requests[1]
        self.assertEqual(req2.screen.mime_type, "image/png")
        self.assertEqual(req2.screen.image_base64, "A" * 32)
        self.assertEqual(req2.ui_nodes[0].id, 7)
        self.assertEqual(req2.ui_nodes[0].y, 750)
        self.assertEqual(req2.installed_apps, ["A|a.exe"])
        self.assertEqual(req2.foreground_app, "Explicit")
        self.assertEqual(len(req2.history), 1)
        self.assertEqual(req2.follow_ups, ["추가"])
        self.assertEqual(req2.previous_reply, "이전")

        missing = self.server.call_tool("pc_agent_plan", {})
        self.assertTrue(missing["isError"])
        self.assertIn("goal", _read_text(missing)["error"])

        # Planner error mapped to tool error
        self.server.planner = RecordingPlanner(error=PlannerError("키 필요", 503))
        failed = self.server.call_tool("pc_agent_plan", {"goal": "x"})
        self.assertTrue(failed["isError"])
        self.assertEqual(_read_text(failed)["status_code"], 503)

    def test_act_tool_with_explicit_and_auto_nodes(self):
        session: FakeSession = self.server.session  # type: ignore[assignment]
        actions = [
            {"type": "click_node", "node_id": 0},
            {"type": "type", "text": "안녕", "clear": True},
            {"type": "wait", "ms": 80},
            {"type": "draw", "points": [[100, 100], [900, 900]], "color": "cyan", "size": 8, "label": "표시"},
            {"type": "clear_ink"},
        ]
        resp = self.server.call_tool("pc_agent_act", {"actions": actions})
        data = _read_text(resp)
        self.assertTrue(data["ok"])
        self.assertEqual(len(data["results"]), 5)
        self.assertEqual(session.input.clicks, [(960, 540)])
        self.assertEqual(session.input.types, [("안녕", True)])
        self.assertEqual(len(session.overlay.draws), 1)
        self.assertGreaterEqual(session.overlay.clears, 1)

        # Explicit ui_nodes with a different id/coordinates
        resp2 = self.server.call_tool(
            "pc_agent_act",
            {
                "actions": [{"type": "click_node", "node_id": 7}],
                "ui_nodes": [{"id": 7, "label": "확인", "clickable": True, "x": 250, "y": 750}],
            },
        )
        self.assertTrue(_read_text(resp2)["ok"])
        self.assertEqual(session.input.clicks[-1], (480, 810))

        bad = self.server.call_tool("pc_agent_act", {"actions": [{"type": "explode"}]})
        self.assertTrue(bad["isError"])
        self.assertIn("invalid", _read_text(bad)["error"].lower())
        empty = self.server.call_tool("pc_agent_act", {"actions": []})
        self.assertTrue(empty["isError"])

    def test_run_goal_and_stop(self):
        planner = RecordingPlanner(
            [
                {
                    "thought": "",
                    "status": "작업",
                    "reply": "",
                    "done": False,
                    "actions": [{"type": "wait", "ms": 80}],
                },
                {"thought": "", "status": "완료", "reply": "끝났어요", "done": True, "actions": []},
            ]
        )
        self.server.planner = planner
        resp = self.server.call_tool("pc_agent_run_goal", {"goal": "테스트 목표", "max_steps": 3, "follow_ups": ["추가 지시"]})
        data = _read_text(resp)
        self.assertTrue(data["ok"])
        self.assertEqual(data["outcome"], "completed")
        self.assertEqual(data["summary"], "끝났어요")
        self.assertEqual([r.goal for r in planner.requests], ["테스트 목표", "테스트 목표"])
        self.assertEqual(planner.requests[0].follow_ups, ["추가 지시"])

        stop = _read_text(self.server.call_tool("pc_agent_stop", {}))
        self.assertTrue(stop["ok"])
        self.assertFalse(stop["cancelled"])

        self.server.planner = RecordingPlanner(error=PlannerError("키 필요", 503))
        failed = self.server.call_tool("pc_agent_run_goal", {"goal": "실패"})
        self.assertTrue(failed["isError"])
        self.assertEqual(_read_text(failed)["outcome"], "failed")


class McpRealWindowsTests(unittest.TestCase):
    def test_real_capture_and_ui_nodes(self):
        settings = Settings(agent_mode="mock", hud=False)
        session = PcAgentSession(
            settings,
            app_index=AppIndex([AppEntry("메모장", "notepad.exe", "exe", "notepad.exe")]),
            show_hud=False,
            show_ink=False,
            show_input=False,
        )
        server = PcAgentMCPServer(settings, planner=MockPlanner(), session=session)
        self.addCleanup(server.close)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "shot.jpg"
            resp = server.call_tool("pc_agent_capture", {"include_image": True, "save_path": str(out), "max_side": 640})
            meta = json.loads(resp["content"][0]["text"])
            self.assertTrue(meta["ok"])
            self.assertEqual(meta["mime_type"], "image/jpeg")
            self.assertLessEqual(max(meta["width"], meta["height"]), 640)
            image = resp["content"][1]
            raw = base64.b64decode(image["data"])
            self.assertTrue(raw.startswith(b"\xff\xd8\xff"))
            self.assertTrue(out.exists())
            self.assertEqual(out.read_bytes(), raw)

        nodes_resp = server.call_tool("pc_agent_ui_nodes", {"max_nodes": 5})
        nodes = _read_text(nodes_resp)
        self.assertTrue(nodes["ok"])
        self.assertIsInstance(nodes["nodes"], list)

        apps = _read_text(server.call_tool("pc_agent_apps", {"limit": 5}))
        self.assertEqual(apps["apps"], ["메모장|notepad.exe"])


class McpStdioSubprocessTests(unittest.TestCase):
    def test_subprocess_roundtrip(self):
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "pc_agent_health", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "pc_agent_run_goal", "arguments": {"goal": "테스트"}}},
        ]
        payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in requests)
        proc = subprocess.run(
            [sys.executable, "-m", "pc_agent", "mcp", "--mock", "--no-hud"],
            input=payload.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(PROJECT_ROOT),
            env=env,
            timeout=45,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        lines = [ln for ln in proc.stdout.decode("utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 4, lines)
        responses = {msg["id"]: msg for msg in (json.loads(ln) for ln in lines)}
        self.assertEqual(responses[1]["result"]["protocolVersion"], "2025-03-26")
        self.assertTrue(any(t["name"] == "pc_agent_act" for t in responses[2]["result"]["tools"]))
        health = json.loads(responses[3]["result"]["content"][0]["text"])
        self.assertTrue(health["ok"])
        self.assertEqual(health["planner"]["provider"], "mock")
        run = json.loads(responses[4]["result"]["content"][0]["text"])
        self.assertTrue(run["ok"])
        self.assertEqual(run["outcome"], "completed")
        self.assertIn("mock", run["summary"])


if __name__ == "__main__":
    unittest.main()
