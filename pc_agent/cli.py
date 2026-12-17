"""Command line interface for PC Agent."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import threading
from pathlib import Path

from . import __version__
from .config import EFFORTS, Settings
from .planner import build_planner
from .runner import PHASE_ACTING, PHASE_THINKING, PcAgentRunner, SessionProgress
from .screen import ScreenBackend
from .session import PcAgentSession
from .ui_nodes import dump_ui_nodes, uia_available


def _print_json(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _settings_from_args(args) -> Settings:
    settings = Settings.from_env()
    if getattr(args, "mock", False):
        settings.agent_mode = "mock"
    if getattr(args, "effort", None):
        settings.effort = args.effort
    if getattr(args, "no_hud", False):
        settings.hud = False
    if getattr(args, "max_side", None):
        settings.max_side = max(320, min(1600, int(args.max_side)))
    return settings


def cmd_health(args) -> int:
    settings = _settings_from_args(args)
    planner = build_planner(settings)
    planner_health = planner.health()
    payload = {
        "version": __version__,
        "planner": planner_health,
        "settings": settings.as_public_dict(),
        "uia_available": uia_available(),
    }
    try:
        from . import win32

        vx, vy, vw, vh = win32.virtual_screen_rect()
        payload["display"] = {"origin_x": vx, "origin_y": vy, "screen_width": vw, "screen_height": vh}
        info = win32.foreground_window_info()
        payload["foreground"] = {
            "title": info.get("title", ""),
            "process": info.get("process", ""),
            "hwnd": info.get("hwnd", 0),
            "rect": info.get("rect", []),
        }
    except Exception as exc:
        payload["display_error"] = str(exc)
    _print_json(payload)
    return 0 if planner_health.get("ok") else 1


def cmd_capture(args) -> int:
    settings = _settings_from_args(args)
    out = Path(args.out)
    max_side = int(args.max_side or settings.max_side)
    if args.full:
        max_side = None
    backend = ScreenBackend()
    if out.suffix.lower() in {".jpg", ".jpeg"}:
        captured = backend.capture_jpeg(max_side=max_side or 1600, quality=85)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(captured.jpeg)
        display = captured.display
        size = len(captured.jpeg)
        mime = "image/jpeg"
    else:
        display = backend.capture_full_png(out, max_side=max_side)
        size = out.stat().st_size if out.exists() else 0
        mime = "image/png"
    from . import win32

    info = win32.foreground_window_info()
    meta = {
        "ok": True,
        "file": str(out),
        "mime_type": mime,
        "bytes": size,
        "width": display.width,
        "height": display.height,
        "screen_width": display.screen_width,
        "screen_height": display.screen_height,
        "origin_x": display.origin_x,
        "origin_y": display.origin_y,
        "foreground_app": f"{info.get('title', '')} ({info.get('process', '')})".strip(),
    }
    if args.ui_nodes:
        nodes = dump_ui_nodes(info.get("hwnd", 0))
        meta["ui_nodes"] = [
            {
                "id": n.id,
                "label": n.label,
                "view_id": n.view_id,
                "clickable": n.clickable,
                "editable": n.editable,
                "scrollable": n.scrollable,
                "x": n.nx,
                "y": n.ny,
                "px": n.px,
                "py": n.py,
            }
            for n in nodes
        ]
    _print_json(meta)
    return 0


def cmd_nodes(args) -> int:
    from . import win32

    info = win32.foreground_window_info()
    nodes = dump_ui_nodes(info.get("hwnd", 0), max_nodes=args.max)
    payload = {
        "ok": True,
        "uia_available": uia_available(),
        "foreground": f"{info.get('title', '')} ({info.get('process', '')})".strip(),
        "hwnd": info.get("hwnd", 0),
        "nodes": [
            {
                "id": n.id,
                "label": n.label,
                "view_id": n.view_id,
                "clickable": n.clickable,
                "editable": n.editable,
                "scrollable": n.scrollable,
                "x": n.nx,
                "y": n.ny,
                "px": n.px,
                "py": n.py,
            }
            for n in nodes
        ],
    }
    _print_json(payload)
    return 0


def cmd_apps(args) -> int:
    from .apps import default_app_index

    index = default_app_index()
    apps_list = index.strings(args.limit)
    if args.lines:
        for item in apps_list:
            print(item)
    else:
        _print_json({"ok": True, "count": len(apps_list), "apps": apps_list})
    return 0


def _progress_printer(verbose: bool = True):
    last = {"phase": None, "line": None, "steps": 0}

    def on_progress(progress: SessionProgress) -> None:
        if not verbose:
            return
        if progress.steps and len(progress.steps) > last["steps"]:
            for step in progress.steps[last["steps"] :]:
                mark = "OK" if step.status == "ok" else "FAIL"
                print(f"  [{mark}] {step.kind}: {step.detail}", file=sys.stderr)
            last["steps"] = len(progress.steps)
        if progress.phase != last["phase"] or progress.status_line != last["line"]:
            if progress.phase in {PHASE_THINKING, PHASE_ACTING} or progress.status_line != last["line"]:
                print(f"[{progress.phase}] {progress.status_line}", file=sys.stderr)
            last["phase"] = progress.phase
            last["line"] = progress.status_line

    return on_progress


def cmd_run(args) -> int:
    settings = _settings_from_args(args)
    if not settings.hud or args.no_hud:
        settings.hud = False
    planner = build_planner(settings)
    session = PcAgentSession(
        settings,
        show_hud=settings.hud,
        show_ink=settings.hud,
        show_input=settings.hud,
    )
    initial_follow_ups = list(args.follow_up or [])
    runner = PcAgentRunner(
        session,
        planner,
        effort=args.effort or settings.effort,
        max_steps=args.max_steps,
        initial_follow_ups=initial_follow_ups,
    )

    stdin_thread = None
    if args.interactive:
        def reader() -> None:
            try:
                for line in sys.stdin:
                    clean = line.strip()
                    if not clean or clean in {"/stop", "/exit", "/quit"}:
                        runner.stop()
                        return
                    runner.send_follow_up(clean)
            except Exception:
                runner.stop()
            finally:
                runner.stop()

        stdin_thread = threading.Thread(target=reader, name="pc-agent-stdin", daemon=True)
        stdin_thread.start()

    try:
        result = runner.run(
            args.goal,
            on_progress=_progress_printer(not args.quiet),
            wait_for_follow_ups=bool(args.interactive),
        )
    finally:
        if stdin_thread is not None:
            runner.stop()
        session.close()
        close = getattr(planner, "close", None)
        if callable(close):
            close()
    _print_json(result.to_dict())
    return 0 if result.outcome == "completed" else 1


def cmd_ui(args) -> int:
    settings = _settings_from_args(args)
    from .control_ui import run_control_ui

    return run_control_ui(settings, initial_goal=args.goal or "", effort=args.effort or settings.effort)


def cmd_mcp(args) -> int:
    from .mcp_server import PcAgentMCPServer, serve_stdio

    settings = _settings_from_args(args)
    settings.hud = False if getattr(args, "no_hud", False) else settings.hud
    server = PcAgentMCPServer(settings)
    return serve_stdio(server)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pc-agent",
        description="PC Agent — Windows PC port of PulseRoute Phone Agent (DeepSeek Vision + UI Automation + MCP)",
    )
    parser.add_argument("--version", action="version", version=f"pc-agent {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(sp, *, with_effort: bool = True, with_hud: bool = True):
        sp.add_argument("--mock", action="store_true", help="AGENT_MODE=mock (deterministic offline planner)")
        if with_effort:
            sp.add_argument("--effort", choices=list(EFFORTS), default=None, help="none|xlow|low|medium|high")
        if with_hud:
            sp.add_argument("--no-hud", action="store_true", help="disable HUD/ink/input overlays")
        sp.add_argument("--max-side", type=int, default=None, help="screenshot max dimension sent to the model")

    sp_health = sub.add_parser("health", help="show planner/env/screen health")
    add_common(sp_health, with_effort=False, with_hud=False)

    sp_capture = sub.add_parser("capture", help="capture the virtual desktop to PNG/JPEG")
    sp_capture.add_argument("--out", required=True)
    sp_capture.add_argument("--max-side", type=int, default=None)
    sp_capture.add_argument("--full", action="store_true", help="native resolution (PNG)")
    sp_capture.add_argument("--ui-nodes", action="store_true", help="include foreground UIA nodes")
    sp_capture.add_argument("--mock", action="store_true")

    sp_nodes = sub.add_parser("nodes", help="dump UI Automation nodes of the foreground window")
    sp_nodes.add_argument("--max", type=int, default=32)

    sp_apps = sub.add_parser("apps", help="list installed apps")
    sp_apps.add_argument("--limit", type=int, default=120)
    sp_apps.add_argument("--lines", action="store_true")
    sp_apps.add_argument("--mock", action="store_true")

    sp_run = sub.add_parser("run", help="run one goal through the observe→plan→act loop")
    sp_run.add_argument("goal")
    add_common(sp_run)
    sp_run.add_argument("--max-steps", type=int, default=None)
    sp_run.add_argument("--follow-up", action="append", default=None, help="additional instruction (repeatable)")
    sp_run.add_argument("--interactive", action="store_true", help="wait for follow-up lines on stdin")
    sp_run.add_argument("--quiet", action="store_true", help="suppress stderr progress")

    sp_ui = sub.add_parser("ui", help="launch the Tkinter control panel + HUD/ink overlay")
    sp_ui.add_argument("goal", nargs="?", default="")
    add_common(sp_ui)
    sp_ui.add_argument("--max-steps", type=int, default=None, help="(reserved; not used by the interactive session)")

    sp_mcp = sub.add_parser("mcp", help="run the MCP stdio server (newline-delimited JSON-RPC 2.0)")
    sp_mcp.add_argument("--mock", action="store_true", help="use the mock planner for offline tool testing")
    sp_mcp.add_argument("--no-hud", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="[pc-agent] %(levelname)s %(name)s: %(message)s",
    )
    args = build_parser().parse_args(argv)
    handlers = {
        "health": cmd_health,
        "capture": cmd_capture,
        "nodes": cmd_nodes,
        "apps": cmd_apps,
        "run": cmd_run,
        "ui": cmd_ui,
        "mcp": cmd_mcp,
    }
    try:
        return handlers[args.command](args)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"[pc-agent] error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
