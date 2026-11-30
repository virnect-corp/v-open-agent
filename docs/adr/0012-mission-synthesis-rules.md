# ADR-0012: 미션 종합 규칙 - 감시 상태를 묶는 결정론적 종합 감시

- Status: accepted (2026-11-30, 소유자 결정: A안, 감시별 `alert` 선택, 조건 재료는 MVP)
- Date: 2026-11-30
- Owners: Engine, Contract, Server, Android
- Related: OQ-13, ADR-0004(시나리오는 데이터), ADR-0010(미션: 여러 감시 -> 종합 -> 알림), SPEC §4, `docs/06-new-mission-guide.md`, TASK-52(구현)

## Context

미션은 여러 감시(시나리오)를 돌리지만, 지금 엔진은 시나리오마다 따로 상태를 정하고 따로 경고한다(SPEC §4.6, §4.7). 그래서 다음을 표현할 수 없다.

- 조합: "불꽃 `warning`이고 연기도 `candidate` 이상이면 '화재 의심'"
- 묶기: 불꽃과 연기가 함께 경고할 때 알림을 하나만 내기
- 지속 격상: 같은 위험이 일정 시간 넘게 이어지면 등급을 올리기

규칙은 결정론이어야 하고 근거를 추적할 수 있어야 한다(AGENTS 규칙 1, 2, 9, INV-01, INV-05, INV-06). LLM은 판정 경로에 넣지 않는다. LLM은 규칙 초안 작성(사람이 확인)과 느린 경로의 검토 의견에만 쓴다(`docs/06` 6.4절).

도메인마다 규칙 내용은 다르지만(화재와 크랙), 규칙을 쓰는 **재료(조건 종류)** 는 엔진이 한 번 제공하고 모든 미션이 같이 쓴다.

## Decision

### 1. 종합 감시(synthesis)를 엔진의 두 번째 층으로 둔다

미션 정의(PolicyProfile)에 `syntheses` 목록을 더한다. 종합 감시는 **관측을 직접 보지 않고 감시(시나리오)의 상태만 본다.** 그래서 모델을 다시 학습해도 종합 규칙은 그대로다(층 구분, `docs/06` 0절).

```yaml
scenarios:
  - id: fire_in_view        # 기존 감시(층 1)
    alert: false            # 새 필드: 이 감시는 경고를 직접 내지 않고 종합에만 쓴다(기본 true)
    ...
  - id: smoke_in_view
    alert: false
    ...
syntheses:
  - id: fire_suspected      # 층 2
    severity: attention
    warning_text: "화재로 의심되는 상황입니다. 주변을 확인하세요."
    when:                   # 규칙(아래 2절의 조건 재료로만 쓴다)
      all_of:
        - {scenario: fire_in_view, in: [warning]}
        - {scenario: smoke_in_view, in: [candidate, warning]}
    sustain_ms: 0           # 조건이 이만큼 이어져야 warning (지속 격상에 사용)
```

### 2. 조건 재료 (MVP)

| 재료 | 뜻 |
|---|---|
| `{scenario: S, in: [상태...]}` | 감시 S의 현재 상태가 목록에 있음 |
| `all_of: [...]` | 모두 참 |
| `any_of: [...]` | 하나라도 참 |
| `at_least: {n: N, of: [...]}` | N개 이상 참 |
| `sustain_ms` (종합 감시 속성) | 조건이 이 시간 이상 이어져야 경고 |

평가는 **3값 논리**다. 참조한 감시가 `unknown`이면 그 원소는 "모름"이다.
- `all_of`: 하나라도 거짓이면 거짓. 아니고 하나라도 모름이면 모름. 아니면 참
- `any_of`: 하나라도 참이면 참. 아니고 하나라도 모름이면 모름. 아니면 거짓
- `at_least`: 참이 N개 이상이면 참. (참 + 모름)이 N개 미만이면 거짓. 아니면 모름

모름을 거짓이나 참으로 바꾸지 않는다(규칙 3). 결과가 모름이면 종합 감시는 `unknown`이 된다.

### 3. 종합 감시의 상태 기계

종합 감시도 시나리오와 같은 상태(`clear`, `candidate`, `warning`, `resolved`, `unknown`)와 결정, 경고 형식을 쓴다. 그래서 서버, 저장, HUD(`presentation`), ACK는 그대로 쓴다.

| 현재 | 규칙 결과 | 다음 | reason |
|---|---|---|---|
| unknown 제외 | 모름 | unknown | `synthesis_input_unknown` |
| clear/resolved | 참 | candidate (`sustain_ms` 0이고 근거가 신선하면 바로 warning) | `synthesis_condition_met` |
| unknown | 참 | candidate (바로 warning 금지, INV-03) | `synthesis_condition_met` |
| candidate | 참이 `sustain_ms` 이상 | warning | `synthesis_sustained` |
| candidate/unknown | 거짓 | clear | `synthesis_condition_cleared` |
| warning | 거짓 | resolved | `synthesis_condition_cleared` |
| resolved | (다음 평가) | clear 또는 candidate | `episode_closed` / `synthesis_condition_met` |

- 감시 상태가 바뀐 같은 `step`/`tick` 호출 안에서, 감시 전이를 모두 적용한 **뒤에** 종합 감시를 평가한다. 출력 순서는 감시 결정 다음에 종합 결정이며, 미션에 정의된 순서를 따른다(INV-05).
- 종합 감시는 감시 상태가 이미 시간 확인(`confirm_frames`)을 거쳤으므로 별도의 프레임 카운터를 두지 않는다. 시간 조건은 `sustain_ms` 하나다.
- 종합 감시는 다른 종합 감시를 참조하지 않는다(MVP: 한 층만, 순환 없음).

### 4. 근거 (INV-01, INV-02 확장)

- 종합 `warning` 결정의 `evidence_ids`는 조건을 참으로 만든 감시들의 **가장 최근 met 프레임 관측 ID**를 합친 것이다. 엔진은 감시마다 마지막 met 근거를 기억한다.
- 그 근거가 하나라도 신선하지 않으면(`staleness_ms` 초과) 종합 감시는 `warning`이 되지 않는다(INV-02와 같은 기준).
- 종합 결정은 어떤 감시 결정에서 나왔는지 `source_risk_event_ids`(새 필드)로 남긴다. 설명 화면과 기록에서 "왜 울렸는지"를 감시 단위로 거슬러 올라갈 수 있다.

### 5. 알림 규칙

- 감시의 `alert: false`: 그 감시는 결정만 기록하고 경고(alert)를 보내지 않는다. 종합 감시가 대신 알린다.
- 기본값은 `alert: true`라 기존 미션(`fire_c1`, `indoor_research_v0`)은 그대로 동작한다.
- 판단 불가 안내(notice)는 지금처럼 감시 단위로 낸다(감시가 `candidate`/`warning`에서 `unknown`이 될 때). 종합 감시가 `unknown`이 되는 것만으로는 notice를 추가로 내지 않는다(중복 방지).

### 6. 검증 (게시 단계)

- 종합 감시가 참조하는 감시 ID가 미션에 있어야 한다.
- 상태 이름이 유효해야 한다.
- `alert: false`인 감시는 어떤 종합 감시에서든 참조되어야 한다(경고가 아무 데서도 나지 않는 감시 방지).
- 종합 감시 ID는 감시 ID와 겹치지 않는다.

## Alternatives

- **B. 알림 묶기만**: 엔진은 그대로 두고 서버 전송 단계에서 "높은 등급 경고가 있으면 낮은 것은 보내지 않음" 같은 묶기만 한다. 구현은 작지만 '화재 의심' 같은 새 의미를 만들 수 없고, 묶인 이유가 판정 기록에 남지 않는다.
- **C. 범용 규칙 언어(식 문자열, 스크립트)**: 표현력은 크지만 검증, 결정론, 근거 추적이 어려워진다. MVP는 위 재료만 두고, 필요한 재료가 생기면 엔진에 하나씩 추가한다.
- **D. LLM이 실시간으로 종합**: 결정론, 지연, 근거 추적, 입력 지시 주입 위험 때문에 판정 경로에서 제외한다(규칙 2, 6, 9).

## 범위 밖 (다음 결정)

- **공간 조건**(같은 위치 반복, 검출 영역 비율 등): 크랙에서 필요할 수 있다. 감시(시나리오) 층의 새 조건이라 이 ADR이 아니라 별도 엔진 Task로 다룬다(`docs/06` 6.5절).
- 종합 감시끼리의 참조(여러 층), 종합 감시 단위 판단 불가 안내

## Consequences

- 장점: 모델과 분리된 규칙 층이 생긴다. 기존 계약(결정, 경고, `presentation`, ACK)을 그대로 쓰므로 서버, Android, 시뮬 페이지 변경이 작다.
- 비용: 엔진 상태와 INV 테스트가 늘어난다. 계약에 `reason_code` 4개(`synthesis_condition_met`, `synthesis_sustained`, `synthesis_condition_cleared`, `synthesis_input_unknown`)와 결정의 `source_risk_event_ids`, 시나리오의 `alert`가 추가된다(SPEC §4, 계약 스냅샷, Android 모델).
- 되돌림: `syntheses`가 없는 미션은 지금과 똑같이 동작한다.

## Verification (구현 Task에서)

- 3값 논리 진리표 단위 테스트(`all_of`/`any_of`/`at_least` x 참/거짓/모름)
- 화재 예: 불꽃 warning + 연기 candidate -> 종합 warning, 경고 1건(감시 경고 0건)
- 감시 하나가 unknown -> 종합 unknown, 정상으로 바뀌지 않음
- `sustain_ms` 경계(직전/정확히)
- 근거가 오래되면 종합 warning 불가
- 같은 입력 -> 같은 결정 시퀀스(INV-05), 엔진 import 허용 목록(INV-06)
- `syntheses` 없는 기존 미션 회귀 테스트 전부 통과
