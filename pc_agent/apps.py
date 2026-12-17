"""Installed app discovery + matching + launching (PC port of aical `openApp`).

aical's Android implementation scanned launcher activities, scored labels with
normalized/romanized Korean matching, and launched the best match. On Windows we
combine guaranteed built-in system targets, Start Menu shortcuts, Desktop
shortcuts, registry App Paths, and a small Korean→English alias bridge.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

try:  # Windows registry is optional for tests / non-Windows dev
    import winreg  # type: ignore
except Exception:  # pragma: no cover
    winreg = None  # type: ignore


@dataclass(frozen=True)
class AppEntry:
    label: str
    target: str
    kind: str = "path"  # path | exe | uri
    short: str = ""

    def display(self) -> str:
        return f"{self.label}|{self.short or self.target}"


_BUILTINS: list[AppEntry] = [
    AppEntry("설정", "ms-settings:", "uri", "ms-settings:"),
    AppEntry("Settings", "ms-settings:", "uri", "ms-settings:"),
    AppEntry("계산기", "calc.exe", "exe", "calc.exe"),
    AppEntry("Calculator", "calc.exe", "exe", "calc.exe"),
    AppEntry("메모장", "notepad.exe", "exe", "notepad.exe"),
    AppEntry("Notepad", "notepad.exe", "exe", "notepad.exe"),
    AppEntry("그림판", "mspaint.exe", "exe", "mspaint.exe"),
    AppEntry("Paint", "mspaint.exe", "exe", "mspaint.exe"),
    AppEntry("탐색기", "explorer.exe", "exe", "explorer.exe"),
    AppEntry("파일 탐색기", "explorer.exe", "exe", "explorer.exe"),
    AppEntry("File Explorer", "explorer.exe", "exe", "explorer.exe"),
    AppEntry("제어판", "control.exe", "exe", "control.exe"),
    AppEntry("Control Panel", "control.exe", "exe", "control.exe"),
    AppEntry("작업 관리자", "taskmgr.exe", "exe", "taskmgr.exe"),
    AppEntry("Task Manager", "taskmgr.exe", "exe", "taskmgr.exe"),
    AppEntry("명령 프롬프트", "cmd.exe", "exe", "cmd.exe"),
    AppEntry("Command Prompt", "cmd.exe", "exe", "cmd.exe"),
    AppEntry("PowerShell", "powershell.exe", "exe", "powershell.exe"),
    AppEntry("파워셸", "powershell.exe", "exe", "powershell.exe"),
]

# Korean colloquial names → substrings matched against discovered English labels.
_KOREAN_ALIAS_TARGETS: dict[str, tuple[str, ...]] = {
    "크롬": ("chrome", "google chrome"),
    "엣지": ("edge", "microsoft edge"),
    "카카오톡": ("kakaotalk", "kakao"),
    "카톡": ("kakaotalk", "kakao"),
    "워드": ("word", "microsoft word"),
    "엑셀": ("excel", "microsoft excel"),
    "파워포인트": ("powerpoint", "microsoft powerpoint"),
    "브이에스코드": ("visual studio code", "vscode"),
    "코드": ("visual studio code", "vscode"),
    "터미널": ("windows terminal", "terminal"),
    "노션": ("notion",),
    "슬랙": ("slack",),
    "디스코드": ("discord",),
    "줌": ("zoom",),
    "스포티파이": ("spotify",),
}

_CHO = ["g", "kk", "n", "d", "tt", "r", "m", "b", "pp", "s", "ss", "", "j", "jj", "ch", "k", "t", "p", "h"]
_JUNG = ["a", "ae", "ya", "yae", "eo", "e", "yeo", "ye", "o", "wa", "wae", "oe", "yo", "u", "wo", "we", "wi", "yu", "eu", "ui", "i"]
_JONG = ["", "k", "k", "k", "n", "n", "n", "t", "l", "k", "m", "p", "l", "l", "l", "l", "m", "p", "p", "s", "ss", "ng", "j", "ch", "k", "t", "p", "h"]
_NORM_RE = re.compile(r"[\s._-]+")


def normalize(text: str) -> str:
    return _NORM_RE.sub("", (text or "").strip().lower())


def romanize_korean(text: str) -> str:
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if 0xAC00 <= code <= 0xD7A3:
            code -= 0xAC00
            out.append(_CHO[code // 588])
            out.append(_JUNG[(code % 588) // 28])
            out.append(_JONG[code % 28])
        elif ch.isalnum():
            out.append(ch.lower())
    return "".join(out)


def subsequence_match(needle: str, haystack: str) -> bool:
    if len(needle) < 3 or len(haystack) < len(needle):
        return False
    consonants = "".join(ch for ch in needle if ch not in "aeiou")
    h_consonants = "".join(ch for ch in haystack if ch not in "aeiou")
    if len(consonants) < 2:
        return False
    idx = 0
    for ch in h_consonants:
        if ch == consonants[idx]:
            idx += 1
            if idx == len(consonants):
                return True
    return False


def score_entry(entry: AppEntry, query: str) -> int:
    raw = (query or "").strip()
    if not raw:
        return 0
    norm_query = normalize(raw)
    roman_query = romanize_korean(norm_query)
    tokens = [t for t in re.split(r"[\s._-]+", raw.lower()) if len(t) >= 2]
    norm_label = normalize(entry.label)
    roman_label = romanize_korean(norm_label)
    short_name = Path(entry.short or entry.target).name.lower()
    norm_target = normalize(short_name)
    target_stem = normalize(Path(short_name).stem if "." in short_name else short_name)
    if norm_label == norm_query or norm_target == norm_query or short_name == raw.lower():
        return 100
    if target_stem and target_stem == norm_query:
        return 90
    if norm_label.startswith(norm_query) or (len(norm_query) >= 2 and norm_query in norm_label):
        return 80
    if len(norm_label) >= 2 and norm_label in norm_query:
        return 70
    if len(norm_query) >= 2 and norm_query in norm_target:
        return 60
    if tokens and all((t in norm_label) or (t in norm_target) for t in tokens):
        return 55
    if len(roman_query) >= 3:
        if roman_label == roman_query or target_stem == roman_query:
            return 85
        if roman_label and roman_query in roman_label:
            return 65
        if norm_target and roman_query in norm_target:
            return 65
        if subsequence_match(roman_query, roman_label) or subsequence_match(roman_query, target_stem):
            return 50
    return 0


def _scan_shortcut_dirs() -> list[Path]:
    dirs: list[Path] = []
    env = os.environ
    for key in ("ProgramData", "APPDATA", "PUBLIC", "USERPROFILE"):
        base = env.get(key)
        if not base:
            continue
        if key == "ProgramData":
            dirs.append(Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
        elif key == "APPDATA":
            dirs.append(Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
        elif key == "PUBLIC":
            dirs.append(Path(base) / "Desktop")
        else:
            dirs.append(Path(base) / "Desktop")
    return dirs


def _scan_start_menu() -> list[AppEntry]:
    out: list[AppEntry] = []
    seen_paths: set[str] = set()
    exts = {".lnk", ".url", ".appref-ms"}
    count = 0
    for base in _scan_shortcut_dirs():
        if not base.exists():
            continue
        try:
            for root, dirs, files in os.walk(base):
                # Skip noisy/uninstall folders if present.
                dirs[:] = [d for d in dirs if d.lower() not in {"uninstall", "setup"}]
                depth = len(Path(root).relative_to(base).parts)
                if depth > 6:
                    dirs[:] = []
                    continue
                for fname in files:
                    if Path(fname).suffix.lower() not in exts:
                        continue
                    path = str(Path(root) / fname)
                    if path in seen_paths:
                        continue
                    seen_paths.add(path)
                    label = Path(fname).stem.strip()
                    if not label:
                        continue
                    out.append(AppEntry(label, path, "path", Path(fname).name))
                    count += 1
                    if count >= 700:
                        return out
        except OSError:
            continue
    return out


def _scan_registry_app_paths() -> list[AppEntry]:
    if winreg is None:
        return []
    out: list[AppEntry] = []
    roots = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"),
    ]
    seen: set[str] = set()
    for hive, sub in roots:
        try:
            key = winreg.OpenKey(hive, sub)
        except OSError:
            continue
        try:
            idx = 0
            while True:
                try:
                    name = winreg.EnumKey(key, idx)
                except OSError:
                    break
                idx += 1
                try:
                    child = winreg.OpenKey(key, name)
                    try:
                        value, _ = winreg.QueryValueEx(child, "")
                    finally:
                        winreg.CloseKey(child)
                except OSError:
                    continue
                target = str(value).strip().strip('"')
                if not target or target in seen:
                    continue
                exe_path = Path(target)
                if exe_path.suffix.lower() != ".exe":
                    continue
                if not exe_path.exists():
                    continue
                seen.add(target)
                label = exe_path.stem
                # Common vendor prefixes produce nicer labels than raw stems.
                if label.lower() in {"msedge", "chrome"}:
                    label = "Microsoft Edge" if label.lower() == "msedge" else "Google Chrome"
                out.append(AppEntry(label, target, "exe", exe_path.name))
        finally:
            try:
                winreg.CloseKey(key)
            except OSError:
                pass
    return out


def _add_korean_aliases(entries: list[AppEntry]) -> list[AppEntry]:
    extra: list[AppEntry] = []
    existing = {normalize(e.label) for e in entries}
    for korean, needles in _KOREAN_ALIAS_TARGETS.items():
        if normalize(korean) in existing:
            continue
        for entry in entries:
            low_label = normalize(entry.label)
            low_short = normalize(entry.short or entry.target)
            if any(n.replace(" ", "") in low_label or n.replace(" ", "") in low_short for n in needles):
                extra.append(AppEntry(korean, entry.target, entry.kind, entry.short or entry.target))
                existing.add(normalize(korean))
                break
    return extra


class AppIndex:
    def __init__(self, entries: list[AppEntry] | None = None):
        self.entries: list[AppEntry] = list(entries) if entries is not None else self.scan_entries()
        self._seen_labels = {normalize(e.label) for e in self.entries}

    @classmethod
    def scan(cls) -> "AppIndex":
        return cls(None)

    @staticmethod
    def scan_entries() -> list[AppEntry]:
        entries: list[AppEntry] = list(_BUILTINS)
        seen = {normalize(e.label) for e in entries}
        scanned = _scan_start_menu() + _scan_registry_app_paths()
        for e in scanned:
            key = normalize(e.label)
            if not key or key in seen:
                # Prefer a real shortcut/registry entry over a duplicate label.
                continue
            entries.append(e)
            seen.add(key)
        entries.extend(_add_korean_aliases(entries))
        entries.sort(key=lambda e: normalize(e.label))
        return entries

    def strings(self, limit: int = 280) -> list[str]:
        out: list[str] = []
        for e in self.entries:
            s = e.display()
            if s not in out:
                out.append(s)
            if len(out) >= limit:
                break
        return out

    def find(self, query: str) -> AppEntry | None:
        raw = (query or "").strip()
        if not raw:
            return None
        best: AppEntry | None = None
        best_score = 0
        for entry in self.entries:
            s = score_entry(entry, raw)
            if s > best_score:
                best_score = s
                best = entry
        return best if best_score > 0 else None

    def open(self, query: str) -> bool:
        raw = (query or "").strip()
        if not raw:
            return False
        entry = self.find(raw)
        if entry is not None:
            if self._launch(entry):
                return True
        return self._try_direct(raw)

    def _launch(self, entry: AppEntry) -> bool:
        try:
            if entry.kind in {"uri", "path"}:
                os.startfile(entry.target)  # type: ignore[attr-defined]
                return True
            if entry.kind == "exe":
                target = entry.target
                if not Path(target).exists():
                    resolved = shutil.which(target)
                    if resolved:
                        target = resolved
                    else:
                        return False
                subprocess.Popen([target], close_fds=True, shell=False)
                return True
        except Exception:
            return False
        return False

    def _try_direct(self, raw: str) -> bool:
        try:
            if ":" in raw and " " not in raw:
                os.startfile(raw)  # type: ignore[attr-defined]
                return True
            if Path(raw).exists():
                os.startfile(raw)  # type: ignore[attr-defined]
                return True
            resolved = shutil.which(raw)
            if resolved:
                subprocess.Popen([resolved], close_fds=True, shell=False)
                return True
        except Exception:
            return False
        return False


_DEFAULT_INDEX: AppIndex | None = None


def default_app_index() -> AppIndex:
    global _DEFAULT_INDEX
    if _DEFAULT_INDEX is None:
        _DEFAULT_INDEX = AppIndex.scan()
    return _DEFAULT_INDEX


def reset_cache() -> None:
    global _DEFAULT_INDEX
    _DEFAULT_INDEX = None


def open_app(query: str) -> bool:
    return default_app_index().open(query)


def installed_app_strings(limit: int = 280) -> list[str]:
    return default_app_index().strings(limit)
