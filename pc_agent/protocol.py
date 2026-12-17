"""Wire protocol shared with the aical PulseRoute Phone Agent backend.

Field names and limits intentionally mirror `backend/schemas.py` in aical:
`PhoneAgentScreen`, `PhoneAgentUiNode`, `PhoneAgentHistoryEntry`,
`PhoneAgentStepRequest` and the `plan` response shape.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


def _int(value: Any, name: str, *, low: int | None = None, high: int | None = None, default: int | None = None) -> int:
    if value is None:
        if default is None:
            raise ValueError(f"{name} is required")
        value = default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        try:
            value = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} must be an integer") from exc
    out = int(value)
    if low is not None and out < low:
        raise ValueError(f"{name} must be >= {low}")
    if high is not None and out > high:
        raise ValueError(f"{name} must be <= {high}")
    return out


def _str(value: Any, name: str, *, max_len: int, default: str = "", min_len: int = 0) -> str:
    if value is None:
        text = default
    elif isinstance(value, str):
        text = value
    else:
        text = str(value)
    if len(text) < min_len:
        raise ValueError(f"{name} must be at least {min_len} characters")
    if len(text) > max_len:
        text = text[:max_len]
    return text


def _bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


@dataclass
class ScreenInfo:
    width: int
    height: int
    screen_width: int
    screen_height: int
    image_base64: str = ""
    mime_type: str = "image/jpeg"

    @classmethod
    def from_dict(cls, raw: Any) -> "ScreenInfo":
        if isinstance(raw, ScreenInfo):
            return raw
        if not isinstance(raw, dict):
            raise ValueError("screen must be an object")
        width = _int(raw.get("width"), "screen.width", low=1, high=16384)
        height = _int(raw.get("height"), "screen.height", low=1, high=16384)
        screen_width = _int(raw.get("screen_width", width), "screen.screen_width", low=1, high=16384)
        screen_height = _int(raw.get("screen_height", height), "screen.screen_height", low=1, high=16384)
        mime = str(raw.get("mime_type") or "image/jpeg").strip().lower()
        if not mime.startswith("image/"):
            mime = "image/jpeg"
        image = raw.get("image_base64") or ""
        if not isinstance(image, str):
            raise ValueError("screen.image_base64 must be a string")
        return cls(width, height, screen_width, screen_height, image, mime)

    def to_dict(self) -> dict:
        return {
            "width": self.width,
            "height": self.height,
            "screen_width": self.screen_width,
            "screen_height": self.screen_height,
            "image_base64": self.image_base64,
            "mime_type": self.mime_type,
        }


@dataclass
class UiNode:
    id: int
    label: str = ""
    view_id: str = ""
    clickable: bool = False
    editable: bool = False
    scrollable: bool = False
    x: int = 500
    y: int = 500

    @classmethod
    def from_dict(cls, raw: Any, index: int = 0) -> "UiNode":
        if isinstance(raw, UiNode):
            return raw
        if not isinstance(raw, dict):
            raise ValueError("ui_nodes entries must be objects")
        node_id = _int(raw.get("id", index), "ui_nodes.id", low=0, high=10_000, default=index)
        return cls(
            id=node_id,
            label=_str(raw.get("label"), "ui_nodes.label", max_len=120),
            view_id=_str(raw.get("view_id"), "ui_nodes.view_id", max_len=60),
            clickable=_bool(raw.get("clickable")),
            editable=_bool(raw.get("editable")),
            scrollable=_bool(raw.get("scrollable")),
            x=_int(raw.get("x", 500), "ui_nodes.x", low=0, high=1000, default=500),
            y=_int(raw.get("y", 500), "ui_nodes.y", low=0, high=1000, default=500),
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "label": self.label,
            "view_id": self.view_id,
            "clickable": self.clickable,
            "editable": self.editable,
            "scrollable": self.scrollable,
            "x": self.x,
            "y": self.y,
        }


@dataclass
class HistoryEntry:
    step: int
    action: str = ""
    result: str = ""
    status: str = ""

    @classmethod
    def from_dict(cls, raw: Any) -> "HistoryEntry":
        if isinstance(raw, HistoryEntry):
            return raw
        if not isinstance(raw, dict):
            raise ValueError("history entries must be objects")
        return cls(
            step=_int(raw.get("step", 1), "history.step", low=1, default=1),
            action=_str(raw.get("action"), "history.action", max_len=600),
            result=_str(raw.get("result"), "history.result", max_len=600),
            status=_str(raw.get("status"), "history.status", max_len=120),
        )

    def to_dict(self) -> dict:
        return {"step": self.step, "action": self.action, "result": self.result, "status": self.status}


@dataclass
class StepRequest:
    goal: str
    screen: ScreenInfo
    step: int = 1
    max_steps: int = 18
    history: list[HistoryEntry] = field(default_factory=list)
    follow_ups: list[str] = field(default_factory=list)
    previous_reply: str | None = None
    effort: str = "low"
    installed_apps: list[str] = field(default_factory=list)
    ui_nodes: list[UiNode] = field(default_factory=list)
    foreground_app: str = ""

    @classmethod
    def from_dict(cls, raw: Any) -> "StepRequest":
        if isinstance(raw, StepRequest):
            return raw
        if not isinstance(raw, dict):
            raise ValueError("request must be an object")
        goal = _str(raw.get("goal"), "goal", max_len=4000, min_len=1).strip()
        if not goal:
            raise ValueError("goal must not be empty")
        screen = ScreenInfo.from_dict(raw.get("screen"))
        history_raw = raw.get("history") or []
        if not isinstance(history_raw, list):
            raise ValueError("history must be an array")
        history = [HistoryEntry.from_dict(x) for x in history_raw[:40]]
        follow_raw = raw.get("follow_ups") or []
        if not isinstance(follow_raw, list):
            raise ValueError("follow_ups must be an array")
        follow_ups = [_str(x, "follow_ups[]", max_len=400) for x in follow_raw[:8]]
        apps_raw = raw.get("installed_apps") or []
        if not isinstance(apps_raw, list):
            raise ValueError("installed_apps must be an array")
        installed_apps = [_str(x, "installed_apps[]", max_len=160) for x in apps_raw[:350]]
        nodes_raw = raw.get("ui_nodes") or []
        if not isinstance(nodes_raw, list):
            raise ValueError("ui_nodes must be an array")
        ui_nodes = [UiNode.from_dict(x, i) for i, x in enumerate(nodes_raw[:40])]
        previous_reply = raw.get("previous_reply")
        if previous_reply is not None:
            previous_reply = _str(previous_reply, "previous_reply", max_len=1200)
        return cls(
            goal=goal,
            step=_int(raw.get("step", 1), "step", low=1, high=100, default=1),
            max_steps=_int(raw.get("max_steps", 18), "max_steps", low=1, high=60, default=18),
            screen=screen,
            history=history,
            follow_ups=[x for x in follow_ups if x.strip()],
            previous_reply=previous_reply,
            effort=_str(raw.get("effort", "low"), "effort", max_len=16, default="low").strip().lower() or "low",
            installed_apps=installed_apps,
            ui_nodes=ui_nodes,
            foreground_app=_str(raw.get("foreground_app"), "foreground_app", max_len=160),
        )

    def to_dict(self) -> dict:
        return {
            "goal": self.goal,
            "step": self.step,
            "max_steps": self.max_steps,
            "screen": self.screen.to_dict(),
            "history": [h.to_dict() for h in self.history],
            "follow_ups": list(self.follow_ups),
            "previous_reply": self.previous_reply,
            "effort": self.effort,
            "installed_apps": list(self.installed_apps),
            "ui_nodes": [n.to_dict() for n in self.ui_nodes],
            "foreground_app": self.foreground_app,
        }
