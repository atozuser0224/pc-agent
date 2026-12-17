# PC Agent

> **PulseRoute(aical) Phone Agent를 Windows PC로 그대로 옮긴 화면 제어 에이전트 + MCP 서버**
>
> 폰 화면을 보고 DeepSeek Vision으로 판단해 접근성 명령으로 조작하던 aical의 구현을,
> Windows PC의 **화면 캡처(GDI) + 마우스/키보드(SendInput) + UI Automation + HUD/잉크 오버레이**로
> 같은 프로토콜·같은 액션 스키마·같은 안전 규칙으로 구현했습니다. 추가로 **MCP stdio 서버**를 제공해
> Claude Code, Codex CLI 등 모든 MCP 지원 AI 에이전트가 이 PC를 관찰·조작할 수 있습니다.

[![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-0078D4?logo=windows&logoColor=white)](#)
[![MCP](https://img.shields.io/badge/MCP-stdio%20JSON--RPC%202.0-2563EB)](#mcp-서버)
[![License](https://img.shields.io/badge/license-MIT-16A34A)](LICENSE)

---

## 무엇을 옮겼나 (aical → PC Agent)

aical(PulseRoute)의 Phone Agent는 Android 화면에서 **① 스크린샷/UI 요소 목록 수집 → ② DeepSeek Vision 플래너 호출 → ③ 정규화된 JSON 액션 실행 → ④ HUD/잉크 표시 → ⑤ 완료 후 추가 지시 대기** 루프를 돌렸습니다. PC Agent는 이 구조를 그대로 Windows에 구현했습니다.

| aical Phone Agent (Android) | PC Agent (Windows) |
|---|---|
| `PhoneAgentAccessibilityService` 화면 캡처 + JPEG 65 / max 768 | `screen.py` GDI BitBlt 캡처 + Pillow JPEG 65 / max 768 |
| `dumpUiNodes()` 접근성 트리(최대 32개, 0~1000 정규화) | `ui_nodes.py` UI Automation 트리(최대 32개, 0~1000 정규화) |
| `perform` 접근성 제스처 / 텍스트 입력 / 키 | `input_controls.py` SendInput 마우스·드래그·휠·유니코드 타이핑·키 |
| `installedApps()` + `openApp()` 한글 로마자 매칭 | `apps.py` 시작 메뉴·레지스트리 App Paths + 한글 로마자/별칭 매칭 |
| `SkydiveInkOverlay` + `FreefallHudOverlay` | `overlay.py` 클릭스루 잉크 캔버스 + 크림색 HUD 카드 + 입력 피드백 |
| `PhoneAgentRunner.kt` 루프/effort별 최대 단계/빠른 경로/follow-up | `runner.py` 동일 흐름·동일 상수·동일 메시지 |
| `backend/phone_agent.py` DeepSeek 시스템 프롬프트/정규화/재시도 | `planner.py` 프롬프트·스키마·재시도·오류 매핑 그대로 이식 |
| `PhoneAgentModels` 요청/플랜 JSON 스키마 | `protocol.py` 동일 필드명·동일 제한 |
| `PhoneAgentActivity` + HUD로 목표/추가지시/중지 | `control_ui.py` Tkinter 컨트롤 패널 (`pc-agent ui`) |
| — (Android 앱 내부) | **`mcp_server.py` MCP stdio 서버 (8개 도구)** ← 새 통합 지점 |

### 지원 액션 (aical과 동일한 스키마)

좌표는 **0~1000 정규화 정수**입니다. `(0,0)=가상 데스크톱 왼쪽 위`, `(1000,1000)=오른쪽 아래`.

| 액션 | 인자 | PC 동작 |
|---|---|---|
| `tap` | `x, y` | 해당 좌표로 마우스 이동 후 클릭 (50ms) |
| `long_press` | `x, y` | 1초간 마우스 버튼 누름 |
| `swipe` | `x1,y1,x2,y2,duration_ms` | 마우스 드래그 (120~1800ms) |
| `scroll` | `x,y,direction,amount` | 해당 위치에서 휠 스크롤 (`down`/`up`, 0.1~1.0) |
| `type` | `text, clear` | SendInput 유니코드 입력(한글 지원), `clear=true`면 Ctrl+A→Backspace |
| `key` | `enter\|back\|home\|delete\|tab` | Enter / Esc / Win(시작 메뉴) / Backspace / Tab |
| `open_app` | `app` | 시작 메뉴·레지스트리·내장 별칭으로 앱 찾아 실행 |
| `click_node` | `node_id` | UI 요소 목록에서 해당 요소의 실제 픽셀 중앙 클릭 |
| `need_screen` | — | 다음 단계에서 UI 목록 대신 스크린샷 캡처 강제 |
| `wait` | `ms` | 80~5000ms 대기 |
| `draw` | `points, label, color, size` | 화면 위 클릭스루 잉크/라벨 표시 (aical 팔레트) |
| `clear_ink` | — | 이전 잉크/라벨 제거 |

플랜 응답 스키마도 동일합니다:

```json
{
  "thought": "짧은 판단 근거",
  "status": "HUD에 표시할 20자 이내 한국어 진행 상태",
  "reply": "사용자에게 보여줄 한국어 메시지",
  "done": false,
  "actions": [{"type": "click_node", "node_id": 0}, {"type": "type", "text": "우유 사기"}, {"type": "key", "key": "enter"}]
}
```

---

## 아키텍처

```text
                ┌──────────────────────────────────────────────────────────────────┐
                │                     AI Agent (MCP client)                        │
                │          Claude Code · Codex CLI · Cursor · 기타 MCP 클라이언트  │
                └───────────────────────────┬──────────────────────────────────────┘
                                            │ MCP stdio (JSON-RPC 2.0)
┌───────────────────────────────────────────▼──────────────────────────────────────┐
│                              pc-agent (MCP stdio server)                         │
│  tools: pc_agent_health · capture · ui_nodes · apps · plan · run_goal · act · stop │
└──────┬────────────────────────────┬─────────────────────────────┬────────────────┘
       │                            │                             │
┌──────▼──────────┐      ┌──────────▼──────────┐       ┌──────────▼──────────────┐
│ planner.py      │      │ session.py          │       │ overlay.py              │
│ DeepSeek Vision │◄────►│ capture / perform   │──────►│ HUD 카드 + 클릭스루 잉크 │
│ 프롬프트·정규화 │      │ UI nodes / apps     │       │ 입력 피드백 (캡처 제외)  │
│ 재시도·오류매핑 │      └──┬────────┬─────────┬─┘       └─────────────────────────┘
└──────▲──────────┘         │        │         │
       │              ┌─────▼──┐ ┌───▼────┐ ┌──▼───────┐
       │              │screen  │ │input   │ │ui_nodes  │
       │              │GDI/JPEG│ │SendInput│ │UIA       │
       │              └────────┘ └────────┘ └──────────┘
       │
┌──────┴───────────────────────────────────────────────────────────────────────────┐
│ runner.py  observe → plan → execute → (need_screen / done / follow-up)          │
│ effort별 최대 단계(10/10/14/20/28) · 빠른 앱열기/내비 · history · HUD 진행     │
└──────────────────────────────────────────────────────────────────────────────────┘
          ▲                                          ▲
   ┌──────┴────────┐                       ┌─────────┴─────────┐
   │ control_ui.py │                       │ cli.py            │
   │ pc-agent ui   │                       │ pc-agent run/...  │
   └───────────────┘                       └───────────────────┘
```

상세 프로토콜·구현 파일 맵은 [`docs/architecture.md`](docs/architecture.md) 참고.

---

## 설치

요구사항: **Windows 10/11**, **Python 3.11+**, 인터랙티브 데스크톱 세션.

```powershell
git clone https://github.com/atozuser0224/pc-agent.git
cd pc-agent
python -m pip install -e .
```

의존성: `httpx`, `pillow`, `uiautomation`(Windows 전용).

```powershell
Copy-Item .env.example .env
# .env 에 DEEPSEEK_API_KEY 또는 OPEN_GATEWAY_API_KEY 입력
pc-agent health
```

`pc-agent health` 출력 예:

```json
{
  "version": "0.1.0",
  "planner": {"ok": true, "provider": "deepseek", "model": "deepseek/deepseek-v4.1-flash-eco", "configured": true},
  "settings": {"agent_mode": "auto", "hud": true, "max_side": 768},
  "uia_available": true,
  "display": {"origin_x": 0, "origin_y": 0, "screen_width": 1920, "screen_height": 1080}
}
```

> API 키 없이도 `--mock` 또는 `AGENT_MODE=mock`으로 UI/MCP/액션 배관을 테스트할 수 있습니다.

---

## 사용법

### 1) 컨트롤 패널 (Phone Agent 화면에 해당)

```powershell
pc-agent ui
# 또는 첫 목표를 미리 채워 실행
pc-agent ui "메모장을 열어 오늘 할 일을 입력해줘"
```

- 목표 입력 → **시작**: 이전에 활성화했던 외부 창으로 포커스를 돌려준 뒤 에이전트가 그 화면을 봅니다.
- 완료 후에도 세션이 살아 있어 **추가 지시**를 계속 보낼 수 있습니다 (aical의 follow-up과 동일).
- **중지** 버튼은 즉시 실행을 취소합니다. **강도**는 `none/xlow/low/medium/high`로 단계 상한(10/10/14/20/28)을 정합니다.
- 화면 우측 상단 HUD에 진행 상태와 응답이 표시되고, 에이전트가 `draw`를 반환하면 화면에 잉크/라벨이 그려집니다.

### 2) CLI

```powershell
# 한 번 목표 실행 (진행 로그는 stderr, 결과 JSON은 stdout)
pc-agent run "계산기를 열어 12 곱하기 8을 계산해줘"

# 완료 후 stdin으로 추가 지시를 계속 받기 (/stop 으로 종료)
pc-agent run "메모장을 열어줘" --interactive

# HUD 없이, mock 플래너로
pc-agent run "테스트" --mock --no-hud

# 화면 캡처 / UI 요소 / 앱 목록
pc-agent capture --out shot.png
pc-agent capture --out shot.jpg --ui-nodes
pc-agent nodes --max 20
pc-agent apps --lines --limit 40
```

### 3) MCP 서버 (AI 에이전트와 연동)

```powershell
pc-agent mcp
# 또는
python -m pc_agent mcp
```

오프라인 테스트: `python -m pc_agent mcp --mock --no-hud`

**Claude Code** — 프로젝트 루트 `.mcp.json` (또는 `claude mcp add`):

```json
{
  "mcpServers": {
    "pc-agent": {
      "command": "pc-agent",
      "args": ["mcp"],
      "env": {
        "DEEPSEEK_API_KEY": "YOUR_KEY",
        "AGENT_MODE": "auto",
        "PC_AGENT_HUD": "1"
      }
    }
  }
}
```

**Codex CLI**:

```powershell
codex mcp add pc-agent -- pc-agent mcp
```

(키는 셸 환경변수 또는 `.env`에 설정. `mcp.json.example` 참고.)

#### MCP 도구

| 도구 | 설명 | 주요 인자 |
|---|---|---|
| `pc_agent_health` | 플래너 설정/모드, 가상 화면 크기, 포그라운드 앱, UIA 사용 가능 여부. 키는 절대 반환하지 않음 | — |
| `pc_agent_capture` | 가상 데스크톱 캡처 JPEG를 **이미지 콘텐츠**로 반환 + 좌표 매핑 메타. 옵션: UI 노드/앱 목록, 파일 저장 | `include_image`, `include_ui_nodes`, `include_apps`, `max_side`, `save_path` |
| `pc_agent_ui_nodes` | 포그라운드 창 UI Automation 노드 목록 (정규화 좌표 + 픽셀 중심 + 클릭/입력/스크롤 플래그) | `max_nodes` |
| `pc_agent_apps` | 설치된 앱 `이름|실행대상` 목록 | `limit` |
| `pc_agent_plan` | aical 호환 요청 스키마로 **DeepSeek Vision 플래너 1스텝** 호출. 기본으로 화면 캡처·UI 노드·앱 목록을 자동 수집 | `goal`, `step`, `max_steps`, `effort`, `screen`, `history`, `follow_ups`, `previous_reply`, `ui_nodes`, `installed_apps`, `foreground_app`, `include_*` |
| `pc_agent_run_goal` | **관찰→계획→실행 루프 전체** 실행 (HUD 표시). 완료/실패/최대 단계까지 반환 | `goal`, `effort`, `max_steps`, `follow_ups` |
| `pc_agent_act` | aical 액션 목록을 **직접 실행** (에이전트가 자체 계획을 세울 때). `click_node`는 UIA 목록을 자동 사용하거나 `ui_nodes`로 지정 | `actions`, `ui_nodes` |
| `pc_agent_stop` | 실행 중인 목표 취소 + 잉크 지우기 | `clear_ink` |

MCP 응답은 `content: [{type:"text", text:<JSON>}, {type:"image", ...}]` 형태이며, 실패 시 `isError: true`와 JSON 오류를 반환합니다.

AI 에이전트에게 이렇게 쓰라고 안내할 수 있습니다:

> "PC Agent MCP로 지금 화면을 캡처해서 뭐가 열려 있는지 알려주고, 메모장을 열어 '장보기 목록'을 적어줘. 민감한 화면(비밀번호·결제)은 내 확인을 받아."

---

## 안전 모델

aical의 시스템 프롬프트 안전 규칙을 그대로 옮겼습니다:

- **비밀번호, OTP, 결제, 송금, 계정 삭제, 권한 허용, 보안 설정 변경은 절대 자동 실행하지 않는다.** 모델은 `done=true`와 `reply`로 사용자 확인을 요청한다.
- 감지가 애매하면 실제로 보이는 요소만 클릭하고, 불확실하면 `need_screen`으로 스크린샷을 재요청한다.
- MCP 서버 `instructions`에도 동일한 안전 문구를 명시해 호출 에이전트가 알도록 한다.

추가로 PC 구현에서 제공하는 가드:

- **HUD/잉크 캡처 제외**: `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`로 오버레이가 모델 스크린샷에 포함되지 않음 (검증 완료).
- **Electron/보안 화면**: DRM·UWP 보안 화면은 캡처가 검게 나올 수 있음 → 플래너가 UI 노드/이미지 부족으로 실패를 보고.
- **UAC/관리자 권한 창**: 낮은 무결성 프로세스는 높은 무결성 창에 SendInput이 차단됩니다. 필요 시 PC Agent를 관리자 권한으로 실행.
- **긴급 중지**: 컨트롤 패널의 **중지**, CLI `Ctrl+C`, MCP `pc_agent_stop`.
- **API 키 보호**: 로그/헬스 출력에 키를 절대 출력하지 않으며 `.env`는 `.gitignore`에 포함.

> ⚠️ PC Agent는 실제 마우스·키보드를 움직입니다. 실행 중에는 다른 입력을 하지 말고, 테스트 중에는 중요한 문서/결제 화면을 닫아두세요. 자동화 책임은 실행자에게 있습니다.

---

## 환경 변수

| 변수 | 기본값 | 설명 |
|---|---|---|
| `DEEPSEEK_API_KEY` | — | DeepSeek API 키 |
| `OPEN_GATEWAY_API_KEY` | — | OpenGateway 키. 있으면 우선 사용 |
| `DEEPSEEK_BASE_URL` | 키 종류에 따라 상이 | OpenAI 호환 `/chat/completions` 베이스 URL |
| `DEEPSEEK_MODEL` | 위 참고 | 비전 지원 모델명 |
| `AGENT_MODE` | `auto` | `auto \| live \| mock` (`mock`은 오프라인 고정 플랜) |
| `PC_AGENT_EFFORT` | `low` | `none \| xlow \| low \| medium \| high` |
| `PC_AGENT_HUD` | `1` | HUD/잉크 오버레이 표시 여부 |
| `PC_AGENT_MAX_SIDE` | `768` | 모델에 보내는 스크린샷 최대 변 길이 (aical과 동일) |

`.env`는 현재 작업 디렉터리와 `~/.pc-agent/.env`에서 읽으며, 이미 설정된 환경 변수를 덮어쓰지 않습니다.

---

## 테스트

```powershell
# 단위·프로토콜 테스트 50개 (MCP stdio 서브프로세스 왕복 포함)
python -m unittest discover -s tests -v

# 실제 Windows 데스크톱 테스트 (실제 캡처/클릭/타이핑/오버레이/컨트롤 패널)
$env:PC_AGENT_LIVE = "1"
python -m unittest discover -s tests -p "test_windows_live.py" -v
```

릴리스 전 실제 검증 결과 (2026-12-17, Windows 11 26100, Python 3.14):

- 단위·프로토콜 테스트 **50 passed** (플래너 정규화/재시도/HTTP 오류 매핑, 앱 매칭, 러너 루프/need_screen/follow-up/stop, MCP 8개 도구 + stdio 서브프로세스)
- 라이브 테스트 **4 passed**: 실제 GDI 캡처 + UIA 노드, 실제 Tkinter 앱에 **실제 마우스 클릭·한글 유니코드 타이핑** 후 상태 확인, 오버레이 HUD/잉크 표시 및 정상 종료, 컨트롤 패널 mock 세션
- 실제 OpenGateway DeepSeek Vision 호출 1회 성공: 캡처 이미지 전송 → 3.09초 후 `{"done": true, "actions": [], "reply": "..."}` 파싱 (액션은 실행하지 않음)
- 오버레이 HUD/잉크 렌더링과 캡처 제외(`WDA_EXCLUDEFROMCAPTURE`) 시각 검증

---

## 알려진 한계

- **Windows 전용** (UI Automation, SendInput, GDI, Tk 색상키 투명창). macOS/Linux 미지원.
- **음성 입력/실시간 대화 없음**: aical의 Freefall 계열 라이브 마이크 기능은 포함하지 않았고, Phone Agent의 텍스트 목표/추가 지시 루프를 옮겼습니다.
- **UI Automation 커버리지**: WinUI/UWP/Chromium/Electron은 풍부한 노드를 제공하지만, 일부 구형 Win32/Tk 앱은 컨트롤 노드가 제한적입니다(이 경우 스크린샷 좌표 기반 `tap` 사용).
- **다중 모니터**: 가상 데스크톱 전체를 하나의 화면으로 취급합니다. 특정 모니터만 지정하는 옵션은 없습니다.
- **속도**: 한 스텝 = 캡처(+필요 시 UIA) + API 왕복 + 실행. 실시간 스트리밍 VLM은 아니며, aical Phone Agent와 동일한 요청/응답 스텝 방식입니다.
- **동시 실행**: 실제 마우스/키보드를 공유하므로 한 번에 하나의 PC Agent 세션만 실행하세요.
- **MCP 호출 중 중지**: `pc_agent_run_goal`은 동기 실행이라 도구 호출이 끝날 때까지 다른 MCP 요청(`pc_agent_stop`)을 처리할 수 없습니다. 중지가 필요하면 컨트롤 패널(`pc-agent ui`)이나 **Ctrl+C**(서버 종료)를 사용하거나 `max_steps`를 작게 지정하세요.

---

## 프로젝트 구조

```text
pc_agent/
  config.py          # .env/환경 변수 (aical과 동일한 키 이름)
  protocol.py        # 요청/응답 스키마 (PhoneAgentStepRequest 호환)
  planner.py         # DeepSeek Vision 시스템 프롬프트·정규화·재시도·HTTP 매핑
  screen.py          # GDI 가상 데스크톱 캡처, JPEG 65/768, 화면 매핑, 변경 감지
  win32.py           # ctypes Win32 (GDI, SendInput, DPI, 창, WDA)
  input_controls.py  # 클릭/롱프레스/드래그/휠/유니코드 타이핑/키
  apps.py            # 시작 메뉴·레지스트리 App Paths + 한글 별칭 매칭/실행
  ui_nodes.py        # UI Automation 노드 덤프 (최대 32개, 0~1000 정규화)
  overlay.py         # HUD + 잉크 + 입력 피드백 (스레드형 / 인라인형)
  session.py         # 액션 실행, HUD/잉크, 포그라운드/화면 변경 대기
  runner.py          # observe→plan→act 루프 + 빠른 경로 + follow-up + stop
  control_ui.py      # Tkinter 컨트롤 패널
  mcp_server.py      # MCP stdio 서버 + 8개 도구
  cli.py             # pc-agent CLI
tests/
  test_planner.py    # 정규화/재시도/오류 매핑/환경
  test_apps.py       # 한글 로마자 매칭/별칭
  test_runner.py     # 의사 세션으로 루프/트리 전용/need_screen/stop/follow-up
  test_mcp.py        # MCP 프로토콜/도구/stdio 서브프로세스/실제 캡처
  test_windows_live.py  # PC_AGENT_LIVE=1일 때만 실행되는 라이브 테스트
docs/architecture.md # 상세 프로토콜/파일 맵/패리티
```

## 라이선스

[MIT](LICENSE)
