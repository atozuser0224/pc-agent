# PC Agent Architecture

PC Agent는 aical(PulseRoute)의 Phone Agent를 Windows PC용으로 이식한 독립 프로젝트다.
Android 접근성/제스처/오버레이를 Windows GDI/SendInput/UI Automation/Tk 오버레이로 바꾸고,
동일한 DeepSeek Vision 루프와 프로토콜을 유지하며, MCP stdio 서버를 추가로 노출한다.

---

## 1. 실행 흐름 (runner)

```text
goal
  │
  ▼
[step 0 fast path]  ── goal이 "홈/뒤로/최근 앱" 또는 "X 열어줘/open X"면 즉시 실행 후 종료
  │
  ▼
┌──────────────────────────── step loop (max_steps by effort) ────────────────────────────┐
│ 1. foreground_app()  +  dump_ui_nodes()  (UI Automation)                                │
│ 2. ui_nodes >= 3 이고 need_screen 강제가 아니면 tree-only (스크린샷 생략)               │
│    아니면 screen.capture_jpeg(max_side=768, quality=65)                                 │
│ 3. planner.plan_step(StepRequest)  ── DeepSeek /chat/completions (vision + JSON)       │
│ 4. plan.reply → HUD/오버레이 표시, previous_reply 갱신                                 │
│ 5. actions 없음 → Done(reply or status)                                                │
│ 6. 각 action 실행 (session.perform) → ActionResult(kind, detail, ok)                    │
│    · need_screen → 다음 스텝에서 강제 캡처                                               │
│    · 실패한 action이 있으면 history.result 에 실패 문구 기록                             │
│    · draw(label) → reply 로 승격                                                        │
│ 7. history append (step, action.join("; ")[:420], result, status)                       │
│ 8. plan.done → Done                                                                     │
│ 9. 화면 변경 대기(최대 450ms) 후 다음 스텝                                               │
└─────────────────────────────────────────────────────────────────────────────────────────┘
  │
  ▼
Done 후: wait_for_follow_ups=True면 추가 지시 큐 대기(세션 유지), 아니면 COMPLETED 반환
```

- effort별 최대 스텝: `none`/`xlow` 10, `low` 14, `medium` 20, `high` 28 (aical과 동일).
- 액션 실행 전 380ms 대기, 실패 시 180ms 대기, open_app 성공 시 650ms 대기 (aical과 동일).
- `screen_version()`은 64×36 그레이스케일 해시로 화면 변화를 감지하고 `await_screen_change`는 최대 450ms 폴링한다.

---

## 2. 프로토콜 (`protocol.py`)

aical의 `PhoneAgentStepRequest` / `PhoneAgentPlan` 필드명과 제한을 유지한다.

### 요청

| 필드 | 타입 | 제한/기본 |
|---|---|---|
| `goal` | string | 1~4000, 필수 |
| `step` | int | 1~100, 기본 1 |
| `max_steps` | int | 1~60, 기본 18 |
| `screen` | object | `width, height, screen_width, screen_height` (1~16384, PC 다중 모니터 대응으로 aical의 4096에서 확장), `image_base64`, `mime_type`("image/jpeg") |
| `history` | array | 최대 40, 각 `{step, action<=600, result<=600, status<=120}` |
| `follow_ups` | string[] | 최대 8, 각 400자 |
| `previous_reply` | string? | 최대 1200 |
| `effort` | string | 최대 16, 기본 "low" |
| `installed_apps` | string[] | 최대 350, 각 160자 (`이름|실행대상`) |
| `ui_nodes` | array | 최대 40, 각 `{id, label<=120, view_id<=60, clickable, editable, scrollable, x, y}` (x,y 0~1000) |
| `foreground_app` | string | 최대 160 |

### 응답 (`planner.plan_step`)

```json
{
  "ok": true,
  "provider": "deepseek",
  "model": "deepseek/deepseek-v4.1-flash-eco",
  "latency_ms": 3094,
  "plan": {"thought": "...", "status": "...", "reply": "...", "done": false, "actions": [...]},
  "usage": {...}
}
```

### DeepSeek 호출

- 엔드포인트: `{DEEPSEEK_BASE_URL}/chat/completions` (OpenAI 호환)
- payload: `model`, `messages`, `temperature=0.1`, `max_tokens=900`, `response_format={"type":"json_object"}`, 선택적 `reasoning_effort`
  - effort 매핑: `high → "medium"`, `low|medium → "low"`, 그 외 생략
  - 이미지가 있고 첫 시도일 때만 요청 effort 사용, 재시도/이미지 없음은 `"none"`(생략)
- system: PC Agent 한국어 시스템 프롬프트 (`planner.PC_AGENT_SYSTEM_PROMPT`)
- user content: 텍스트(목표/단계/스크린샷 크기/이전 기록/추가 지시/포그라운드 앱/UI 노드/앱 목록/이전 답변) + `image_url` data URL (이미지가 있을 때만)
- JSON/스키마 오류 시 1회 재시도: 이전 assistant 응답 + "이전 응답이 스키마와 맞지 않습니다…" 교정 메시지 추가
- HTTP 오류 매핑: 401 인증 실패(502), 403 권한/잔액(502), 429 한도(429), 타임아웃(504), 연결 오류(502), 기타 비200(502)
- `health()`: `agent_mode != mock` && 키가 실제 값일 때만 ok. 플레이스홀더(`your_...`)는 미설정 처리.

### 액션 정규화 (`normalize_action` / `normalize_plan`)

| 항목 | 규칙 |
|---|---|
| 별칭 | `click→tap`, `longpress→long_press`, `drag→swipe`, `input/text→type`, `press_key/hotkey→key`, `sleep→wait`, `annotate/ink→draw`, `clear→clear_ink`, `launch_app→open_app`, `tap_node→click_node`, `screenshot→need_screen` |
| 종료 액션 | `done/finish/stop` → `None` (무시) |
| step당 액션 수 | 5개 초과분 무시 |
| 좌표 | 0~1000 정규화, 소수 2자리 반올림, 범위 밖이면 오류 |
| `click_node` | 정수 `node_id` 필수, 0 이상 |
| `open_app` | `app/name/exe/target` 1~120자 |
| `swipe` | duration 120~1800ms (기본 350) |
| `scroll` | direction `down|up`, amount 0.1~1.0 (기본 0.5), x/y 기본 500 |
| `type` | 비어 있지 않은 문자열 최대 600자, `clear` bool |
| `key` | `enter|back|home|delete|tab` 별칭(`return`, `escape/esc`, `backspace`); `space` → type " " |
| `wait` | ms 80~5000 (기본 500), `seconds` 허용 |
| `draw` | points 1~80개, label 최대 160자, color 13종(미지의 값은 cyan), size 1~64 (라벨 있으면 기본 22, 없으면 5), 라벨 있으면 기본 색 primary |
| `clear_ink` | 인자 없음 |
| plan | actions가 없고 `done`도 false면 오류; `status` 60자, `reply` 900자, `thought` 500자로 절단 |

---

## 3. Windows 구현 세부

### 3.1 화면 (`screen.py`, `win32.capture_screen_bgra`)

- 프로세스 시작 시 DPI 인식: `SetProcessDpiAwarenessContext(PER_MONITOR_AWARE_V2)` → `shcore.SetProcessDpiAwareness(2)` → `SetProcessDPIAware` 폴백.
- 가상 데스크톱: `SM_XVIRTUALSCREEN / SM_YVIRTUALSCREEN / SM_CXVIRTUALSCREEN / SM_CYVIRTUALSCREEN`.
- 캡처: 메모리 DC + 32-bit top-down DIB section + `BitBlt(SRCCOPY)` → BGRA → Pillow RGB → 최대 변 `max_side`(기본 768) LANCZOS 축소 → JPEG quality 65.
- `Display(width, height, screen_width, screen_height, origin_x, origin_y)`:
  - `width/height` = 모델에 보낸 프레임 크기 (프롬프트의 "스크린샷 프레임")
  - `screen_width/screen_height` = 물리 가상 화면 크기 (프롬프트의 "실제 화면")
  - `screen_point(nx, ny)` = `(nx/1000 * screen_width + origin_x, ny/1000 * screen_height + origin_y)`
- `fingerprint()`: 64×36 그레이스케일 SHA-1 (화면 변화 감지용).

### 3.2 입력 (`win32.py`, `input_controls.py`)

- `SendInput` 절대 좌표: `MOUSEEVENTF_MOVE | ABSOLUTE | VIRTUALDESK` (0~65535 정규화).
- 클릭 50ms, 롱프레스 1000ms, 드래그는 ease-in-out 보간(최소 6스텝), 휠은 스텝당 ±120.
- `scroll(direction=down)` → 음수 휠 델타 (아래 내용 보기), amount → 1~6 노치.
- 타이핑: `KEYEVENTF_UNICODE`로 UTF-16 코드 유닛 전송 (한글 직접 입력, IME 불필요). `\n`/`\r`은 Enter, `\t`은 Tab. 64 이벤트 청크.
- clear=true: `Ctrl+A` → `Backspace` 후 입력.
- 키: enter=`VK_RETURN`, back=`VK_ESCAPE`, home=`VK_LWIN`(확장키), delete=`VK_BACK`, tab=`VK_TAB`, `recents`=`Alt+Tab`(빠른 경로 내부용).
- 포그라운드 앱: `GetForegroundWindow` → 제목, PID, `QueryFullProcessImageNameW`의 exe 이름. `"제목 (exe)"` 형식.
- PC Agent 자신의 컨트롤 창이 포그라운드이면 마지막 외부 포그라운드 창을 사용한다 (컨트롤 패널이 자기 자신을 보지 않도록).

### 3.3 UI Automation (`ui_nodes.py`)

- `uiautomation.ControlFromHandle(hwnd)`로 포그라운드 창 트리를 DFS (깊이 14, 방문 600, 시간 예산 1.4s, 노드 최대 32).
- 클릭 가능: Button/Hyperlink/MenuItem/TabItem/CheckBox/RadioButton/ListItem/TreeItem/SplitButton/ComboBox/DataItem/HeaderItem/Thumb.
- 편집 가능: EditControl. 스크롤 가능: List/Document/Tree/Table/DataGrid/ScrollBar.
- 상호작용 노드는 자식 라벨을 최대 3개 수집해 `" · "`로 결합(64자). 비상호작용 텍스트는 맥락용으로 최대 8개.
- 중복 제거: 상호작용은 `nx//15_ny//15_label[:12]`, 텍스트는 라벨 기준.
- 출력 좌표: `nx, ny` 0~1000 정규화 + 실제 픽셀 중심 `px, py` (`click_node`가 사용).
- uiautomation 미설치/실패 시 빈 목록 → 러너는 자동으로 스크린샷 캡처 경로로 전환.

### 3.4 앱 실행 (`apps.py`)

- 내장 앱: 설정(`ms-settings:`), 계산기, 메모장, 그림판, 탐색기, 제어판, 작업 관리자, 명령 프롬프트, PowerShell (한/영 이름).
- 시작 메뉴 `.lnk/.url/.appref-ms` 스캔 (ProgramData/APPDATA/USERPROFILE/PUBLIC) + 레지스트리 `App Paths` (HKLM/WOW6432Node/HKCU).
- 한글 별칭 브리지: 크롬→Chrome, 엣지→Edge, 카카오톡/카톡→KakaoTalk, 워드/엑셀/파워포인트, 브이에스코드/코드, 터미널, 노션, 슬랙, 디스코드, 줌, 스포티파이.
- 점수: 정확 일치 100, stem 90, 로마자 일치 85, prefix/contains 80/70/60/65, 토큰 일치 55, 자음 서브시퀀스 50 — aical `openApp` 점수 체계를 이식.
- 실행: `.lnk/.url`은 `os.startfile`, URI는 `os.startfile`, exe는 절대경로 또는 `shutil.which` 후 `subprocess.Popen`.

### 3.5 오버레이 (`overlay.py`)

- `_OverlayWindows`: Tk Toplevel 2개.
  - 잉크 캔버스: 가상 화면 전체, `bg=#010203`, `-transparentcolor #010203`, `WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE` → 클릭 통과.
  - HUD 카드: 우측 상단, 크림 배경(#FBF9F5), 톤 점(파랑/주황/호박/빨강), 상태 + 응답, `WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE` (불투명 유지).
  - 두 창 모두 `WDA_EXCLUDEFROMCAPTURE`로 스크린샷에서 제외.
- 입력 피드백: 탭/롱프레스 원형 펄스, 스와이프 라인 (120~1800ms 후 자동 제거).
- 잉크 팔레트/색·라벨 스타일은 aical `OverlayPalette.kt`에서 가져옴.
- 두 가지 호스트:
  - `PcOverlay`: 자체 스레드 + 자체 Tk 루트 (CLI/MCP). 종료 시 Tk 객체를 같은 스레드에서 정리하고 `gc.collect()`.
  - `InlinePcOverlay`: 컨트롤 패널의 기존 Tk 루트를 공유 (메인 스레드). 워커 스레드의 명령은 큐 → `root.after(25)` 펌프로 전달. 프로세스 내 Tk 인터프리터 1개만 유지.

### 3.6 세션 (`session.py`)

- `perform(action, ui_nodes)` → `ActionResult(kind, detail, ok)`.
- HUD 메시지: `show_working`, `show_reply`, `show_stop_reason`, `show_input`, `draw_mark`, `clear_ink`.
- `effects` 카운터: tap/long_press/swipe/scroll/type/key/open_app(성공)/click_node만 증가 (wait/draw/clear_ink/need_screen 제외).

---

## 4. MCP 서버 (`mcp_server.py`)

- 전송: stdio, JSON-RPC 2.0, 줄 단위 JSON. `Content-Length` 프레이밍도 읽기 지원. 응답은 항상 줄 단위 JSON. **stdout에는 MCP 메시지만, 로그는 stderr.**
- 지원 메서드: `initialize`, `notifications/initialized`(무응답), `ping`, `tools/list`, `tools/call`. 알 수 없는 메서드는 `-32601`.
- `initialize`: 클라이언트가 요청한 버전이 `{2024-11-05, 2025-03-26, 2025-06-18}`에 있으면 동일 버전, 아니면 `2025-06-18`.
- `capabilities`: `{"tools": {"listChanged": false}}`, `serverInfo`: `{name: "pc-agent", version}`.
- 도구 오류는 JSON-RPC 오류가 아니라 `result.isError = true` + JSON 텍스트(`{"ok": false, "error": ..., "status_code": ...}`).
- 도구:
  - `pc_agent_health`: 플래너/설정/화면/포그라운드/UIA 여부. `_safe_foreground`는 세션을 새로 만들지 않는다.
  - `pc_agent_capture`: `include_image`면 JPEG base64 이미지 콘텐츠 반환. `save_path`로 저장 가능.
  - `pc_agent_ui_nodes`: `dump_ui_nodes(hwnd, max_nodes)` (노드의 `px,py` 포함).
  - `pc_agent_apps`: `AppIndex.strings(limit)`.
  - `pc_agent_plan`: 화면/노드/앱을 자동 수집하거나 명시 입력 사용 → `StepRequest` 검증 → 플래너 호출.
  - `pc_agent_run_goal`: `PcAgentRunner` 단발 실행 (`wait_for_follow_ups=False`). `follow_ups`는 초기 추가 지시로 주입.
  - `pc_agent_act`: 최대 10개 액션 검증/실행. `click_node`용 `ui_nodes` 미지정 시 현재 UIA 덤프.
  - `pc_agent_stop`: 실행 중 러너 중지 + 잉크 제거.
- 단일 스레드 동기 처리. `pc_agent_run_goal` 실행 중에는 다른 요청을 처리하지 못한다(README 한계 참조).

---

## 5. aical 패리티 상수

| 상수 | 값 |
|---|---|
| 스크린샷 최대 변 | 768px |
| JPEG 품질 | 65 |
| step당 최대 액션 | 5 |
| 프롬프트에 포함하는 최근 history | 14 |
| type 최대 길이 | 600자 |
| wait | 80~5000ms |
| swipe duration | 120~1800ms |
| draw 포인트 최대 | 80개 |
| draw size | 1~64 |
| scroll amount | 0.1~1.0 |
| open_app 이름 최대 | 120자 |
| effort별 최대 스텝 | none/xlow 10 · low 14 · medium 20 · high 28 |
| 액션 전 대기 / 실패 후 대기 / open_app 후 대기 | 380ms / 180ms / 650ms |
| 화면 변경 대기 | 450ms |
| 프롬프트 history 줄 수 | 14 |

---

## 6. 파일 맵

```text
pc_agent/
  __init__.py, __main__.py, py.typed
  config.py             설정/환경변수/.env 로더, 공개 딕셔너리(키 제외)
  protocol.py           ScreenInfo, UiNode, HistoryEntry, StepRequest
  planner.py            PC_AGENT_SYSTEM_PROMPT, normalize_action/plan, DeepSeekPlanner, MockPlanner
  screen.py             Display, CapturedScreen, ScreenBackend (GDI→JPEG/PNG, fingerprint)
  win32.py              ctypes Win32 바인딩 (DPI, GDI, SendInput, 창, WDA, 오버레이 스타일)
  input_controls.py     InputController (click, long_press, drag, scroll, type_text, press_key)
  apps.py               AppEntry, AppIndex (스캔/점수/한글 별칭/실행)
  ui_nodes.py           UiNodeCandidate, dump_ui_nodes (UIA)
  overlay.py            InputVisual, _OverlayWindows, PcOverlay, InlinePcOverlay
  session.py            ActionResult, PcAgentSession
  runner.py             ActionStep, SessionProgress, SessionResult, PcAgentRunner, 빠른 경로
  control_ui.py         PcAgentControlApp, run_control_ui
  mcp_server.py         TOOLS, PcAgentMCPServer, serve_stdio, main
  cli.py                argparse CLI (health/capture/nodes/apps/run/ui/mcp)
tests/
  test_planner.py       정규화/재시도/HTTP 오류/환경 19개
  test_apps.py          매칭/별칭/스캔 9개
  test_runner.py        루프/트리/need_screen/stop/follow-up/헬퍼 13개
  test_mcp.py           프로토콜/도구/실제 캡처/stdio 9개
  test_windows_live.py  PC_AGENT_LIVE=1 라이브 테스트 4개
```

---

## 7. 공개 API 요약

```python
from pc_agent.config import Settings
from pc_agent.planner import build_planner
from pc_agent.session import PcAgentSession
from pc_agent.runner import PcAgentRunner

settings = Settings.from_env()
planner = build_planner(settings)                 # mock 모드면 MockPlanner
session = PcAgentSession(settings, show_hud=True) # HUD/잉크 오버레이 포함
runner = PcAgentRunner(session, planner, effort="low")
result = runner.run("메모장을 열어 오늘 할 일을 입력해줘")
print(result.outcome, result.summary, [s.to_dict() for s in result.steps])
session.close()
```

MCP 서버를 직접 임베드할 수도 있다:

```python
from pc_agent.mcp_server import PcAgentMCPServer, serve_stdio
from pc_agent.config import Settings

server = PcAgentMCPServer(Settings.from_env())
serve_stdio(server)
```
