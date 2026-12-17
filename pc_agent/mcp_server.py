"""MCP stdio server for PC Agent (JSON-RPC 2.0 over newline-delimited stdio).

Exposes both high-level (run the aical-style vision loop) and low-level
(capture / UI nodes / plan / act) tools so any MCP-capable AI agent can control
the Windows PC or delegate to the DeepSeek Vision planner.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone
from typing import Any

from . import __version__
from .apps import AppIndex, default_app_index
from .config import Settings
from .planner import PlannerError, build_planner, normalize_action
from .protocol import ScreenInfo, StepRequest, UiNode
from .runner import PcAgentRunner
from .screen import jpeg_to_base64
from .session import PcAgentSession
from .ui_nodes import UiNodeCandidate, dump_ui_nodes, uia_available

LOGGER = logging.getLogger("pc_agent.mcp")

SUPPORTED_PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18"}
LATEST_PROTOCOL_VERSION = "2025-06-18"

INSTRUCTIONS = (
    "PC Agent controls this Windows computer. Use pc_agent_capture / pc_agent_ui_nodes to observe, "
    "pc_agent_act to execute actions (tap, click_node, type, key, swipe, scroll, open_app, draw), "
    "or pc_agent_run_goal / pc_agent_plan to delegate to the DeepSeek Vision planner. "
    "Never automate passwords, OTPs, payments, transfers, account deletion, permission prompts or security setting changes; "
    "ask the user to confirm instead."
)


def _tool(name: str, description: str, properties: dict | None = None, required: list[str] | None = None) -> dict:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties or {},
            "required": required or [],
        },
    }


TOOLS: list[dict] = [
    _tool(
        "pc_agent_health",
        "Check DeepSeek planner configuration, virtual screen rect, foreground app and agent mode. Never returns API keys.",
    ),
    _tool(
        "pc_agent_capture",
        "Capture the current Windows desktop as a JPEG and return it as MCP image content plus display mapping metadata. "
        "Optionally include UIA nodes and installed apps.",
        {
            "include_image": {"type": "boolean", "default": True},
            "include_ui_nodes": {"type": "boolean", "default": False},
            "include_apps": {"type": "boolean", "default": False},
            "max_side": {"type": "integer", "minimum": 320, "maximum": 1600, "default": 768},
            "save_path": {"type": "string", "description": "Optional path to save the JPEG/PNG image"},
        },
    ),
    _tool(
        "pc_agent_ui_nodes",
        "Dump UI Automation nodes of the foreground window as normalized (0..1000) click targets with flags. "
        "Use ids with pc_agent_act click_node.",
        {"max_nodes": {"type": "integer", "minimum": 1, "maximum": 40, "default": 32}},
    ),
    _tool(
        "pc_agent_apps",
        "List installed PC apps (Start Menu shortcuts, registry App Paths, built-in system apps) as label|target strings.",
        {"limit": {"type": "integer", "minimum": 1, "maximum": 280, "default": 120}},
    ),
    _tool(
        "pc_agent_plan",
        "Run one DeepSeek Vision planning step using the aical-compatible request/response schema. "
        "Unless overridden, captures the screen, dumps UIA nodes and includes installed apps automatically. "
        "Returns {ok, provider, model, latency_ms, plan:{thought,status,reply,done,actions}, usage}.",
        {
            "goal": {"type": "string", "description": "User goal"},
            "step": {"type": "integer", "minimum": 1, "maximum": 100, "default": 1},
            "max_steps": {"type": "integer", "minimum": 1, "maximum": 60, "default": 18},
            "effort": {"type": "string", "enum": ["none", "xlow", "low", "medium", "high"], "default": "low"},
            "screen": {"type": "object", "description": "Optional explicit ScreenInfo {width,height,screen_width,screen_height,image_base64,mime_type}"},
            "history": {"type": "array", "items": {"type": "object"}},
            "follow_ups": {"type": "array", "items": {"type": "string"}},
            "previous_reply": {"type": "string"},
            "ui_nodes": {"type": "array", "items": {"type": "object"}},
            "installed_apps": {"type": "array", "items": {"type": "string"}},
            "foreground_app": {"type": "string"},
            "include_screen": {"type": "boolean", "default": True},
            "include_ui_nodes": {"type": "boolean", "default": True},
            "include_apps": {"type": "boolean", "default": True},
            "max_side": {"type": "integer", "minimum": 320, "maximum": 1600, "default": 768},
        },
        ["goal"],
    ),
    _tool(
        "pc_agent_run_goal",
        "Run the full observe→DeepSeek plan→execute loop until the goal is done, failed, or max steps. "
        "Returns outcome, summary, effects, steps and latest_reply. Blocks until finished.",
        {
            "goal": {"type": "string", "description": "User goal"},
            "effort": {"type": "string", "enum": ["none", "xlow", "low", "medium", "high"], "default": "low"},
            "max_steps": {"type": "integer", "minimum": 1, "maximum": 60},
            "follow_ups": {"type": "array", "items": {"type": "string"}},
        },
        ["goal"],
    ),
    _tool(
        "pc_agent_act",
        "Execute actions on this PC using the aical action schema: "
        "{type:'tap'|'long_press',x,y}, {type:'swipe',x1,y1,x2,y2,duration_ms}, "
        "{type:'scroll',x,y,direction:'down'|'up',amount}, {type:'type',text,clear}, "
        "{type:'key',key:'enter'|'back'|'home'|'delete'|'tab'}, {type:'open_app',app}, "
        "{type:'click_node',node_id}, {type:'wait',ms}, {type:'draw',points,label,color,size}, {type:'clear_ink'}. "
        "Coordinates are normalized 0..1000 on the virtual desktop.",
        {
            "actions": {
                "type": "array",
                "items": {"type": "object"},
                "description": "Ordered list of actions (max 10 per call)",
            },
            "ui_nodes": {
                "type": "array",
                "items": {"type": "object"},
                "description": "Optional UI node list (id,label,x,y,...) for click_node; when omitted the current UIA tree is used",
            },
        },
        ["actions"],
    ),
    _tool(
        "pc_agent_stop",
        "Cancel the currently running goal (if any) and optionally clear ink annotations.",
        {"clear_ink": {"type": "boolean", "default": True}},
    ),
]


class PcAgentMCPServer:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        planner=None,
        session: PcAgentSession | None = None,
        app_index: AppIndex | None = None,
        transport=None,
    ):
        self.settings = settings or Settings.from_env()
        self.planner = planner if planner is not None else build_planner(self.settings, transport=transport)
        self._external_session = session is not None
        self._session = session
        self._app_index = app_index
        self._runner: PcAgentRunner | None = None

    @property
    def session(self) -> PcAgentSession:
        if self._session is None:
            if self._app_index is None:
                self._app_index = default_app_index()
            self._session = PcAgentSession(
                self.settings,
                app_index=self._app_index,
                show_hud=self.settings.hud,
                show_ink=True,
                show_input=True,
            )
        return self._session

    def close(self) -> None:
        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                pass
            self._session = None
        close = getattr(self.planner, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    # -- MCP JSON-RPC ----------------------------------------------------
    def handle_message(self, msg: Any) -> dict | None:
        if not isinstance(msg, dict):
            return _error(None, -32600, "Invalid Request")
        msg_id = msg.get("id")
        method = msg.get("method")
        if not isinstance(method, str):
            if msg_id is None:
                return None
            return _error(msg_id, -32600, "Invalid Request")
        if msg_id is None and method.startswith("notifications/"):
            return None
        try:
            if method == "initialize":
                requested = ""
                params = msg.get("params") or {}
                if isinstance(params, dict):
                    requested = str(params.get("protocolVersion") or "")
                version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "protocolVersion": version,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": "pc-agent", "version": __version__},
                        "instructions": INSTRUCTIONS,
                    },
                }
            if method == "ping":
                return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
            if method == "tools/call":
                params = msg.get("params") or {}
                if not isinstance(params, dict):
                    return _error(msg_id, -32602, "Invalid params")
                name = params.get("name")
                arguments = params.get("arguments") or {}
                if not isinstance(name, str) or not isinstance(arguments, dict):
                    return _error(msg_id, -32602, "Invalid params: name and arguments required")
                result = self.call_tool(name, arguments)
                return {"jsonrpc": "2.0", "id": msg_id, "result": result}
            if msg_id is None:
                return None
            return _error(msg_id, -32601, f"Method not found: {method}")
        except Exception as exc:  # pragma: no cover - defensive
            LOGGER.exception("MCP handler failed")
            if msg_id is None:
                return None
            return _error(msg_id, -32603, f"Internal error: {exc}")

    # -- tools -----------------------------------------------------------
    def call_tool(self, name: str, args: dict[str, Any]) -> dict:
        try:
            if name == "pc_agent_health":
                return self._tool_health()
            if name == "pc_agent_capture":
                return self._tool_capture(args)
            if name == "pc_agent_ui_nodes":
                return self._tool_ui_nodes(args)
            if name == "pc_agent_apps":
                return self._tool_apps(args)
            if name == "pc_agent_plan":
                return self._tool_plan(args)
            if name == "pc_agent_run_goal":
                return self._tool_run_goal(args)
            if name == "pc_agent_act":
                return self._tool_act(args)
            if name == "pc_agent_stop":
                return self._tool_stop(args)
            return _tool_error(f"Unknown tool: {name}")
        except PlannerError as exc:
            return _tool_error(exc.message, status_code=exc.status_code)
        except ValueError as exc:
            return _tool_error(str(exc), status_code=400)
        except Exception as exc:
            LOGGER.exception("tool %s failed", name)
            return _tool_error(f"{type(exc).__name__}: {exc}", status_code=500)

    def _tool_health(self) -> dict:
        health = self.planner.health()
        try:
            from . import win32

            vx, vy, vw, vh = win32.virtual_screen_rect()
            display = {"origin_x": vx, "origin_y": vy, "screen_width": vw, "screen_height": vh}
        except Exception:
            display = {}
        payload = {
            "ok": True,
            "version": __version__,
            "planner": health,
            "agent_mode": self.settings.agent_mode,
            "effort": self.settings.effort,
            "hud": self.settings.hud,
            "display": display,
            "foreground_app": self._safe_foreground(),
            "uia_available": uia_available(),
            "busy": self._runner is not None,
        }
        return _text_result(payload)

    def _safe_foreground(self) -> str:
        try:
            if self._session is None:
                from . import win32

                info = win32.foreground_window_info()
                title = str(info.get("title") or "")
                proc = str(info.get("process") or "")
                return f"{title} ({proc})" if title and proc else (title or proc)
            return self.session.foreground_app()
        except Exception:
            return ""

    def _tool_capture(self, args: dict[str, Any]) -> dict:
        include_image = bool(args.get("include_image", True))
        include_ui_nodes = bool(args.get("include_ui_nodes", False))
        include_apps = bool(args.get("include_apps", False))
        max_side = int(args.get("max_side", self.settings.max_side) or self.settings.max_side)
        max_side = max(320, min(1600, max_side))

        s = self.session
        captured = s.screen_backend.capture_jpeg(max_side=max_side)
        s._display = captured.display
        display = captured.display
        payload: dict[str, Any] = {
            "ok": True,
            "mime_type": "image/jpeg",
            "width": display.width,
            "height": display.height,
            "screen_width": display.screen_width,
            "screen_height": display.screen_height,
            "origin_x": display.origin_x,
            "origin_y": display.origin_y,
            "foreground_app": s.foreground_app(),
            "bytes": len(captured.jpeg),
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        save_path = args.get("save_path")
        if save_path:
            from pathlib import Path

            path = Path(str(save_path))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(captured.jpeg)
            payload["saved_path"] = str(path)
        if include_ui_nodes:
            payload["ui_nodes"] = [_node_dict(n) for n in s.dump_ui_nodes()]
        if include_apps:
            payload["apps"] = s.installed_apps()[:120]
        content: list[dict] = [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]
        if include_image:
            content.append(
                {
                    "type": "image",
                    "data": jpeg_to_base64(captured.jpeg),
                    "mimeType": "image/jpeg",
                }
            )
        return {"content": content}

    def _tool_ui_nodes(self, args: dict[str, Any]) -> dict:
        max_nodes = int(args.get("max_nodes", 32) or 32)
        max_nodes = max(1, min(40, max_nodes))
        s = self.session
        hwnd = s.foreground_hwnd()
        nodes = dump_ui_nodes(hwnd, max_nodes=max_nodes) if uia_available() else []
        payload = {
            "ok": True,
            "foreground_app": s.foreground_app(),
            "hwnd": hwnd,
            "uia_available": uia_available(),
            "nodes": [_node_dict(n) for n in nodes],
        }
        return _text_result(payload)

    def _tool_apps(self, args: dict[str, Any]) -> dict:
        limit = int(args.get("limit", 120) or 120)
        limit = max(1, min(280, limit))
        s = self.session
        apps_list = s.apps.strings(limit)
        return _text_result({"ok": True, "count": len(apps_list), "apps": apps_list})

    def _tool_plan(self, args: dict[str, Any]) -> dict:
        goal = str(args.get("goal") or "").strip()
        if not goal:
            raise ValueError("goal is required")
        s = self.session
        step = int(args.get("step", 1) or 1)
        max_steps = int(args.get("max_steps", 18) or 18)
        effort = str(args.get("effort", self.settings.effort) or self.settings.effort)
        include_screen = bool(args.get("include_screen", True))
        include_ui_nodes = bool(args.get("include_ui_nodes", True))
        include_apps = bool(args.get("include_apps", True))
        max_side = int(args.get("max_side", self.settings.max_side) or self.settings.max_side)
        max_side = max(320, min(1600, max_side))

        if isinstance(args.get("screen"), dict):
            screen_info = ScreenInfo.from_dict(args["screen"])
        elif include_screen:
            captured = s.screen_backend.capture_jpeg(max_side=max_side)
            s._display = captured.display
            screen_info = captured.display.to_info(image_base64=jpeg_to_base64(captured.jpeg), mime_type="image/jpeg")
        else:
            display = s.current_display_fallback()
            screen_info = display.to_info(image_base64="", mime_type="image/jpeg")

        if isinstance(args.get("ui_nodes"), list):
            ui_nodes = [UiNode.from_dict(n, i) for i, n in enumerate(args["ui_nodes"])]
        elif include_ui_nodes:
            ui_nodes = [c.to_protocol() for c in s.dump_ui_nodes()]
        else:
            ui_nodes = []

        if isinstance(args.get("installed_apps"), list):
            installed_apps = [str(x)[:160] for x in args["installed_apps"][:350]]
        elif include_apps:
            installed_apps = s.installed_apps()
        else:
            installed_apps = []

        foreground = str(args.get("foreground_app") or "") or s.foreground_app()
        req = StepRequest.from_dict(
            {
                "goal": goal,
                "step": step,
                "max_steps": max_steps,
                "screen": screen_info.to_dict(),
                "history": args.get("history") or [],
                "follow_ups": args.get("follow_ups") or [],
                "previous_reply": args.get("previous_reply"),
                "effort": effort,
                "installed_apps": installed_apps,
                "ui_nodes": [n.to_dict() for n in ui_nodes],
                "foreground_app": foreground,
            }
        )
        response = self.planner.plan_step(req)
        return _text_result(response)

    def _tool_run_goal(self, args: dict[str, Any]) -> dict:
        goal = str(args.get("goal") or "").strip()
        if not goal:
            raise ValueError("goal is required")
        effort = str(args.get("effort", self.settings.effort) or self.settings.effort)
        max_steps = args.get("max_steps")
        follow_ups = args.get("follow_ups")
        initial = [str(x) for x in follow_ups] if isinstance(follow_ups, list) else []
        runner = PcAgentRunner(
            self.session,
            self.planner,
            effort=effort,
            max_steps=int(max_steps) if max_steps else None,
            initial_follow_ups=initial,
        )
        self._runner = runner
        try:
            result = runner.run(goal, wait_for_follow_ups=False)
        finally:
            self._runner = None
        payload = result.to_dict()
        payload["ok"] = result.outcome == "completed"
        return _text_result(payload, is_error=result.outcome == "failed")

    def _tool_act(self, args: dict[str, Any]) -> dict:
        raw_actions = args.get("actions")
        if not isinstance(raw_actions, list) or not raw_actions:
            raise ValueError("actions must be a non-empty array")
        if len(raw_actions) > 10:
            raise ValueError("at most 10 actions per call")
        actions: list[dict[str, Any]] = []
        for i, raw in enumerate(raw_actions):
            try:
                normalized = normalize_action(raw)
            except ValueError as exc:
                raise ValueError(f"actions[{i}] invalid: {exc}") from exc
            if normalized is not None:
                actions.append(normalized)
        s = self.session
        ui_nodes: list[UiNodeCandidate] | None = None
        if isinstance(args.get("ui_nodes"), list):
            display = s.current_display_fallback()
            ui_nodes = []
            for i, raw in enumerate(args["ui_nodes"]):
                node = UiNode.from_dict(raw, i)
                px, py = display.screen_point(node.x, node.y)
                ui_nodes.append(
                    UiNodeCandidate(
                        id=node.id,
                        label=node.label,
                        view_id=node.view_id,
                        clickable=node.clickable,
                        editable=node.editable,
                        scrollable=node.scrollable,
                        nx=node.x,
                        ny=node.y,
                        px=px,
                        py=py,
                    )
                )
        elif any(a.get("type") == "click_node" for a in actions):
            ui_nodes = s.dump_ui_nodes()
        before_effects = int(getattr(s, "effects", 0))
        results = []
        all_ok = True
        for action in actions:
            result = s.perform(action, ui_nodes or [])
            if not result.ok:
                all_ok = False
            results.append({"type": action.get("type"), "kind": result.kind, "detail": result.detail, "ok": result.ok})
        payload = {
            "ok": all_ok,
            "results": results,
            "effects": int(getattr(s, "effects", 0)) - before_effects,
            "foreground_app": s.foreground_app(),
        }
        return _text_result(payload, is_error=not all_ok)

    def _tool_stop(self, args: dict[str, Any]) -> dict:
        was_running = self._runner is not None
        if self._runner is not None:
            self._runner.stop()
        if bool(args.get("clear_ink", True)) and self._session is not None:
            self._session.clear_ink()
        return _text_result({"ok": True, "cancelled": was_running, "foreground_app": self._safe_foreground()})


def _node_dict(node: UiNodeCandidate) -> dict:
    return {
        "id": node.id,
        "label": node.label,
        "view_id": node.view_id,
        "clickable": node.clickable,
        "editable": node.editable,
        "scrollable": node.scrollable,
        "x": node.nx,
        "y": node.ny,
        "px": node.px,
        "py": node.py,
    }


def _text_result(payload: Any, *, is_error: bool = False) -> dict:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "isError": bool(is_error),
    }


def _tool_error(message: str, *, status_code: int = 500) -> dict:
    return _text_result({"ok": False, "error": message, "status_code": status_code}, is_error=True)


def _error(msg_id: Any, code: int, message: str, data: Any = None) -> dict:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": err}


def _iter_messages(stream):
    """Yield JSON-RPC messages from stdio (newline-delimited; tolerates Content-Length framing)."""
    while True:
        line = stream.readline()
        if not line:
            return
        if not line.strip():
            continue
        if line.lower().startswith(b"content-length:"):
            try:
                length = int(line.split(b":", 1)[1].strip())
            except ValueError:
                continue
            while True:
                header = stream.readline()
                if not header or header in (b"\r\n", b"\n"):
                    break
            body = stream.read(length)
            if not body:
                return
            try:
                yield json.loads(body.decode("utf-8"))
            except Exception as exc:
                LOGGER.warning("invalid framed message: %s", exc)
            continue
        try:
            yield json.loads(line.decode("utf-8"))
        except Exception as exc:
            LOGGER.warning("invalid JSON line: %s", exc)
            yield {"_parse_error": str(exc)}


def _write_message(stream, obj: dict) -> None:
    data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
    stream.write(data)
    stream.flush()


def serve_stdio(server: PcAgentMCPServer, *, stdin=None, stdout=None) -> int:
    in_stream = stdin or getattr(sys.stdin, "buffer", sys.stdin)
    out_stream = stdout or getattr(sys.stdout, "buffer", sys.stdout)
    try:
        for msg in _iter_messages(in_stream):
            if isinstance(msg, dict) and msg.get("_parse_error"):
                _write_message(out_stream, _error(None, -32700, f"Parse error: {msg['_parse_error']}"))
                continue
            response = server.handle_message(msg)
            if response is not None:
                _write_message(out_stream, response)
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="[pc-agent] %(levelname)s %(name)s: %(message)s",
    )
    settings = Settings.from_env()
    server = PcAgentMCPServer(settings)
    LOGGER.info("PC Agent MCP server starting (mode=%s, model=%s)", settings.agent_mode, settings.deepseek_model)
    return serve_stdio(server)


if __name__ == "__main__":
    raise SystemExit(main())
