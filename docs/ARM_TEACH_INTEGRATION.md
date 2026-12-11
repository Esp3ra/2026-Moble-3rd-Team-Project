# 티칭 경로와 주문 조립 통합

갱신: 2026-12-05. 현장에서 저장·시험한 관절 시퀀스를 주문 실행에 연결한다. 최초 통합은 [PR #47](https://github.com/Esp3ra/2026-Moble-3rd-Team-Project/pull/47)에 포함됐으며, 주문별 전체 경로 생성도 지원한다. [팀 계약](TEAM.md), [기존 공정](HARDWARE_WORKFLOW.md), [장치 사용법](../devices/mycobot_pi/README.md)을 함께 참고한다.

## 실행 방식과 완료 의미

`cam2_cartesian_v1`는 기존 기본 방식이다. CAM2 장착 좌표 갱신, GRIP_CENTER 프레임, 각 부품의 영상 증거와 기존 완료 이벤트를 유지한다.

새 `taught_joint_v1`는 고정 배치에서 저장한 J1~J6를 재생한다. BASE/FLANGE (`reference_frame=0`, `end_type=0`, `fresh_mode=0`)와 현장 `TeachController`를 사용한다. 저장 좌표는 차이 기록용이다. 이동 목표 오차로 경로를 다시 계산하거나 다른 실행 방식으로 자동 전환하지 않는다. 보호 오류, 응답 실패, 전체 실행 기한, 사용자 정지, 집게 동작 중 관절 변화 감시는 유지한다. 생산 시작·종료의 공통 대기 관절 범위는 별도로 확인한다.

사용자가 2026-12-03에 현장 프로그램을 프로젝트 기준으로 지정했고, 2026-12-05에 프로젝트 통합을 요청했다. 아래 확장은 그 요청 범위의 **서버–ARM 내부 계약**이다. 공개 고객 주문 필드, WPF DTO, DB 스키마, LINE·AGV 명령은 변경하지 않는다. 기준 브랜치 병합이나 장치 운영 적용 완료를 의미하지 않는다.

| 항목 | 티칭 방식 |
| --- | --- |
| ARM capability | `TAUGHT_JOINT_V1` |
| `ASSEMBLE.params` | `execution_mode`, `route_id`, `route_sha256`, `spec`, `part_order` |
| 실행 순서 | `BODY`, `HEAD`, `LEFT`, `RIGHT` 고정 |
| 새 완료 이벤트 | `ARM_TAUGHT_SEQUENCE_COMPLETED` |
| 이벤트 증거 | 동일 route ID·해시, 위 완료 순서, `standby_verified=true`, `controller_execution_completed=true`, `physical_assembly_verified=false` |
| 다음 공정 | 팔레트 정지 상태의 기존 최종 검사. 같은 회차 PASS 저장 후에만 IR2 이동 |

명령 응답 완료는 실제 부품 부착 증거가 아니다. 기존 `ARM_STANDBY_AFTER_ASSEMBLY.assembly_steps_verified=true`로 바꾸어 보내지 않는다. 새로운 이벤트도 제품 합격으로 간주하지 않는다. `standby_verified`는 공통 대기 관절 범위 확인이고, 빈 집게 범위는 엔코더 읽힘 확인이다.

## 연결된 코드

- `factory_v1/arm_execution.py`: 실행 방식, 허용 부품·정확한 주문 조합, 경로 ID·해시 검사.
- `factory_v1/engine.py`: 티칭 모드에서 IR1 정차·QR/주문 배정 후 BODY 포함 명령 발행. 초기 CAM2 좌표나 장착 갱신 대기점을 만들지 않고 QR와 최종 검사는 유지.
- `devices/mycobot_pi/taught_profile.py`: 티칭 파일을 해시 고정 운영 묶음으로 내보내기·검증. SDK 연결 없음.
- `taught_catalog.py`: 등록된 몸통·머리·좌우 팔 경로에서 18개 주문 경로와 매핑을 오프라인 생성. 지정한 기존 전체 경로는 원문 보존.
- `taught_driver.py`: `TeachController` 관절·집게 실행 공유. 생산 서비스 메인 스레드 하나만 UART 소유, HTTP·이벤트 전달은 별도 스레드.
- `adapter.py`: 기존 command/cycle/boot ID, SQLite journal, 재전송 중복 방지, 재시작 UNKNOWN, 실패 후 현장 대조 공유.
- `__main__.py --check`: 운영 승인·해시·배치·유효기간·인계 설정을 장치 연결 없이 검사.
- `scripts/package_arm.py`: 새 모듈과 예시만 소스 ZIP에 포함. 개인 자세·키·로그·DB 제외.

## 주문 매핑과 전체 경로 보존

| 주문 값 | 부품별 티칭 역할 |
| --- | --- |
| 몸통 (주문 필드 없음) | `BODY` |
| H1 / H2 | `HEAD1` / `HEAD2` |
| L1 / L2 / L3 | `ARM1_L` / `ARM2_L` / `ARM3_L` |
| R1 / R2 / R3 | `ARM1_R` / `ARM2_R` / `ARM3_R` |

머리 2종 × 왼팔 3종 × 오른팔 3종 = 18개 조합을 표현한다. 같은 번호의 좌우 팔은 같은 종류지만 **실물 두 개**가 필요하고 각각 다른 장착 경로를 쓴다. 공용 공급 칸의 다음 부품 공급도 현장에서 검증해야 한다.

생산에서는 **전체 시퀀스 ID를 정확한 주문 사양 하나에 매핑**한다. GUI의 마지막 선택을 주문 기본값으로 읽지 않는다. `taught_catalog`가 몸통 → 주문 머리 → 주문 왼팔 → 주문 오른팔의 기존 경로를 미리 연결하고, 서버는 주문 사양에 해당하는 경로를 자동 선택한다. 실행 중 새로운 경유점이나 보정 좌표를 생성하지 않는다.

기존 전체 경로는 주문과 ID를 `--overrides`에 명시하면 그대로 쓴다. 현재 부품별 경로는 연결 시 46단계이고 시험한 전체 경로 두 개는 41단계이며 일부 속도도 다르므로, 단계 삭제·속도 통일·이름 추측으로 대체하지 않는다. 나머지 조합도 각 부품 경로의 순서·속도·집게 명령·읽힘 범위를 원문 그대로 연결한다. 각 부품 경로가 동일 공통 대기에서 시작·종료하고 마지막 집게 명령이 열린 범위인지 검사한다. 생성은 경로 연결의 구조 검증이며 18개 실물 조합의 합격을 뜻하지 않는다.

등록 화면은 표시명이 아닌 고유 시퀀스 ID를 선택·보존한다. 사용자 정의 ID도 `part`/`side` 메타데이터에 따라 머리·왼팔·오른팔 선택에 표시한다. 파일을 연 뒤 다른 창이나 외부 편집기가 내용을 바꾸면 저장과 실행을 거절한다. 다시 열거나 다른 이름으로 저장해 변경을 대조하며, 실패한 저장은 현재 파일 경로와 메모리 자세를 바꾸지 않는다.

## 비공개 운영 묶음 준비

ARM 소스 ZIP을 푼 디렉터리에서 내보낸다. 아래는 예시이며 실제 자세 파일은 저장소 밖에 둔다.

18개 조합을 만들 때 먼저 실제로 시험한 전체 경로를 보존할 목록을 준비한다. 이 파일은 예시이며 실제 시퀀스 ID를 확인해 작성한다. `spec`은 아래 세 키를 모두 포함한다.

```json
[
  {"spec":{"target_head_id":"H1","target_arm_l_id":"L1","target_arm_r_id":"R1"},"sequence_id":"FULL_BODY_HEAD1_ARM1"},
  {"spec":{"target_head_id":"H2","target_arm_l_id":"L2","target_arm_r_id":"R3"},"sequence_id":"FULL_BODY_HEAD2_ARM2L_ARM3R"}
]
```

```sh
python -m devices.mycobot_pi.taught_catalog \
  --program /private/assembly-teach.json \
  --overrides /private/tested-full-routes.json \
  --output-dir /private/orders-v1

python -m devices.mycobot_pi.taught_profile \
  --program /private/orders-v1/composed-program.json \
  --orders /private/orders-v1/order-map.json \
  --route-id station-a-orders-v1 --layout-id station-a-v1 \
  --teach-state /private/teach/events.state.json \
  --output /private/orders-v1/route-candidate.json
```

`--output-dir`는 아직 없는 폴더여야 한다. 원본 파일을 수정하지 않고 `composed-program.json`, `order-map.json`, `report.json`을 생성한다. 보고서는 원본 바이트 SHA-256, 역할 선택, 조합별 기존 경로/생성 구분과 경로 해시를 담는다. `part`/`side` 메타데이터가 역할마다 유일하면 ID가 달라도 자동 선택한다. 동일 역할 후보가 여럿이면 `--roles /private/role-map.json`으로 `B`, `H1`, `H2`, `L1`~`L3`, `R1`~`R3` 중 필요한 역할의 시퀀스 ID를 명시한다. 예: `{"B":"BODY","H1":"MY_GREEN_HEAD"}`. 모호한 역할이나 기존 생성 ID 충돌은 거절한다.

한 조합만 내보내는 기존 명령도 유지한다. `--orders`와 단일 조합 옵션은 함께 사용할 수 없다.

```sh
python -m devices.mycobot_pi.taught_profile \
  --program /private/assembly-teach.json \
  --sequence FULL_BODY_HEAD2_ARM2L_ARM3R \
  --head H2 --left L2 --right R3 \
  --route-id station-a-h2-l2-r3-v1 --layout-id station-a-v1 \
  --teach-state /private/teach/events.state.json \
  --output /private/route-candidate.json
```

기본 출력은 `approved=false` 후보이며 실행이 거절된다. 최종 경로와 공급·장착·대기 연결을 실제 검증한 뒤 `--approved-by`, `--valid-until` (시간대 포함 ISO 시각), `--evidence` (해당 시험 기록 참조)를 지정해 **새 파일**로 내보낸다. 기존 파일은 덮어쓰지 않는다. 승인 정보도 해시에 포함되므로 승인본 출력의 서버 설정을 함께 사용한다.

원본 SHA-256과 프로그램 스냅샷을 보존한다. 조합 생성 시 최초 티칭 원본의 해시는 `report.json`, 운영 묶음 입력인 `composed-program.json`의 해시는 묶음 `source_sha256`에 기록된다. `route_sha256`은 이 필드를 제외한 운영 묶음의 canonical JSON SHA-256이다. 실행 도중 원본을 편집해도 접수 경로가 바뀌지 않는다. 승인 만료, 내용 변경, 모의 파일, 다른 프레임, 경로 누락, 공통 대기 시작/끝 불일치는 거절한다. 마지막 집게 명령과 읽힘 범위도 승인한 열린 상태에 들어가야 한다.

ARM 비공개 설정에는 기존 인증·포트 설정과 함께 다음 값을 넣는다.

```json
{
  "execution_mode": "taught_joint_v1",
  "profile_path": "approved-taught-route.json"
}
```

서버 비공개 `factory-v1.json`에는 export 출력의 `arm` 객체를 넣는다. 아래 해시는 예시이므로 복사해 운영하지 않는다.

```json
{
  "arm": {
    "execution_mode": "taught_joint_v1",
    "taught_route_id": "station-a-h2-l2-r3-v1",
    "taught_route_sha256": "REPLACE_WITH_EXPORTED_APPROVED_BUNDLE_SHA256",
    "enabled_parts": ["H2", "L2", "R3"],
    "allowed_specs": [
      {"target_head_id": "H2", "target_arm_l_id": "L2", "target_arm_r_id": "R3"}
    ]
  }
}
```

서버와 ARM 양쪽에서 같은 조합·route ID·해시를 검사한다. 미승인 주문은 자동공정 시작 전에 막는다. 티칭 방식은 위치 계산용 cam2와 기존 파지 관측용 cam4를 필수로 요구하지 않는다. cam1 QR와 설정된 최종 검사 카메라는 계속 필요하다.

위 JSON은 한 조합 예시다. 18개 목록으로 내보내면 CLI 출력의 `arm.allowed_specs`에는 18개 모두, `enabled_parts`에는 H1·H2·L1~L3·R1~R3가 들어간다. 이 출력의 `arm` 객체로 서버 설정의 `arm`만 교체하고 기존 장치 주소·인증키·LINE·검사 설정은 보존한다. 승인 정보를 바꾸면 해시도 달라지므로 승인본을 다시 내보낸 출력으로 서버와 ARM을 함께 맞춘다. 티칭 파일 수정 후에도 같은 생성·검토·승인·내보내기 절차로 새 버전을 만든다.

한 주문을 마친 뒤 다음 대기 주문의 경로가 미승인이면 자동 시작을 끄고 `READY`를 유지하며 `ORDER_ROUTE_UNAVAILABLE` 이력을 남긴다. 아직 팔레트·회차·장치 명령을 만들지 않은 거절을 물리 복구 상태로 처리하지 않는다. 해당 주문 취소 또는 검증된 경로 설정 적용 후 명시적으로 다시 시작한다.

## 티칭에서 생산으로 인계

1. 시퀀스를 끝내고 집게를 비운 공통 대기 자세에서 정지한다. 티칭 창 연결을 종료해 UART를 해제한다.
2. 승인본과 서버 설정을 준비하고 `python -m devices.mycobot_pi --config /private/arm.json --check`를 실행한다.
3. 서비스는 티칭 상태 파일의 `needs_hold=false`, `active=false`, 실제 고정·정지·오류·프레임·대기 관절과 열린 집게 읽힘을 확인한다. 정상 GUI 종료도 `blocked=true`를 남길 수 있으므로 이를 기록하되 생산 journal의 미완료/복구 상태는 별도로 검사한다.
4. 다른 프로세스가 UART를 소유하면 거절한다. 포트를 빼앗거나 자동 관절 해제·고정·원점 이동을 하지 않는다.
5. 승인 조합으로 주문→IR1→티칭 조립→정지 최종 검사→PASS 저장→IR2 전체를 현장 검증한다.

실행 중 PAUSE는 정지·대기열 정리 확인 후 정지 이벤트를 남기고, 진행 중 조립은 UNKNOWN/현장 대조 상태로 끝낸다. 중간 동작은 자동 재전송하지 않는다. 공통 대기 중 정지·재개는 지원한다. 재시작·통신 단절에도 임의 재생하지 않으며 새 command ID로 같은 cycle을 다시 실행할 수 없다.

티칭 시뮬레이터도 실행 중 PAUSE를 `UNKNOWN`/장비 `FAULT`로 끝내며 자동 재개하지 않는다. SDK가 응답 누락 시 내부에서 이동·집게 명령을 재전송하는 동작은 티칭과 기존 CAM2 드라이버 모두에서 차단한다. 상태 조회 재시도는 허용하며, 명령 첫 전송의 결과가 불명확하면 재실행하지 않고 현장 대조한다.

중단된 티칭 ASSEMBLE에 `NOT_EXECUTED` 관측을 기록해도 같은 회차의 새 조립 명령을 만들지 않고 `requires_review=true`를 유지한다. 현재 구현은 현장 대조 기록과 중복 실행 방지까지 지원한다. 부품을 되돌려 새 회차로 재시작하는 복구 절차는 별도 승인·구현이 필요하며, 이 PR이 자동 재작업을 제공하는 것은 아니다.

## IR1 정차 상태의 누락 부품 재작업

최초 검사에서 누락이 한 곳으로 확정되고 나머지 부품이 주문과 일치하며, 검사 프레임에서 다시 읽은 QR이 현재 팔레트와 같을 때 재작업 후보가 됩니다. 서버는 IR1 정차와 같은 회차의 전체 조립 완료를 확인한 뒤, 해당 주문과 부위의 경로를 승인한 ARM에 `REWORK_PART`를 한 번 요청합니다. 팔레트는 IR1에 고정된 상태로 유지합니다.

예를 들어 아래 값은 H2·L2·R3 주문에서 왼팔만 비어 있는 상태로 검증한 경로를 등록하는 형식입니다. `sequence_id`는 티칭 파일에 저장된 실제 부품 경로 ID로 쓰고, `evidence`에는 나머지 부품이 장착된 상태에서의 시험 근거를 기록합니다.

```json
[
  {
    "spec": {"target_head_id": "H2", "target_arm_l_id": "L2", "target_arm_r_id": "R3"},
    "slot": "LEFT",
    "sequence_id": "ARM2_L",
    "evidence": "해당 주문의 실물 왼팔 보충 시험 기록 ID"
  }
]
```

기존 `taught_profile` 내보내기에 `--rework-routes /private/tested-rework-routes.json`을 추가합니다. 부품과 방향, 공통 대기 자세, 마지막 빈 집게 조건을 검사하고 경로와 시험 근거를 승인 묶음 해시에 포함합니다. 검증한 새 승인 묶음을 ARM에 적용하고 같은 출력의 `arm` 설정을 서버에 적용합니다. 경로 미등록, 승인 누락, QR 미확인, 오장착, 판정 보류, 여러 부위 동시 누락은 정차 상태에서 확인합니다. CAM1 검사는 Python·C# 모두 `empty.jpg` 기반으로 누락을 확정할 수 있습니다. C# 검사는 같은 정차의 서로 다른 프레임 3장과 빈 슬롯 비교 근거가 있을 때만 누락을 확정하고, 그 밖의 미검출 부위는 보류합니다.

추가 부품 한 개는 ARM 명령을 처음 전송할 때 명령 ID로 예약하고 같은 DB 트랜잭션에서 가용 재고를 차감합니다. 장비가 명령 접수를 명시적으로 거절하면 해당 예약만 한 번 해제합니다. 응답 유실처럼 접수 여부가 불확실하면 예약을 보존하고 실물 부품을 대조합니다. ARM도 접수 시 저널의 가장 최근 작업과 참조한 조립 명령이 같은지 확인합니다.

장착 경로가 끝나면 최초 검사와 별개로 새 검사 ID를 발행합니다. 재검사 결과가 저장되기 전까지 IR2 이송은 대기하며, 같은 회차의 합격이 저장되면 이송합니다. 재검사 실패나 재작업 명령 중단은 현장 확인으로 넘깁니다.

자동 재조립을 보류하면 기존 주문 이력 API에 검사 ID와 사유를 기록합니다. 사유는 검사 QR 미판독·불일치, 재작업 조건 미충족, 승인 경로 없음, IR1 정차·조립 완료 확인 불가, 보충 재고 부족입니다. WPF는 현재 회차와 검사 ID가 일치하는 이력을 읽어 안내합니다. 검사 재촬영 버튼과 재촬영용 API는 제공하지 않습니다.

서버와 ARM을 함께 검토하는 내부 계약에는 새 장비 기능 `TAUGHT_PART_REWORK_V1`과 완료 이벤트 `ARM_REWORK_PART_COMPLETED`가 포함됩니다. 완료 이벤트는 부위·이전 검사 ID·경로 ID와 해시를 명령과 대조합니다. 장착 성공은 새 YOLO 검사로 확인합니다.

### 전체 부품 등록과 서버 인계

지원 대상은 머리 H1·H2, 왼팔 L1~L3, 오른팔 R1~R3입니다. 18개 주문에서 HEAD·LEFT·RIGHT 중 **한 부위만 MISSING**인 54가지 선택이 가능하며, BODY 재작업이나 여러 부위 동시 재작업은 포함하지 않습니다. 다른 부위가 주문과 일치하지 않거나 UNKNOWN이면 자동 장착하지 않습니다.

기존 승인 묶음에서 주문별 부품 경로 후보를 생성할 수 있습니다. 표시 이름이나 ID 접미사를 추측하지 않고 저장된 부품·좌우 메타데이터를 대조하며, 중복된 경로는 `--roles` JSON으로 선택해야 합니다. 이 작업은 로봇에 연결하지 않습니다.

```sh
python -m devices.mycobot_pi.taught_rework_catalog \
  --profile /private/current-taught-profile.json \
  --output-dir /private/new-rework-candidates
```

- `candidate-rework-routes.json`: 주문×부위 후보 전체. 새 후보의 `evidence`는 `null`이므로 운영 내보내기 검사를 통과하지 않습니다.
- `registered-rework-routes.json`: 원본에 등록돼 있고 같은 주문·부위·시퀀스에 해당하는 항목만 보존합니다. 원본의 승인 유효기간을 연장하지 않습니다.
- `report.json`: 후보와 기존 등록 수, 부품별 선택 ID와 해시입니다. 후보 생성 성공은 실물 장착 성공을 뜻하지 않습니다.

현장에서는 나머지 부품이 붙은 해당 주문 상태에서 누락 부위의 단독 경로를 확인한 뒤, 검증한 항목만 별도 `tested-rework-routes.json`에 모으고 각 `evidence`에 실제 기록을 적습니다. 기존 `taught_profile --rework-routes`로 새 묶음을 내보낸 후 Pi 승인 묶음과 서버 `arm`의 route ID·해시·`allowed_rework`를 함께 맞춥니다. 코드 병합만으로 기존 한 부위 등록이 54개로 바뀌지 않습니다. 기존 장치 주소·토큰·LINE·카메라 설정을 덮어쓰지 않습니다.

서버 시험은 새 회차의 전체 조립 완료 → 같은 팔레트 QR의 단일 MISSING → `REWORK_PART` 1회 → 새 검사 ID의 PASS → IR2 이송 순서로 확인합니다. 이전 회차의 조립 기록이나 이전 검사 PASS를 재사용하지 않습니다. 부품 배치를 바꾸는 작업은 장비가 멈춘 현장 절차로 수행하고, 자동 검사 시작 시점보다 WPF 정지 클릭이 빠를 것이라고 가정하지 않습니다.

IR1과 ARM이 IDLE일 때 완료한 PAUSE→RESUME은 마지막 완료 표시를 바꿀 수 있습니다. 서버는 그 앞의 같은 boot·cycle 실제 조립/IR1 정차 완료와 각 제어 완료 이벤트를 대조합니다. 그 사이 새 동작, 미확정 결과, 미수신 완료나 재부팅이 있으면 재작업을 시작하지 않습니다.

## 검증 경계

오프라인·대역 검사는 주문 매핑, 원문 경로 보존, 승인·해시·유효기간, 명령 중복, 정지/실패, 검사 전 이송 차단, 기존 CAM2 회귀와 격리 패키지 실행을 대상으로 한다. CI의 기존 Python 전체 검사가 새 테스트도 발견한다.

2026-12-05 새 clone에서 `server/mobot` 기준 `python -X utf8 -B -m unittest discover -s tests` **411개 통과**. `scripts/check_openapi.py`는 기존 규약 `e59dd0e02104 / 0.3.0`에 대한 **58 HTTP 검사 통과**. 새 티칭 계약은 별도 Python 검사에서 확인했으며 기존 OpenAPI 58건이 새 계약의 규약 승인을 뜻하지 않는다. ARM·LINE 격리 ZIP 시작 검사를 포함했고, 오류 후 늦은 PAUSE/RESUME 완료가 복구 상태를 덮어쓰지 않는 이벤트 순서 검사도 통과했다. 추가 검토에서 선택 ID 혼동, 외부 파일 덮어쓰기, 미승인 주문 보류, 티칭 정지·복구 계약, SDK 내부 중복 전송을 수정하고 회귀 검사를 추가했다. WPF Release 빌드(경고·오류 0)와 mock HTTP 회귀, 저장소 정책 검사도 통과했다. 실제 Tk 위젯은 장치 미연결·숨김 연습 모드에서 두 배율로 선택 ID 보존을 확인했으며 화면 전체 시각 검증을 뜻하지 않는다. 실제 UART 명령·생산 DB·LINE 장치 시험은 이 검증에서 실행하지 않았다.

2026-12-05 현장 journal에는 기존 GUI 전체 경로 41단계 명령 완료 기록이 있다. 이후 팔3 허용 읽힘 상한을 30에서 31로 바꾼 파일은 운영 후보로 내보냈다. 이는 **새 서버 연결 방식의 실물 통합 합격 기록이 아니다**. 신규 서비스 배포, GUI→생산 인계와 LINE/검사/DB 포함 전체 시험은 별도로 수행한다. 통신 누락 원인이 해결됐다고 주장하지 않는다.
