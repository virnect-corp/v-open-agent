# CLAUDE.md — Claude Code 작업 안내

공통 규칙은 `AGENTS.md`에 있다(Codex와 공용). 아래 import로 로드한다. **규칙은 `AGENTS.md`에서만 수정한다.** 이 파일에는 Claude Code 고유의 실행 방식만 적는다.

@AGENTS.md

---

## 1. 우선순위
사용자의 현재 지시 → `AGENTS.md` 규칙 → `docs/02-technical-specification.md` 및 `docs/03-collaboration-architecture.md` → 이 파일.
문서끼리 충돌하거나 명세에 없는 결정(라이브러리, 임계값, 필드)이 필요하면 **구현을 멈추고** 충돌 지점과 선택지를 제시한다.

## 2. 현재 상태
- Stage A(TASK-01~15A), Stage A+(TASK-24~26), Stage B(TASK-16~23, 27, 28), Stage B 게이트(MVP-1), Stage C0(TASK-29~32, ADR-0007, 로컬 CPU 실모델 검증) 완료. 첫 실제 시나리오는 화재(ADR-0008)이고 Stage C1의 TASK-33, 37, 38, 39가 끝났다: D-Fire로 학습한 `rtdetr-r18-dfire`(내부 개발용 가중치)로 화재 경고가 시뮬레이터 → 서버 → ACK 경로를 통과한다. 다음은 Stage C2(ADR-0009, ADR-0010, PLAN §4.3, TASK-40부터)다: 장치는 프레임만 HTTP로 올리고 서버가 추론한다. 제품은 미션을 수행하는 **에이전트**다(여러 감시 → 종합 → 알림, 용어는 ADR-0010 용어집). 사용자는 **미션**(여러 감시 규칙, 특화 모델, 임계값, HUD를 묶은 목적 단위)을 골라 쓰고, 관리자는 미션과 모델 배치를 API와 페이지로 관리한다. 동시 장치 세션은 3개다. 시뮬 페이지는 글래스 앱과 같은 API를 쓴다. TASK-35(장치 쪽 추론 웹)는 이것으로 대체했다. C1의 TASK-34, 36은 남아 있다. 학습은 개발 노트북 RTX 3070에서 `scripts/train.sh`로 한다. 실행 환경은 Docker(§4)이고 진행 상황은 `docs/04-implementation-plan.md`의 상태 열이 기준이다.
- 실제로 파일을 만들고 명령을 실행하기 전에는 "테스트가 통과한다"고 말하지 않는다.

## 3. 슬래시 명령
| 명령 | 동작 |
|---|---|
| `/task` | `docs/04-implementation-plan.md`에서 선행 Task가 끝난 첫 TODO를 골라 구현 |
| `/task TASK-07` | 지정한 Task 구현 (선행 Task가 미완료면 중단) |
| `/audit` | 읽기 전용 compliance audit (PLAN §5.3) |

## 4. 환경과 검증 (Docker)
- **빌드/검사/서빙은 모두 도커 컨테이너 안에서 한다.** 소스는 호스트 폴더를 `/workspace`로 공유(bind mount)하고, 편집은 호스트에서 한다.
- 의존성은 이미지 안의 `/opt/venv`에만 설치한다. 호스트에 패키지를 설치하지 않는다(호스트 `.venv`는 쓰지 않음).
- 명령:
  ```bash
  scripts/build.sh                            # 서버 개발 이미지 수동 빌드
  scripts/dev.sh                             # 전체 검사 = 컨테이너에서 scripts/check.sh
  scripts/dev.sh pytest -q apps/server/tests/contracts  # 임의 명령
  docker compose --profile server up server  # 서버 실행 (TASK-16 이후), http://127.0.0.1:8765
  VOA_DEFAULT_MISSION=fire_c1 docker compose --profile server-vision up server-vision  # 실모델 서버(CPU torch), 프레임 업로드 추론
  docker compose --profile server-cuda up server-cuda  # GPU 서버(CUDA torch, NVIDIA GPU PC 전용, TASK-50)
  scripts/ui-test.sh                         # 관리자/시뮬 페이지 로직 테스트 (node 컨테이너, 네트워크 없음)
  scripts/vision.sh pytest -q -m model apps/server/tests/contracts/test_rtdetr_provider.py  # Stage C0 실모델 (ADR-0007)
  scripts/extract-frames.sh <video> <name> [fps]   # 영상 -> apps/server/var/frames/<name> (Docker ffmpeg)
  scripts/vision.sh python -m voa.eval --frames apps/server/var/frames/<name> --fps 5  # C0 평가 보고서
  scripts/vision.sh python -m voa.eval --frames apps/server/var/frames/<name> --fps 3 --profile apps/server/config/profiles/fire_c1.yaml  # 화재(C1b)
  # 정답 구간 평가(TASK-34, ADR-0013): 위 명령에 --labels <voa.labels/1 JSON> [--video <원본>] [--target ID] [--grace-s N]
  # 시뮬레이터 화재: --model rtdetr-r18-dfire --score-floor 0.05 (Provider 하한이 profile min_score보다 높으면 근거가 버려짐)
  ```
- `dev` 서비스는 `network_mode: none`이다. 테스트는 네트워크 없이 통과해야 한다.
- 실모델 테스트는 `@pytest.mark.model`로 표시하고 기본 실행에서 제외한다.
- 실행하지 못한 검증은 `NOT TESTED` / `UNVERIFIED`로 보고한다.

## 5. Claude Code에서 특히 주의할 것
- `huggingface-cli download`, `hf download`, `wget`, 스크립트 안의 자동 `from_pretrained`를 쓰지 않는다(일부는 `.claude/settings.json`에서 차단).
- 엔진(`apps/server/src/voa/engine/`)에는 SaaS LLM이나 모델 호출을 넣지 않는다. INV-06 import 검사 테스트가 이를 강제한다.
- 테스트 fixture는 합성 JSON/JSONL만 쓴다. 음성/영상 파일은 만들거나 커밋하지 않는다.
- 커밋은 `AGENTS.md`의 Task 하나, commit 하나 규칙과 Lore 트레일러를 따른다. push는 사용자의 명시적 요청 없이 하지 않는다.

## 6. 서브에이전트
- 하나의 Task는 한 owner가 담당하고 여러 에이전트가 동시에 수정하지 않는다. 서로 독립적인 Task는 `docs/03-collaboration-architecture.md`의 Lane 소유권과 선행 순서에 따라 병렬 진행할 수 있다.
- `/audit`은 구현 결론에 고정되지 않은 독립 시각이 필요하므로 리뷰 에이전트에 맡겨도 된다.
