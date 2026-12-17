"""UI Automation node extraction (PC equivalent of aical `dumpUiNodes`).

Walks the foreground window's UIA tree and emits up to 32 candidate nodes with
normalized 0..1000 coordinates, interactive flags and physical pixel centers so
the planner can use `click_node` instead of guessing coordinates.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass

from . import win32
from .protocol import UiNode

LOGGER = logging.getLogger("pc_agent.ui_nodes")

try:  # uiautomation is Windows-only
    import uiautomation as auto  # type: ignore
except Exception:  # pragma: no cover
    auto = None  # type: ignore

_CLICKABLE_TYPES = {
    "ButtonControl",
    "HyperlinkControl",
    "MenuItemControl",
    "TabItemControl",
    "CheckBoxControl",
    "RadioButtonControl",
    "ListItemControl",
    "TreeItemControl",
    "SplitButtonControl",
    "ComboBoxControl",
    "DataItemControl",
    "HeaderItemControl",
    "ThumbControl",
}
_EDITABLE_TYPES = {"EditControl"}
_SCROLLABLE_TYPES = {
    "ListControl",
    "DocumentControl",
    "TreeControl",
    "TableControl",
    "DataGridControl",
    "ScrollBarControl",
}


@dataclass
class UiNodeCandidate:
    id: int
    label: str
    view_id: str
    clickable: bool
    editable: bool
    scrollable: bool
    nx: int
    ny: int
    px: int
    py: int

    def to_protocol(self) -> UiNode:
        return UiNode(
            id=self.id,
            label=self.label,
            view_id=self.view_id,
            clickable=self.clickable,
            editable=self.editable,
            scrollable=self.scrollable,
            x=self.nx,
            y=self.ny,
        )


def uia_available() -> bool:
    return auto is not None


def _safe_name(control) -> str:
    try:
        name = control.Name
        return str(name).strip() if name else ""
    except Exception:
        return ""


def _shallow_child_labels(control, max_labels: int = 3) -> list[str]:
    labels: list[str] = []
    try:
        children = control.GetChildren()
    except Exception:
        return labels
    for child in children[:8]:
        try:
            if child.IsOffscreen:
                continue
        except Exception:
            continue
        name = _safe_name(child)
        if name:
            labels.append(name[:40])
            if len(labels) >= max_labels:
                break
    return labels


def _rect_tuple(control) -> tuple[int, int, int, int] | None:
    try:
        rect = control.BoundingRectangle
        left, top, right, bottom = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
    except Exception:
        return None
    if right - left <= 8 or bottom - top <= 8:
        return None
    return left, top, right, bottom


def dump_ui_nodes(
    hwnd: int | None = None,
    *,
    max_nodes: int = 32,
    time_budget_s: float = 1.4,
) -> list[UiNodeCandidate]:
    """Dump interactive/context UIA nodes for the given (or foreground) window."""
    if auto is None:
        return []
    vx, vy, vw, vh = win32.virtual_screen_rect()
    if hwnd is None:
        hwnd = win32.foreground_hwnd()
    if not hwnd:
        return []
    try:
        if win32.window_pid(hwnd) == os.getpid():
            return []
    except Exception:
        pass

    started = time.monotonic()
    try:
        root = auto.ControlFromHandle(hwnd)
    except Exception:
        root = None
    if root is None:
        return []

    out: list[UiNodeCandidate] = []
    seen_coords: set[str] = set()
    seen_texts: set[str] = set()
    text_only_count = 0
    visited = 0
    max_visited = 600

    def walk(control, depth: int) -> None:
        nonlocal visited, text_only_count
        if depth > 14 or len(out) >= max_nodes or visited >= max_visited:
            return
        if time.monotonic() - started > time_budget_s:
            return
        visited += 1
        try:
            if control.IsOffscreen:
                return
        except Exception:
            pass
        try:
            ctype = str(control.ControlTypeName or "")
        except Exception:
            ctype = ""
        clickable = ctype in _CLICKABLE_TYPES
        editable = ctype in _EDITABLE_TYPES
        scrollable = ctype in _SCROLLABLE_TYPES
        interactive = clickable or editable or scrollable

        name = _safe_name(control)
        class_name = ""
        auto_id = ""
        try:
            class_name = str(control.ClassName or "").strip()
        except Exception:
            pass
        try:
            auto_id = str(control.AutomationId or "").strip()
        except Exception:
            pass

        is_context_text = (not interactive) and text_only_count < 8 and len(name) >= 2
        if interactive or is_context_text:
            rect = _rect_tuple(control)
            if rect is not None:
                left, top, right, bottom = rect
                if right > vx and bottom > vy and left < vx + vw and top < vy + vh:
                    cx = max(vx, min(vx + vw - 1, (left + right) // 2))
                    cy = max(vy, min(vy + vh - 1, (top + bottom) // 2))
                    nx = int(max(0, min(1000, round((cx - vx) * 1000.0 / max(1, vw)))))
                    ny = int(max(0, min(1000, round((cy - vy) * 1000.0 / max(1, vh)))))
                    if interactive:
                        labels = [name] if name else _shallow_child_labels(control)
                        label = " · ".join(x for x in labels if x).strip()[:64]
                    else:
                        label = name[:64]
                    view_id = (auto_id or class_name).replace(" ", "")[:28]
                    if label or editable or view_id:
                        if interactive:
                            dedupe_key = f"{nx // 15}_{ny // 15}_{label[:12]}"
                            dedupe_ok = dedupe_key not in seen_coords
                            if dedupe_ok:
                                seen_coords.add(dedupe_key)
                        else:
                            dedupe_ok = label not in seen_texts
                            if dedupe_ok:
                                seen_texts.add(label)
                        if dedupe_ok:
                            if not interactive:
                                text_only_count += 1
                            fallback = "입력창" if editable else (view_id or ctype.replace("Control", ""))
                            out.append(
                                UiNodeCandidate(
                                    id=len(out),
                                    label=label or fallback,
                                    view_id=view_id,
                                    clickable=clickable,
                                    editable=editable,
                                    scrollable=scrollable,
                                    nx=nx,
                                    ny=ny,
                                    px=cx,
                                    py=cy,
                                )
                            )

        if len(out) >= max_nodes or visited >= max_visited:
            return
        try:
            children = control.GetChildren()
        except Exception:
            children = []
        for child in children:
            walk(child, depth + 1)
            if len(out) >= max_nodes or visited >= max_visited or time.monotonic() - started > time_budget_s:
                break

    try:
        walk(root, 0)
    except Exception as exc:
        LOGGER.debug("ui_nodes walk failed: %s", exc)
    return out
