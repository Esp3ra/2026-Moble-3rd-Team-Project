# MOBOT 업무 서버와 구매 웹

메인 PC에서 Flask·SQLite와 카메라를 함께 실행합니다. WPF와 구매 웹은 /api/v1을 사용합니다. 서버가 Pi·로봇팔·AGV 연결 모듈의 /device/v1에 명령을 보내고, 각 모듈이 /api/v1/device-events로 완료를 보고합니다. WPF에서 수락한 주문은 수락 순으로 한 번에 한 회차씩 처리합니다.

- 관리자 앱은 저장소의 WPF/RobotFactory.sln에 있습니다.
- 현장 Pi 부팅 서비스와 USB 연결은 [LINE 배포 안내](../../devices/line_pi/README.md)를 따릅니다.
- UNO 펌웨어는 [RobotWorkSimulation.ino](../../firmware/RobotWorkSimulation/RobotWorkSimulation.ino)에 있습니다.
- 네 칸의 WPF 관제는 CAM1 QR ROI, CAM2 장착 위치 보정, CAM3 검사 영상, CAM4 전체 관제입니다. [QR ROI 설정](QR_ROI_INTEGRATION.md)

## 메인 PC 실행

이 폴더에서 프로젝트 밖에 가상환경을 준비합니다.

~~~powershell
python -m venv "$env:LOCALAPPDATA\MOBOT\.venv"
& "$env:LOCALAPPDATA\MOBOT\.venv\Scripts\python.exe" -m pip install -r requirements.txt
..\..\WPF\Start-MOBOT.cmd
~~~

구매 웹과 WPF 기본 주소는 http://127.0.0.1:8000입니다. 실제 DB와 카메라·장비 설정은 %LOCALAPPDATA%\MOBOT\instance에 둡니다. 서버는 같은 폴더의 mobot.sqlite3, factory-v1.json, qr-roi.json을 사용합니다. 기존 DB를 별도 위치에 둘 경우 MOBOT_DB에 파일 경로를 지정할 수 있습니다. factory-v1.example.json에는 예제값만 포함합니다.

장비마다 `devices.LINE`, `devices.ARM`, `devices.AGV`에 연결 모듈의 주소와 인증값을 설정합니다. SSH 전달이 필요한 장비는 Windows SSH 설정에 등록한 별칭을 해당 장비의 `ssh_tunnel_host`에 지정합니다. Start-MOBOT은 설정된 터널을 함께 준비합니다. 각 Pi의 장비 서비스는 배포 시 기동을 준비합니다.

서버가 직접 시작한 SSH 터널은 장비 재부팅이나 네트워크 단절로 종료되면 자동 재실행합니다. 재시도 간격은 1초부터 최대 30초까지 늘어나며, 60초 이상 유지된 연결은 다음 장애 때 1초부터 다시 시도합니다. 기존 SSH 생존 확인(10초 간격, 3회)이 단절을 감지한 뒤 재접속하므로 즉시 온라인으로 바뀌지는 않습니다. 시작 시 이미 열린 외부 터널은 재사용만 하고 관리·종료하지 않습니다. 재시도 중 다른 연결이 포트를 사용하면 그 연결을 유지합니다. 서버가 종료되면 재시도도 끝나고 자신이 시작한 터널만 정리합니다. SSH 프로그램·키·호스트 등록 오류는 콘솔 원인을 해결해야 연결됩니다.

이 기능은 통신 통로만 복구합니다. WPF와 서버의 반복 상태 조회로 온라인 복귀를 확인하며, ARM의 `FAULT`·서버의 `RECOVERY_REQUIRED`·미완료 명령은 자동 해제하거나 재전송하지 않습니다. 로컬 AGV 어댑터와 원격 장비 서비스의 재기동·현장 복구 조건도 그대로 유지합니다.

실물 LINE 상태 조회는 다른 장비의 응답 대기와 별도로 0.2초 간격으로 실행합니다. 같은 서버 제어권을 확인한 인증 요청만 보내며, 명령이나 완료 이벤트를 생성하지 않습니다. 서버 종료·제어권 상실·전송 장애 시 Pi와 UNO의 기존 통신 감시 조건을 적용합니다. 이미 발생한 LINE 오류는 자동으로 해제하지 않습니다.

AGV 주소가 `http://127.0.0.1:<포트>`이고 운영 설정 옆에 `agv-adapter.json`이 있으면 Start-MOBOT이 기존 `run_live_agv.py`를 함께 실행합니다. 이미 열린 어댑터는 재사용하고, 이번 서버가 시작한 어댑터는 서버 종료 시 함께 종료합니다. 별도 실행을 유지하려면 `devices.AGV.auto_start`를 `false`로 설정합니다.

서버가 시작한 어댑터는 시작한 서버 프로세스를 1초마다 확인하고, 3회 연속 확인되지 않으면 정상 종료 절차로 스스로 닫습니다. Ctrl+C가 듣지 않아 창을 닫거나 서버가 강제 종료된 경우에도 같습니다. 종료 시 이동 명령을 보내지 않으며, 하트비트가 끊긴 AGV는 펌웨어 기준으로 정지합니다. 다음 서버는 종료된 서버의 어댑터가 닫힐 때까지 최대 15초 기다린 뒤 새로 시작합니다. 직접 실행했거나 이전 빌드가 시작한 어댑터는 소유 서버 정보가 없으므로 지금처럼 재사용합니다. 서버가 연 SSH 터널은 Windows에서 서버 프로세스와 함께 종료됩니다.

어댑터는 기존 journal·제어권·장치 상태 확인을 거치며, 복구가 필요한 기록에서는 시작을 거절합니다. 서버 시작은 이동·포크·하역 명령을 보내지 않습니다. 위치 등록은 다음 조건을 모두 만족할 때만 2번 대기 위치로 한 번 보냅니다: AGV 펌웨어가 `stopped`이고 2번 위치·포크 85°(정지)·자동 모드이며 다른 제어기가 없을 것, journal에 복구·열린 회차·일시정지·미완료 명령과 기준 이후의 미확인(UNKNOWN) 명령이 없을 것, 그리고 운영자가 마지막으로 2번 대기를 확인했을 때의 AGV 부팅 번호와 지금 부팅 번호가 같을 것. 펌웨어는 부팅 시 위치를 소프트웨어로만 2번으로 두므로, AGV를 다시 켠 뒤에는 실제 위치를 확인하고 `run_live_agv.py --confirmed-position 2`로 한 번 등록해야 합니다(이때 기준이 `<journal>-standby.json`에 기록됩니다). 조건이 하나라도 맞지 않으면 등록하지 않고 사유를 콘솔에 표시하며 AGV는 FAULT로 남습니다. 등록 응답이 확인되지 않으면 재전송하지 않고 어댑터 시작을 중단합니다. 어댑터가 시작에 실패하면 서버 콘솔에 사유를 표시하고 WPF의 AGV 준비 상태를 확인합니다. 자동 재시작이나 이전 명령 재전송은 수행하지 않습니다.

현장 LINE·ARM·AGV, 카메라 4대와 승인된 비전 프로필이 준비되면 WPF에서 운전을 시작합니다. IR1 정차 후 CAM1 QR 배정을 저장하고 조립을 요청합니다. 조립 완료·대기 복귀 이후 정차 상태에서 검사하고, 합격 저장 뒤에만 IR2 이송을 시작합니다. IR2 정차 뒤 AGV가 인수·하역·복귀합니다.

물리적 검사 위치를 확정한 뒤 해당 카메라를 논리 CAM3에 배정하고 `inspection_camera`를 `cam3`으로 지정합니다. 실물 재작업 명령 형식이 확정될 때까지 결함이 난 회차는 정차 상태로 표시합니다. 별도 SQLite를 사용하는 모의 모드는 재작업 한 번과 새 검사 시도를 검증할 수 있습니다.

### CAM1 자동 조립 검사

CAM1에서 QR과 조립품을 함께 볼 수 있는 시험 환경에서는 다음 설정으로 자동 검사를 사용합니다.

1. `server/mobot`에서 사용하는 가상환경에 `python -m pip install -r requirements-vision.txt`를 실행합니다.
2. 업무 DB와 같은 폴더에 `assembly-vision` 폴더를 만들고 `best.onnx`와 `reference.jpg`를 넣습니다. 기준 사진은 정차 위치에서 완성품 한 대의 머리, 양팔, 몸통 아래와 다리가 모두 보이는 **회전 전 CAM1 원본**입니다. 카메라의 해상도와 방향은 실제 검사와 같아야 합니다. 누락 판정을 시험할 때는 같은 위치에서 머리와 양팔을 뺀 몸통을 촬영해 `empty.jpg`도 넣습니다.
3. 운영용 `factory-v1.json`에서 `inspection_camera`를 `"cam1"`으로, `auto_inspection`을 `true`로 지정합니다. CAM1 원본이 옆으로 누워 있고 WPF가 시계 방향으로 90° 돌려 세운다면 `inspection_rotation`을 `90`으로 지정합니다. CAM1 설정과 승인된 비전 프로필(`vision_profile_approved`)을 확인한 뒤 서버를 재시작합니다.

서버는 시작할 때 기준 사진의 YOLO 박스에서 머리·왼팔·오른팔 영역을 얻습니다. 검사할 때는 몸통 아래쪽을 찾아 평행 이동을 보정합니다. 같은 CAM1 프레임에서 기존 QR ROI로 QR을 읽고, 회전 설정을 적용한 전체 영상으로 YOLO를 실행합니다. 주문 부품과의 비교는 기존 서버 판정에서 처리합니다.

CAM1 검사 모드에서는 CAM1·CAM2·CAM4가 준비되어야 합니다. CAM1 영상의 크기나 채널 구성이 기준 사진과 다르면 자동 운전 준비가 완료되지 않습니다. 카메라 위치·회전·해상도를 변경한 뒤에는 기준 사진을 다시 촬영합니다.

몸통을 찾을 수 없거나 서로 떨어진 몸통 후보의 점수가 비슷하거나 부품 검출이 약하면 판정을 보류합니다. 부품 후보가 없고 해당 영역이 빈 몸통 사진의 같은 자리와 일치할 때 누락으로 판단합니다.

### CAM1 C# 검사기 사용

Python `onnxruntime` 대신 `assembly_vision/windows_inspector`의 C# 검사기(`RobotCamera.exe`)로 같은 CAM1 프레임을 검사할 수 있습니다. 검사기는 카메라를 열지 않고 서버가 IR1 정차 중 같은 회차에서 확보한 서로 다른 CAM1 프레임 3장과 빈 슬롯 기준 사진(`empty.jpg`)을 읽습니다. 첫 프레임이 검사 기록의 `frame_id`·촬영 시각·사진·QR 판독에 쓰입니다.

1. `windows_inspector/model/best.onnx`를 배치하고 `dotnet build RobotCamera.csproj -c Release`로 빌드합니다. 산출물은 `bin/Release/net48/win-x64/RobotCamera.exe`입니다. `--check-model`로 모델 실행을 확인합니다.
2. 정차 위치에 완성품을 둔 상태에서 WPF 또는 `GET /api/v1/cameras/CAM1/frame`으로 회전 전 CAM1 원본을 저장합니다. `RobotCamera.exe --edit-regions cam1.jpg "%LOCALAPPDATA%\MOBOT\instance\assembly-vision\yolo-regions.json" --rotate 90`을 실행하고, 시계 방향으로 세운 화면에서 머리 → 로봇 기준 왼팔 → 오른팔 순서로 영역을 드래그해 저장합니다. 파일에는 회전 전 원본 기준 정규화 좌표 `[left, top, right, bottom]`와 CAM1 해상도가 기록됩니다. QR ROI 파일과는 별개입니다.
3. 운영용 `factory-v1.json`에 위의 CAM1 자동 검사 설정과 함께 `"inspection_engine": "CSHARP"`를 지정합니다. 기본 위치가 아닌 검사기를 쓰거나 제한 시간을 바꿀 때는 `"csharp_inspector": {"executable": "...\\RobotCamera.exe", "timeout_seconds": 15}`를 추가합니다. 빈 슬롯 기준 사진은 기본으로 `assembly-vision\empty.jpg`를 쓰며 `"empty_image"`로 다른 경로를 지정할 수 있습니다. 3장 수집 간격과 대기 한도는 `"inspection_frame_interval_ms": 150`(0~1000), `"inspection_frame_timeout_seconds": 3`(0~10)이 기본값입니다. 설정하지 않으면 기존 Python 검사(`PYTHON`)를 사용합니다.

WPF의 `CAM 03 · YOLO 검사 영상` 칸에 검사용 CAM1 영상을 보이려면 `camera_indices`에서 `cam3`을 `cam1`과 같은 장치 번호로 지정합니다. 서버는 카메라를 한 번만 열고 같은 프레임과 JPEG를 두 칸에 공유하며, WPF가 시계 방향 90°로 돌려 표시합니다.

검사 영역 파일이 없거나 형식·CAM1 해상도가 다르면, 또는 검사기·모델이 없으면 자동 운전 준비가 완료되지 않습니다. 영역 파일은 검사할 때마다 다시 읽으므로 영역만 바꾼 경우 서버를 재시작하지 않아도 됩니다. 카메라 위치·방향·해상도나 팔레트 정차 위치가 달라지면 영역을 다시 지정합니다.

검사는 공정 제어 루프 밖의 작업 스레드에서 실행되며, 검사기 프로세스는 낮은 우선순위와 제한된 ONNX 스레드로 동작합니다. 결과가 나올 때까지 벨트는 정차 상태를 유지합니다. 실행 실패·시간 초과·잘못된 출력은 검사 결과로 저장하지 않고 현장 확인으로 보류합니다. 누락(`MISSING`)은 서로 다른 프레임 3장 모두에서 해당 부위의 검출이 없고, 부품 색(채도 높은 픽셀)이 1% 미만이며, 영역의 85% 이상이 빈 슬롯 사진과 같을 때만 확정합니다. 3장을 모으지 못했거나, 빈 슬롯 사진이 없거나 해상도가 다르거나, 가림·위치 변화로 영역이 달라 보이면 판정 보류(`UNKNOWN`)로 처리합니다. 서버도 C# 출력의 빈 슬롯 비교 근거(`empty_evidence`)를 다시 확인해 근거 없는 누락은 받지 않습니다. 빈 슬롯 사진은 정차 위치에서 머리·양팔을 뺀 몸통을 회전 전 CAM1 원본(같은 해상도·방향)으로 촬영합니다. 누락 확정 뒤 재작업 조건(부품 하나만 누락, 같은 팔레트 QR, 승인된 재작업 경로, 재고)은 공정 엔진이 기존대로 판단합니다. 검출 라벨은 주문 사양으로 바꾸지 않고 그대로 기록합니다. 같은 회차의 합격이 저장된 뒤에만 IR2 이송을 요청합니다.

업무 서버에서 만든 LINE 배포 ZIP은 기본적으로 %LOCALAPPDATA%\MOBOT\releases에 저장합니다.

~~~powershell
& "$env:LOCALAPPDATA\MOBOT\.venv\Scripts\python.exe" -B scripts/package_line.py
~~~

## 팔레트 회수·공정 실적 확장 (stock-operations-v1)

2026-12-08~09 사용자 확정: 회수는 ADMIN·SUPER_ADMIN, 실적 조회·PDF는 SUPER_ADMIN. 금액 없이 기간 중 접수·생산·검사·하역을 각각 집계합니다. 기존 공정 명령·장치 펌웨어·가격 정책은 변경하지 않습니다.

| API | 계약 |
| --- | --- |
| GET `/api/v1/pallets/{pallet_id}/return` | 현재 stage·updated_at·마지막 종료 return_cycle_id·can_return 조회. 종료 회차가 없거나 진행 회차가 있으면 등록 불가 |
| POST 같은 경로 | request_id UUID, return_cycle_id UUID, expected_updated_at UTC, confirmed=true. 회수 대기·종료 회차·미배정·동시성 대조 후 READY. 기존 요청 캐시와 감사 로그에 저장, 부품 수량 불변 |
| GET 같은 경로 `?request_id=UUID` | 동일 계정의 등록 결과 조회. 없으면 404. 결과 미확인 시 새 동작을 자동 전송하지 않음 |
| POST `/api/v1/settlements/query` | from_utc·to_utc와 report_kind=OPERATIONS. 시작 포함·종료 제외, 최대 366일. 보고서 ID·정책·생성 시각·고정 지표·허브/오류/접수일별 집계·주의사항 반환 |
| GET `/api/v1/settlements/{report_id}/pdf` | 본인이 조회한 저장 스냅샷만 PDF로 반환. SUPER_ADMIN 재검증, application/pdf 및 X-Mobot-Report-Id 응답 |

금액용 기존 Settlement 응답을 공정 실적으로 해석하지 않습니다. report_kind 없는 기존 요청은 503을 유지합니다. 확장 응답은 X-Mobot-Feature-Contract=stock-operations-v1로 구분하며 기계 판독 스키마는 `factory_v1/stock_operations.schema.json`입니다. main의 공통 OpenAPI 원본과 기존 요청의 58건 계약 검증은 유지합니다.

SQLite에 `V1_OPERATION_REPORTS` 테이블만 추가하며 기존 주문·장치 테이블을 파괴·변환하지 않습니다. 기존 취소 경로는 실제 최초 취소 전이에 한 번만 ORDER_CANCELLED 이력을 기록합니다. 취소 시각이 없는 과거 주문은 임의 역산하지 않고 집계 제외 건수를 안내합니다. 조회는 한 트랜잭션에서 SQL 집계하며 전체 이력·사진·고객 개인정보를 메모리에 적재하지 않습니다. 조립 동작 완료와 물리적 조립 합격을 구분하고, 검사 시도와 생산 제품 수를 합산하지 않습니다.

PDF 의존성은 `requirements.txt`의 ReportLab입니다. Windows 메인 PC의 맑은 고딕을 PDF에 포함합니다. 다른 환경은 한글 TrueType 파일의 절대 경로를 MOBOT_PDF_FONT에 지정하세요. 글꼴이 없으면 명확한 503을 반환하며 깨진 한글 PDF를 성공으로 처리하지 않습니다. 이 설정·실제 DB·보고서 파일은 커밋하지 않습니다. 기존 조회 결과가 보존되므로 후속 변경에도 PDF의 기간·수치는 바뀌지 않습니다.

새 공정 실적 조회는 `daily_activity`, `error_history`, `error_history_total`을 스냅샷에 함께 저장합니다. 날짜별 접수 주문·조립 완료 회차·오류/불합격 기록을 KST로 집계하며, 조립 완료는 같은 회차의 중복 기록을 한 번만 세어 기간 내 최초 완료일에 표시합니다. 62일까지는 일별, 63일 이상은 월별 합계 그래프를 PDF에 표시합니다. 첫 달과 마지막 달은 요청 구간만 집계합니다. 데이터가 없는 날짜는 0으로 표시하며, 기간 전체 합계와 오류 분류별 집계는 그대로 유지합니다.

오류 상세는 조회 기간의 최신 200건까지 발생 시각·주문 번호·공정 단계·설명·장치·오류 코드·회차/명령/기록 ID를 담습니다. 생략 건수를 명시하며 더 자세히 보려면 조회 기간을 줄입니다. 고객 이름·전화·주소와 임의의 `extra` 원문은 포함하지 않습니다. 새 필드는 기존 저장 보고서와의 호환을 위해 선택 필드이며, 이전 스냅샷은 새 정보를 임의 보충하지 않고 PDF에 재조회 안내를 표시합니다. 검증은 `python -m unittest discover -s tests -p test_settlement_details.py -v`로 수행합니다.

배포는 해당 main PC에서 의존성 설치 → 평소 절차로 DB 백업 → 서버 시작 시 추가 테이블 생성 → WPF 갱신 순서입니다. 이 작업에서 운영 DB 백업·마이그레이션·서버 재시작은 실행하지 않습니다. 실제 팀 공통 계약 승격은 관리자의 검토 대상입니다.

## 검증

scripts/check_openapi.py는 GitHub 공통 계약을 메모리로 읽어 API 요청과 응답을 비교합니다. tests/의 서버 회귀 검증은 임시 DB와 모의 장치를 사용합니다. 팀 공통 기준은 [하드웨어 공정](https://github.com/Esp3ra/2026-Moble-3rd-Team-Project/blob/main/docs/HARDWARE_WORKFLOW.md)과 [프로젝트 트리](https://github.com/Esp3ra/2026-Moble-3rd-Team-Project/blob/main/docs/PROJECT_TREE.md)에 있습니다.

## SQLite 비정상 종료 복구

기동 시 `SQLITE_READONLY_ROLLBACK/776`이 발생하면 [오프라인 DB 복구 절차](SQLITE_RECOVERY.md)를 따릅니다. 운영·모의 DB 범위 검사를 유지하며, 원본 DB·journal 보존과 복사본 검증 후에만 명시적으로 복구합니다. 시작 과정에서 자동 복구하거나 공정을 재개하지 않습니다.
