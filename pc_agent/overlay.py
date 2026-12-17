"""Click-through HUD + ink overlay for Windows (Tkinter, Windows-only).

Port of aical's Freefall HUD / SkydiveInk overlay:
- warm cream HUD card with tone-colored accent (listening blue / acting orange / warn amber / error red)
- transparent click-through full-virtual-screen canvas for ink marks, labels and input feedback
- optional capture exclusion (`SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`)

Two wrappers share the same Tk implementation (`_OverlayWindows`):
- `PcOverlay`: runs its own Tk interpreter in a background thread (CLI / MCP / headless)
- `InlinePcOverlay`: uses an existing Tk root in the main thread (control panel UI),
  avoiding multiple Tk interpreters in one process.
"""

from __future__ import annotations

import logging
import queue
import threading
from dataclasses import dataclass

from . import win32

LOGGER = logging.getLogger("pc_agent.overlay")

# Palette adapted from aical `OverlayPalette.kt`
SURFACE = "#FBF9F5"
CARD = "#FFFFFF"
BORDER = "#E5DFD5"
TEXT = "#17140F"
MUTED = "#706A61"
BLUE = "#3A82F6"
BRAND_COBALT = "#2563EB"
ORANGE = "#EA580C"
AMBER = "#D97706"
STOP = "#EF4444"
ERROR_BORDER = "#FCA5A5"
FEEDBACK_RING = "#3A82F6"
FEEDBACK_HALO = "#FFFFFF"

TONE_COLORS = {
    "listening": BLUE,
    "acting": ORANGE,
    "warn": AMBER,
    "error": STOP,
    "muted": MUTED,
}

INK_COLORS = {
    "primary": BLUE,
    "cyan": "#00FFFF",
    "blue": "#4094FF",
    "green": "#33D973",
    "red": "#FF4040",
    "yellow": "#FFD926",
    "orange": "#F97316",
    "purple": "#B859FF",
    "pink": "#FF6BB8",
    "magenta": "#FF00FF",
    "white": "#FFFFFF",
    "black": "#000000",
    "gray": "#808080",
}

TRANSPARENT_KEY = "#010203"


@dataclass(frozen=True)
class InputVisual:
    kind: str  # tap | long_press | swipe
    points: tuple[tuple[float, float], ...]  # physical screen pixels
    duration_ms: int = 380


class _OverlayWindows:
    """Tk widgets for HUD + ink. Must be constructed and used in its Tk thread."""

    def __init__(
        self,
        root,
        *,
        show_hud: bool = True,
        show_ink: bool = True,
        show_input: bool = True,
        exclude_from_capture: bool = True,
    ):
        import tkinter as tk
        import tkinter.font as tkfont

        self.root = root
        self._show_hud = bool(show_hud)
        self._show_ink = bool(show_ink)
        self._show_input = bool(show_input)
        self._exclude_from_capture = bool(exclude_from_capture)
        self.vx, self.vy, self.vw, self.vh = win32.virtual_screen_rect()
        self._state = {"reply": "", "status": "대기 중", "input_after": None, "input_items": []}
        self._hud_width = 368
        self._hud_x = self.vx + max(0, self.vw - self._hud_width - 24)
        self._hud_y = self.vy + int(self.vh * 0.12)

        ink = tk.Toplevel(root)
        ink.overrideredirect(True)
        ink.geometry(f"{self.vw}x{self.vh}+{self.vx}+{self.vy}")
        ink.configure(bg=TRANSPARENT_KEY)
        try:
            ink.attributes("-topmost", True)
            ink.attributes("-transparentcolor", TRANSPARENT_KEY)
        except Exception:
            pass
        canvas = tk.Canvas(ink, width=self.vw, height=self.vh, bg=TRANSPARENT_KEY, highlightthickness=0, bd=0)
        canvas.pack(fill="both", expand=True)

        hud = tk.Toplevel(root)
        hud.overrideredirect(True)
        hud.configure(bg=SURFACE)
        try:
            hud.attributes("-topmost", True)
        except Exception:
            pass
        hud.geometry(f"{self._hud_width}x120+{self._hud_x}+{self._hud_y}")
        outer = tk.Frame(hud, bg=SURFACE, highlightthickness=1, highlightbackground=BORDER, padx=14, pady=12)
        outer.pack(fill="both", expand=True)
        top_row = tk.Frame(outer, bg=SURFACE)
        top_row.pack(fill="x")
        accent = tk.Canvas(top_row, width=12, height=12, bg=SURFACE, highlightthickness=0, bd=0)
        accent.pack(side="left", padx=(0, 8))
        accent_dot = accent.create_oval(1, 1, 11, 11, fill=BLUE, outline="")
        status_label = tk.Label(
            top_row,
            text="대기 중",
            font=("Malgun Gothic", 10, "bold"),
            bg=SURFACE,
            fg=TEXT,
            anchor="w",
            justify="left",
        )
        status_label.pack(side="left", fill="x", expand=True)
        reply_label = tk.Label(
            outer,
            text="",
            font=("Malgun Gothic", 9),
            bg=SURFACE,
            fg="#2B2620",
            anchor="w",
            justify="left",
            wraplength=self._hud_width - 36,
        )
        reply_label.pack(fill="x", pady=(8, 0))
        reply_label.pack_forget()
        hud.withdraw()

        # Pass root explicitly: another Tk interpreter may live in the main thread.
        try:
            font_label = tkfont.Font(root=root, family="Malgun Gothic", size=11, weight="bold")
        except Exception:
            font_label = tkfont.Font(root=root, size=11, weight="bold")

        self.ink = ink
        self.hud = hud
        self.outer = outer
        self.canvas = canvas
        self.accent = accent
        self.accent_dot = accent_dot
        self.status_label = status_label
        self.reply_label = reply_label
        self.font_label = font_label

        self.ink_hwnd = self._hwnd_of(ink)
        self.hud_hwnd = self._hwnd_of(hud)
        self.hwnds = [h for h in (self.ink_hwnd, self.hud_hwnd) if h]
        if self.ink_hwnd:
            win32.make_overlay_window(self.ink_hwnd, click_through=True, topmost=True)
            if self._exclude_from_capture:
                win32.exclude_from_capture(self.ink_hwnd)
        if self.hud_hwnd:
            win32.make_overlay_window(self.hud_hwnd, click_through=False, topmost=True)
            if self._exclude_from_capture:
                win32.exclude_from_capture(self.hud_hwnd)

    @staticmethod
    def _hwnd_of(window) -> int:
        try:
            window.update_idletasks()
            child = int(window.winfo_id())
            parent = win32.get_parent_hwnd(child)
            return parent or child
        except Exception:
            return 0

    def surface(self) -> None:
        try:
            self.ink.update_idletasks()
            self.ink.deiconify()
            self.ink.lift()
        except Exception:
            pass

    def _update_hud_geometry(self) -> None:
        try:
            self.hud.update_idletasks()
            req_h = max(56, self.hud.winfo_reqheight())
            self.hud.geometry(f"{self._hud_width}x{req_h}+{self._hud_x}+{self._hud_y}")
        except Exception:
            pass

    def _present_hud(self) -> None:
        try:
            self.hud.deiconify()
            self.hud.lift()
        except Exception:
            pass
        self._update_hud_geometry()

    def apply_working(self, status: str, tone: str = "acting", warning: bool = False) -> None:
        self._state["status"] = status
        self.status_label.configure(text=status)
        color = STOP if warning else TONE_COLORS.get(tone, ORANGE)
        self.accent.itemconfigure(self.accent_dot, fill=color)
        self.outer.configure(highlightbackground=ERROR_BORDER if warning else BORDER)
        if self._state["reply"]:
            self.reply_label.configure(text=self._state["reply"])
            self.reply_label.pack(fill="x", pady=(8, 0))
        else:
            self.reply_label.pack_forget()
        self._present_hud()

    def apply_reply(self, text: str) -> None:
        self._state["reply"] = text
        self.reply_label.configure(text=text)
        if text:
            self.reply_label.pack(fill="x", pady=(8, 0))
        else:
            self.reply_label.pack_forget()
        self._present_hud()

    def apply_stop_reason(self, reason: str) -> None:
        self._state["reply"] = reason
        self.apply_working(reason, "error", True)

    def hide_hud(self) -> None:
        try:
            self.hud.withdraw()
        except Exception:
            pass

    def _clear_input_items(self) -> None:
        for item in self._state["input_items"]:
            try:
                self.canvas.delete(item)
            except Exception:
                pass
        self._state["input_items"] = []
        if self._state["input_after"] is not None:
            try:
                self.ink.after_cancel(self._state["input_after"])
            except Exception:
                pass
            self._state["input_after"] = None

    def show_input(self, visual: InputVisual) -> None:
        self._clear_input_items()
        items: list[int] = []
        canvas = self.canvas
        try:
            if visual.kind in {"tap", "long_press"} and visual.points:
                px, py = visual.points[0]
                lx, ly = px - self.vx, py - self.vy
                radius = 26 if visual.kind == "tap" else 34
                items.append(canvas.create_oval(lx - radius, ly - radius, lx + radius, ly + radius, outline=FEEDBACK_HALO, width=5))
                items.append(canvas.create_oval(lx - radius, ly - radius, lx + radius, ly + radius, outline=FEEDBACK_RING, width=2))
                dot = 7 if visual.kind == "tap" else 10
                items.append(canvas.create_oval(lx - dot, ly - dot, lx + dot, ly + dot, fill=BRAND_COBALT, outline=FEEDBACK_HALO))
            elif visual.kind == "swipe" and len(visual.points) >= 2:
                (x1, y1), (x2, y2) = visual.points[0], visual.points[-1]
                lx1, ly1, lx2, ly2 = x1 - self.vx, y1 - self.vy, x2 - self.vx, y2 - self.vy
                items.append(canvas.create_line(lx1, ly1, lx2, ly2, fill=FEEDBACK_HALO, width=7, capstyle="round"))
                items.append(canvas.create_line(lx1, ly1, lx2, ly2, fill=FEEDBACK_RING, width=3, capstyle="round"))
                items.append(canvas.create_oval(lx2 - 6, ly2 - 6, lx2 + 6, ly2 + 6, fill=BRAND_COBALT, outline=FEEDBACK_HALO))
        except Exception:
            pass
        self._state["input_items"] = items
        delay = max(120, int(visual.duration_ms))

        def cleanup() -> None:
            for item in self._state["input_items"]:
                try:
                    canvas.delete(item)
                except Exception:
                    pass
            self._state["input_items"] = []
            self._state["input_after"] = None

        try:
            self._state["input_after"] = self.ink.after(delay, cleanup)
        except Exception:
            pass

    def draw(self, points_norm: list[tuple[float, float]], color: str = "cyan", size: float = 5.0, label: str | None = None) -> None:
        if not points_norm:
            return
        hex_color = INK_COLORS.get((color or "cyan").lower(), INK_COLORS["cyan"])
        pts: list[float] = []
        for nx, ny in points_norm:
            pts.extend(
                [
                    max(0.0, min(1000.0, float(nx))) / 1000.0 * self.vw,
                    max(0.0, min(1000.0, float(ny))) / 1000.0 * self.vh,
                ]
            )
        width = max(2, int(round(max(1.0, min(64.0, float(size))))))
        canvas = self.canvas
        try:
            if len(pts) >= 4:
                canvas.create_line(*pts, fill=hex_color, width=width, capstyle="round", joinstyle="round", smooth=True, tags=("ink",))
            else:
                cx, cy = pts[0], pts[1]
                r = max(6, width)
                canvas.create_oval(cx - r, cy - r, cx + r, cy + r, outline=hex_color, width=max(2, width // 2), tags=("ink",))
            if label:
                text = str(label)[:160]
                lx, ly = pts[-2], pts[-1]
                try:
                    tw = self.font_label.measure(text)
                except Exception:
                    tw = max(40, len(text) * 10)
                box_w = min(self.vw - 16, tw + 18)
                box_h = 30
                bx = max(8, min(self.vw - box_w - 8, lx + 12))
                by = max(8, min(self.vh - box_h - 8, ly - 38))
                canvas.create_rectangle(bx, by, bx + box_w, by + box_h, fill="#17140F", outline="#FFFFFF", width=1, tags=("ink",))
                canvas.create_text(bx + 9, by + box_h // 2, text=text, anchor="w", fill="#FFFFFF", font=self.font_label, tags=("ink",))
        except Exception:
            pass

    def clear_ink(self) -> None:
        try:
            self.canvas.delete("ink")
        except Exception:
            pass

    def handle(self, cmd: tuple) -> None:
        kind = cmd[0]
        if kind == "working":
            self.apply_working(cmd[1], cmd[2], cmd[3])
        elif kind == "reply":
            self.apply_reply(cmd[1])
        elif kind == "stop_reason":
            self.apply_stop_reason(cmd[1])
        elif kind == "hide_hud":
            self.hide_hud()
        elif kind == "input":
            self.show_input(cmd[1])
        elif kind == "draw":
            self.draw(cmd[1], cmd[2], cmd[3], cmd[4])
        elif kind == "clear_ink":
            self.clear_ink()

    def destroy(self) -> None:
        self._clear_input_items()
        for window in (self.ink, self.hud):
            try:
                window.destroy()
            except Exception:
                pass


class PcOverlay:
    """Threaded Tk overlay (own Tk interpreter/thread). Use when no other Tk root exists."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        show_hud: bool = True,
        show_ink: bool = True,
        show_input: bool = True,
        exclude_from_capture: bool = True,
    ):
        self.enabled = bool(enabled)
        self._show_hud = bool(show_hud)
        self._show_ink = bool(show_ink)
        self._show_input = bool(show_input)
        self.exclude_from_capture = bool(exclude_from_capture)
        self._queue: "queue.Queue[tuple]" = queue.Queue()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._error: str = ""
        self._hwnds: list[int] = []

    def start(self) -> bool:
        if not self.enabled:
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        win32.enable_dpi_awareness()
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, name="pc-agent-overlay", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=6.0)
        if self._error:
            LOGGER.warning("overlay disabled: %s", self._error)
            self.enabled = False
            return False
        return bool(self._thread is not None and self._thread.is_alive())

    def _put(self, item: tuple) -> None:
        if not self.enabled:
            return
        if self._thread is None:
            self.start()
        if self._thread is not None and self._thread.is_alive():
            self._queue.put(item)

    def show_working(self, status: str, tone: str = "acting", warning: bool = False) -> None:
        if self._show_hud:
            self._put(("working", str(status), str(tone), bool(warning)))

    def show_reply(self, text: str) -> None:
        if self._show_hud:
            self._put(("reply", str(text)))

    def show_stop_reason(self, reason: str) -> None:
        if self._show_hud:
            self._put(("stop_reason", str(reason)))

    def hide_hud(self) -> None:
        self._put(("hide_hud",))

    def show_input(self, visual: InputVisual) -> None:
        if self._show_input:
            self._put(("input", visual))

    def draw(self, normalized_points: list[tuple[float, float]], color: str = "cyan", size: float = 5.0, label: str | None = None) -> None:
        if self._show_ink:
            self._put(("draw", list(normalized_points), str(color), float(size), label))

    def clear_ink(self) -> None:
        self._put(("clear_ink",))

    def close(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            self._queue.put(("close",))
            self._thread.join(timeout=2.5)
        self._thread = None

    @property
    def hwnds(self) -> list[int]:
        return list(self._hwnds)

    @property
    def error(self) -> str:
        return self._error

    # -- Tk thread -------------------------------------------------------
    def _run(self) -> None:
        """Tk owns thread-local state; collect all Tk cycles in this same thread."""
        try:
            self._run_ui()
        except Exception as exc:  # pragma: no cover - GUI failure path
            self._error = f"{type(exc).__name__}: {exc}"
            LOGGER.exception("overlay thread failed")
            self._ready.set()
        finally:
            import gc

            gc.collect()

    def _run_ui(self) -> None:
        import tkinter as tk

        root = tk.Tk()
        root.withdraw()
        root.title("PC Agent Overlay")
        ui = _OverlayWindows(
            root,
            show_hud=self._show_hud,
            show_ink=self._show_ink,
            show_input=self._show_input,
            exclude_from_capture=self.exclude_from_capture,
        )
        self._hwnds = list(ui.hwnds)
        ui.surface()

        def process_queue() -> None:
            try:
                while True:
                    cmd = self._queue.get_nowait()
                    if cmd[0] == "close":
                        try:
                            root.quit()
                        except Exception:
                            pass
                        return
                    ui.handle(cmd)
            except queue.Empty:
                pass
            try:
                root.after(25, process_queue)
            except Exception:
                pass

        root.after(25, process_queue)
        self._ready.set()
        root.mainloop()
        # Tear down Tk inside the thread that created it so Tcl never crosses threads.
        ui.destroy()
        try:
            root.destroy()
        except Exception:
            pass
        try:
            if getattr(tk, "_default_root", None) is root:
                tk._default_root = None
        except Exception:
            pass


class InlinePcOverlay:
    """Overlay hosted on an existing Tk root (main thread), safe for the control UI.

    Session calls come from a worker thread, so public methods enqueue commands
    and a `root.after` pump executes them on the main Tk thread.
    """

    def __init__(
        self,
        root,
        *,
        enabled: bool = True,
        show_hud: bool = True,
        show_ink: bool = True,
        show_input: bool = True,
        exclude_from_capture: bool = True,
    ):
        self.enabled = bool(enabled)
        self._show_hud = bool(show_hud)
        self._show_ink = bool(show_ink)
        self._show_input = bool(show_input)
        self._root = root
        self._closed = False
        self._error = ""
        self._queue: "queue.Queue[tuple]" = queue.Queue()
        self._ui: _OverlayWindows | None = None
        self._hwnds: list[int] = []
        self._after_id = None
        if self.enabled:
            self._ui = _OverlayWindows(
                root,
                show_hud=self._show_hud,
                show_ink=self._show_ink,
                show_input=self._show_input,
                exclude_from_capture=exclude_from_capture,
            )
            self._hwnds = list(self._ui.hwnds)
            self._ui.surface()
            try:
                self._after_id = root.after(25, self._pump)
            except Exception as exc:
                self._error = f"{type(exc).__name__}: {exc}"
                LOGGER.warning("inline overlay scheduling failed: %s", exc)
                self.enabled = False

    def start(self) -> bool:
        return self.enabled and not self._closed and self._error == ""

    def _put(self, item: tuple) -> None:
        if not self.enabled or self._closed:
            return
        self._queue.put(item)

    def show_working(self, status: str, tone: str = "acting", warning: bool = False) -> None:
        if self._show_hud:
            self._put(("working", str(status), str(tone), bool(warning)))

    def show_reply(self, text: str) -> None:
        if self._show_hud:
            self._put(("reply", str(text)))

    def show_stop_reason(self, reason: str) -> None:
        if self._show_hud:
            self._put(("stop_reason", str(reason)))

    def hide_hud(self) -> None:
        self._put(("hide_hud",))

    def show_input(self, visual: InputVisual) -> None:
        if self._show_input:
            self._put(("input", visual))

    def draw(self, normalized_points: list[tuple[float, float]], color: str = "cyan", size: float = 5.0, label: str | None = None) -> None:
        if self._show_ink:
            self._put(("draw", list(normalized_points), str(color), float(size), label))

    def clear_ink(self) -> None:
        self._put(("clear_ink",))

    def _pump(self) -> None:
        if self._closed:
            return
        try:
            while True:
                cmd = self._queue.get_nowait()
                if self._ui is not None:
                    self._ui.handle(cmd)
        except queue.Empty:
            pass
        except Exception:
            LOGGER.debug("inline overlay pump failed", exc_info=True)
        if not self._closed:
            try:
                self._after_id = self._root.after(25, self._pump)
            except Exception:
                self._closed = True

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._after_id is not None:
            try:
                self._root.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None
        if self._ui is not None:
            self._ui.destroy()
            self._ui = None

    @property
    def hwnds(self) -> list[int]:
        return list(self._hwnds)

    @property
    def error(self) -> str:
        return self._error
