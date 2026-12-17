# Changelog

## v0.1.0 — 2026-12-17

Initial public release.

- **aical Phone Agent → PC port**: DeepSeek Vision observe → plan → act loop, same JSON schema,
  action normalization, retry/repair policy, Korean system prompt, safety rules, HUD/ink overlay
  palette and follow-up session semantics as the PulseRoute Phone Agent.
- **Windows runtime**: GDI screen capture (JPEG 65 / max side 768), SendInput mouse/keyboard
  (Unicode Korean typing), UI Automation node dump (`click_node`), Start Menu/registry app
  discovery with Korean→English aliases, click-through Tk HUD + ink overlay excluded from capture.
- **MCP stdio server**: 8 tools — health, capture, UI nodes, apps, plan, run_goal, act, stop.
- **Interfaces**: Tkinter control panel (`pc-agent ui`), CLI (`pc-agent run / capture / nodes /
  apps / health / mcp`), offline mock mode.
- **Tests**: 50 unit/protocol tests + 4 live Windows tests (real screen, real click/type, overlay,
  control UI).
