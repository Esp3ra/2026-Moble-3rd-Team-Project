# 현장 통합 시험 보고: 누락 검출 → ARM 재장착 → 재검사 PASS

시험일: 2026-12-10. 대상 단계: Beta.

## 기록의 출처와 범위

이 보고서는 서버 담당자가 제공한 현장 인계 기록을 정리한 것이다. 제공자는 운영 DB와 로그를 읽어 아래 시각·검사·명령 이력을 확인했다고 보고했다. 이 문서 작성 과정에서 운영 DB에 접속하거나 실물 시험을 다시 실행하지 않았다. 회사·전화·주소 등 주문자 정보, 인증정보, 운영 설정 원본, DB, 모델, 사진과 빌드 산출물은 포함하지 않는다.

확인된 성공 범위는 **H1/L1/R1 한 회차에서 LEFT 누락 → LEFT 1개 재장착 → 재검사 합격 → 반출·복귀 완료**다. 18개 사양과 세 부위의 모든 조합, 정차 위치 변동, 반복 성공률 또는 최종 통합 시험 전체를 검증했다는 의미는 아니다.

## 1. 시험 환경과 코드 기준

| 구분 | 현장 기록 |
| --- | --- |
| 서버 코드 | Beta [`174214a`](https://github.com/Esp3ra/2026-Moble-3rd-Team-Project/commit/174214a), [PR #65](https://github.com/Esp3ra/2026-Moble-3rd-Team-Project/pull/65) 병합 기준. 재작업 기능과 `rework_motion_origin` 수정 `263d7e3` 포함 |
| 검사기 | C# RobotCamera, [PR #64](https://github.com/Esp3ra/2026-Moble-3rd-Team-Project/pull/64)의 `b30e2bb`. CAM1의 서로 다른 3프레임과 빈 슬롯 사진 근거 사용 |
| YOLO 모델 식별값 | `onnx-sha256:e7cf445a90f2b2db6bf5c748b9d4875b` |
| 검사 보정 식별값 | `yolo-regions:a052c6e39ce9057efb1bcf63bebefa90` |
| ARM 경로 | `assembly-orders-rework-all-20261210-v1` |
| ARM 경로 SHA-256 | `98105217b30e24565f9a5de4012628723805b5af98bd5527815ef65ff08e9a93` |
| 재작업 설정 범위 | 18개 사양 × HEAD/LEFT/RIGHT의 `allowed_rework` 54건. 설정 범위이며 54건의 실물 실행 결과가 아님 |
| 장비 | LINE Pi + UNO, ARM(myCobot 280 Pi, user 서비스 `mobot-arm-rework.service`), 로컬 AGV 어댑터 |

운영 `factory-v1.json`에서는 `arm` 항목을 교체했다고 보고됐다. 같은 날 앞선 시험은 H1/L1/R1의 LEFT만 허용하는 `assembly-orders-rework-left1-20261210-v1`로 수행했다. 실제 설정 파일은 공유하지 않는다.

버전별 기준은 다음과 같이 구분한다.

| 구분 | 확인 범위 |
| --- | --- |
| 인계 자료에 적힌 Beta 기준 | [`6860f26`](https://github.com/Esp3ra/2026-Moble-3rd-Team-Project/commit/6860f26), [PR #66](https://github.com/Esp3ra/2026-Moble-3rd-Team-Project/pull/66). 원문에 기재된 기준이며, 성공 회차 당시 원격 Beta의 최신 커밋을 뜻하지 않음 |
| 시험 서버 코드 | 제공된 시험 기록의 `174214a`. 서버 런타임 기준이며 ARM Pi의 배포 버전과 구분 |
| 성공 회차 당시 원격 Beta | [`a7aee1a`](https://github.com/Esp3ra/2026-Moble-3rd-Team-Project/commit/a7aee1a). [PR #67](https://github.com/Esp3ra/2026-Moble-3rd-Team-Project/pull/67)은 2026-12-10 18:13:49 KST(09:13:49Z)에 병합됐고, 성공 회차는 그 이후인 18:18:01~18:23:06 KST(09:18:01~09:23:06Z)임 |
| 당시 ARM Pi에 실제 배포된 코드 | 배포 커밋은 제공 기록만으로 확인되지 않음. 서비스명·경로 식별값·경로 해시는 기록돼 있지만 #67의 코드 적용 여부까지 입증하지 않음 |

#66은 ARM Pi 코드·안내와 관련 테스트를, #67은 ARM 조회 응답 대조와 승인 경로 검증 캐시 등을 수정했다. 이 보고서 제출 기준도 Beta `a7aee1a`다. 원격 병합 시각만으로 현장 ARM Pi에 #67이 배포됐다고 판단하지 않으며, 당시 모든 통신 장애의 원인이 확정되거나 해결됐다고 해석하지 않는다.

## 2. 성공 회차

- 회차: `94b8f725-47b8-42dd-8412-667be1147864`
- 팔레트: `PALLET-04`
- 주문 사양: `H1/L1/R1`
- 시험 입력: 조립 중 왼팔 L1을 고의로 빼서 왼팔 없이 조립이 끝나도록 구성했다.

다음 표의 시각은 **2026-12-10 UTC**다. 한국 시각은 9시간을 더한다.

| 시각(UTC) | 기록 |
| --- | --- |
| 09:18:01 | `DISPENSE_REQUESTED` |
| 09:18:22 | `PALLET_DISPENSED` |
| 09:18:31 | `ASSEMBLY_STATION_STOPPED` |
| 09:18:32 | `QR_BOUND`, PALLET-04 배정 |
| 09:20:55 | ARM `ASSEMBLE` 완료. BODY → HEAD → LEFT → RIGHT, 위 경로 사용 |
| 09:20:58 | 1차 검사 `f59cd8c0…`: HEAD H1 `SEEN` 0.942, LEFT `MISSING`, RIGHT R1 `SEEN` 0.929 → `INSPECTION_PART_MISSING` |
| 09:20:58 | `REWORK_REQUESTED`: LEFT L1 1개. ARM `REWORK_PART`에 1차 검사 `previous_inspection_id`와 `assembly_command_id` 연결 |
| 09:21:40 | `ARM_REWORK_PART_COMPLETED` |
| 09:21:43 | 2차 검사 `a875fcb4…`: H1 `SEEN` 0.947, L1 `SEEN` 0.933, R1 `SEEN` 0.926 → `INSPECTION_PASS` |
| 09:21:53 ~ 09:23:06 | LINE `MOVE_TO_PICKUP`, AGV `PICK_UP` / `DELIVER` / `UNLOAD` / `RETURN_STANDBY` 완료, 회차 `CLOSED` |

제공된 기록에서는 누락 검출 후 1개 재장착, 별도 검사 ID의 재검사 합격, 반출·복귀가 운영자의 추가 복구 개입 없이 이어졌다. 고의 부품 제거는 시험 입력이며, 전체 시험 과정에 사람의 개입이 전혀 없었다는 뜻은 아니다.

## 3. 발견한 문제와 미확정 원인

### 3.1 재작업 허용 목록 밖의 사양

H1/L3/R1 주문의 LEFT 누락은 판정됐지만 당시 `allowed_rework`에 없어 재작업 요청이 생성되지 않았다. 공정은 `RUNNING/INSPECTING`에서 벨트 정차를 유지했고 현장에서는 PAUSE로 중지했다. 허용 목록에 없는 재작업을 자동 실행하지 않은 것은 의도된 제한이다.

운영자용 불합격 처리·회차 종료 동작이 필요한지는 정책 합의 대상이다. 이 보고서에서는 종료 조건이나 자동 재작업 허용 범위를 바꾸지 않는다.

### 3.2 재작업 여분 재고와 재시도

L1과 R1은 `part_stock_key`의 같은 재고 키 `ARM_1`을 사용한다. 제공 기록에서는 주문에 필요한 2개가 차감돼 여분이 0이었고 `REWORK_OUT_OF_STOCK`으로 정차했다.

`request_missing_rework`는 1차 검사 저장 시점에 호출되므로 이후 입고만으로 같은 검사를 다시 재작업 요청하지 않았다고 보고됐다. 재입고 후 명시적 재시도 경로나 WPF의 여분 재고 안내가 필요한지 합의해야 한다. 이 문서는 자동 재시도 동작을 추가하지 않는다.

### 3.3 ARM `get_angles` 상태 응답 실패

14:35 및 16:44 KST의 ASSEMBLE 중 `상태 응답 확인 실패: get_angles`와 `RECONCILE_REQUIRED`가 보고됐다. 당시 확인된 근거는 다음과 같다.

- Pi 전압 저하 기록 없음: `throttled=0x0`.
- 경로 SHA 일치.
- 부품별 체크포인트 기록이 없어 서버에서는 어느 부품에서 멈췄는지 판별하지 못함.
- Pi 저널이 휘발성이어서 재부팅 후 기록 보존이 어려움. #66 README에 persistent journal 설정 안내가 있음.

전압·경로 확인만으로 통신 실패의 원인을 확정할 수 없다. 이후 #67의 별도 ARM 조회 수정과도 구분하며, 원인 확인·실물 재검증은 ARM 담당과 진행할 후속 작업이다.

### 3.4 LINE FAULT와 컨트롤러 임대

LINE Pi의 `LINE link fault; verify the UNO firmware…` 기록 시각은 17:31, 17:49, 18:04, 18:07, 18:09 KST다. 18:04와 18:07은 서버 재시작 시각과 일치했다. 서버 연락이 끊기면 lease 만료와 UNO watchdog의 출력 정지가 발생할 수 있다.

마지막 LINE 명령이 `MOVE_TO_ASSEMBLY`여서 팔레트가 라인 위에 남은 경우 `idle_for_link_recheck`는 자동 재연결을 막는다. 현장에서는 LINE 저널을 백업·이동하고 서비스를 재시작했다고 보고했다.

18:09:57 KST의 장애는 서버가 실행 중인 ASSEMBLE 도중이었다. 서버는 09:09:56.57Z에 이미 FAULT를 관측했고 Pi의 link fault 로그는 그 직후였다. lease 만료가 먼저였을 가능성은 있지만 확정되지 않았다. waitress의 `Task queue depth is 1` 반복 기록도 연락 지연의 원인을 입증하지는 않는다.

추가 확인 근거는 LINE 어댑터 audit 테이블의 `LINK_UNCERTAIN` 메시지 순서다. `Main controller lease expired`와 `Serial disconnected…` 중 무엇이 먼저였는지 확인하고, ARM 동작 중 서버의 LINE 연락 주기와 `controller_timeout_seconds`를 LINE 담당과 검토해야 한다. 이 문서에서 감시값이나 자동 복구 정책을 변경하지 않는다.

### 3.5 PAUSE 후 서버 DB 회차 리셋

WPF PAUSE 후 운영 DB 회차를 리셋하자 AGV 저널 lane에 `pause_id`가 남고 ARM은 메모리상 PAUSED, LINE은 FAULT인 상태가 보고됐다. 서버의 PAUSE 명령 기록은 삭제돼 정상 RESUME에 필요한 연결을 잃었다.

당시 현장 복구 이력은 백업 후 `clear_pause.py`로 AGV pause 상태 정리, `agv_recover_boot.py`로 이동 없는 위치 등록, LINE 저널 이동·재시작, ARM 서비스 재시작이다. 이는 당시 처리 기록이며 공통 자동 복구 절차가 확정됐다는 의미는 아니다.

후속으로 회차 리셋 도구가 미해제 PAUSE를 감지해 거부할지, 어떤 승인된 복구 절차로 연결할지 합의해야 한다.

### 3.6 서버 강제 종료와 SQLite hot journal

**현장 인계 기록:** `taskkill /F` 뒤 `mobot.sqlite3-journal`이 남았고, 읽기 전용 `mode=ro`로 여는 운영 도구·AGV 복구·Start-MOBOT 사전 점검에서 `attempt to write a readonly database`가 발생했다고 보고됐다. 복구는 "쓰기 모드로 한 번 열어 롤백"한 것으로 전달됐으며, 그 연결에서 실제로 수행한 조회 등 세부 절차는 인계 기록만으로 확인되지 않는다.

**관리자의 별도 격리 재현:** [Issue #69](https://github.com/Esp3ra/2026-Moble-3rd-Team-Project/issues/69)에 따르면 Windows의 임시 SQLite DB, `SIMULATION` 모드, 백그라운드 작업을 끈 조건에서 저장소 서버의 같은 기동 장애가 재현됐다. `WPF/Start-MOBOT.cmd`가 실행하는 `create_app()`은 초기화 중 `factory_v1/runtime.py`의 첫 `mode=ro` 연결로 `sqlite_master`를 조회하다 실패했다. 따라서 저장소 밖 운영 도구에만 한정된 문제는 아니다.

그 재현에서는 쓰기 가능한 연결을 열고 닫기만 해도 다음 읽기 전용 조회가 계속 실패했다. 쓰기 가능한 연결로 **실제 조회를 수행한 뒤** 미커밋 변경이 롤백되고 기존 커밋 데이터가 보존됐으며, 이후 `create_app()` 기동이 성공했다. 운영 DB와 실제 장비는 이 격리 재현에 사용되지 않았다. 이는 관리자가 보고한 재현 결과이며 이번 문서 수정에서 다시 실행한 검증은 아니다.

운영 복구 정책·서버 기동 경로의 코드 수정과 회귀 검증은 #69에서 별도로 추적한다. 이 보고서 PR은 확인 범위를 기록하는 작업이며, DB 연결·복구 코드를 변경하거나 #69를 완료 처리하지 않는다.

## 4. 후속 작업의 분담과 완료 조건

| 항목 | 협의 대상 | 확인·완료할 내용 |
| --- | --- | --- |
| 허용되지 않은 재작업·최종 불합격 | 서버·공정 정책 담당 | 운영자 중지·회차 종료 조건과 증거 보존 방식 합의 |
| 재작업 재고 부족 | 서버·WPF·공정 정책 담당 | 재입고 후 재시도 여부와 중복 방지·재고 차감 조건, 안내 방식 합의 및 검증 |
| ARM 상태 응답 실패 | ARM 담당 | 영구 저널·중단 위치 근거 확보, #66/#67 반영 버전에서 재현 여부 확인 |
| LINE 임대·시리얼 장애 | LINE·서버 담당 | audit 순서로 원인 구분, 연락 주기·부하·감시값 실측 및 승인 |
| PAUSE가 남은 상태의 회차 리셋 | 운영 도구·장비 담당 | 리셋 거부 조건과 승인된 복구 경로 검증 |
| hot journal 서버 기동·사전 점검 | 서버·운영 도구 담당 | [Issue #69](https://github.com/Esp3ra/2026-Moble-3rd-Team-Project/issues/69)에서 DB 범위 검사·미커밋 변경 롤백·기존 커밋 데이터 보존 및 기동 경로 검증 |

이 항목들은 여러 담당자의 후속 확인·합의가 필요한 문제 목록이다. 이 문서 PR의 병합으로 해결된 것으로 처리하지 않으며, 별도 코드 PR은 해당 담당자와 범위를 합의한 뒤 진행한다.

## 5. 현장 운영 도구의 범위

인계 기록의 현장 도구는 저장소 밖 `Desktop\mobot-test\test-server\`에 있다. `Beta2-Recover`, `Beta2-Reset-Devices`, `Beta2-Wipe-DB`, `Beta2-Restart` / `Beta2-Stop` / `Beta2-Status`, `Check-LINE` / `Check-ARM`과 관련 복구 스크립트는 이 PR에 포함하지 않는다. 도구의 백업·읽기 전용·이동 명령 없음에 관한 설명도 제공된 인계 기록의 설명이며 이번 문서 작업에서 다시 실행해 확인하지 않았다.

관련 구현 안내는 [ARM 교시 통합](ARM_TEACH_INTEGRATION.md), 현재 공통 규약은 [main 하드웨어 공정](https://github.com/Esp3ra/2026-Moble-3rd-Team-Project/blob/main/docs/HARDWARE_WORKFLOW.md)을 참조한다.
