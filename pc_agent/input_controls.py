"""Mouse/keyboard actions on Windows (SendInput).

Mirrors the aical Phone Agent action semantics:
- tap -> click (50ms press)
- long_press -> 1s press
- swipe -> mouse drag for duration_ms
- scroll -> wheel at normalized point
- type -> unicode text input, optional clear (Ctrl+A, Backspace) first
- key -> enter/back(Esc)/home(Win)/delete(Backspace)/tab
"""

from __future__ import annotations

import time

from . import win32

KEY_VK = {
    "enter": win32.VK_RETURN,
    "back": win32.VK_ESCAPE,
    "home": win32.VK_LWIN,
    "delete": win32.VK_BACK,
    "tab": win32.VK_TAB,
}

KEY_LABELS = {
    "enter": "Enter",
    "back": "뒤로",
    "home": "홈",
    "delete": "백스페이스",
    "tab": "Tab",
    "recents": "최근 앱",
}


class InputController:
    """SendInput-based mouse/keyboard controller."""

    def click(self, x: int, y: int, button: str = "left", hold_ms: int = 50) -> None:
        win32.mouse_move(x, y)
        time.sleep(0.02)
        win32.mouse_down(button)
        time.sleep(max(0.01, hold_ms / 1000.0))
        win32.mouse_up(button)

    def long_press(self, x: int, y: int, hold_ms: int = 1000) -> None:
        win32.mouse_move(x, y)
        time.sleep(0.02)
        win32.mouse_down("left")
        try:
            time.sleep(max(0.05, hold_ms / 1000.0))
        finally:
            win32.mouse_up("left")

    def drag(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 350) -> None:
        duration = max(80, min(2000, int(duration_ms)))
        win32.mouse_move(x1, y1)
        time.sleep(0.03)
        win32.mouse_down("left")
        steps = max(6, duration // 18)
        try:
            for i in range(1, steps + 1):
                t = i / steps
                # Ease-in-out curve feels more human and gives apps time to process drags.
                eased = t * t * (3 - 2 * t)
                x = int(round(x1 + (x2 - x1) * eased))
                y = int(round(y1 + (y2 - y1) * eased))
                win32.mouse_move(x, y)
                time.sleep(duration / 1000.0 / steps)
        finally:
            win32.mouse_up("left")

    def scroll(self, x: int, y: int, direction: str = "down", amount: float = 0.5) -> None:
        win32.mouse_move(x, y)
        time.sleep(0.05)
        direction = (direction or "down").strip().lower()
        amount = max(0.1, min(1.0, float(amount)))
        notches = max(1, int(round(amount * 6)))
        delta = -120 * notches if direction == "down" else 120 * notches
        for _ in range(notches):
            win32.mouse_wheel(delta // notches if notches else delta)
            time.sleep(0.03)

    def type_text(self, text: str, clear: bool = False) -> None:
        if clear:
            win32.hotkey([win32.VK_CONTROL, win32.VK_A])
            time.sleep(0.05)
            win32.press_vk(win32.VK_BACK)
            time.sleep(0.04)
        if text:
            win32.send_unicode_text(text)

    def press_key(self, key: str) -> bool:
        key = (key or "").strip().lower()
        if key == "recents":
            win32.hotkey([win32.VK_MENU, win32.VK_TAB])
            return True
        vk = KEY_VK.get(key)
        if vk is None:
            return False
        if key == "home":
            # Win key is an extended key; a quick down/up opens the Start menu.
            win32.press_vk(vk, extended=True, hold_ms=40)
        else:
            win32.press_vk(vk, hold_ms=30)
        return True


def key_label(key: str) -> str:
    return KEY_LABELS.get((key or "").strip().lower(), key)
