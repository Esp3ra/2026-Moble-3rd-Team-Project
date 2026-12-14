# Pi·UNO 실물 연결

이 패키지는 실제 USB 시리얼로 UNO의 컨베이어·액추에이터·IR1/IR2를 제어합니다. 장비 없는 데모 프로그램인 `raspi_agent/agent.py`, 예전 ZIP과 함께 실행하지 마세요. 카메라 4개는 모두 메인 PC에 연결합니다. Pi에는 OpenCV가 필요하지 않습니다.

## 준비된 기능과 아직 필요한 것

- 실물 UNO 펌웨어: `firmware/RobotWorkSimulation/RobotWorkSimulation.ino`
- Pi 연결 모듈: `python -m devices.line_pi`
- HTTP: `/device/v1/commands`, `/device/v1/commands/{command_id}`, `/device/v1/status`, `/device/v1/events`
- 완료 이벤트: 저장 후 `/api/v1/device-events`로 같은 이벤트 ID를 재전송합니다. 명령 접수 202는 완료가 아닙니다.
- 배출은 액추에이터 전진→정지→복귀 후 완료하며 벨트는 계속 정차합니다. 메인 서버가 배출 완료를 확인하고 MOVE_TO_ASSEMBLY를 보내야 벨트가 출발합니다. IR1 정차 후 CAM1 QR 판독·DB 배정을 수행합니다.
- IR1 감지·기존 추가 이동 후 벨트를 정지하고, 서보 두 개로 팔레트를 고정합니다. 고정 동작의 목표 출력·이동 시간이 끝난 뒤 기존 `DONE IR1_STOP`을 보내므로, 이후 CAM1 QR 배정과 조립을 시작합니다.
- IR1 정차 후에는 로봇팔의 실제 조립·대기 자세 완료까지 기다립니다. 정차 중 검사 합격을 DB에 저장한 뒤 별도 MOVE_TO_PICKUP 명령을 보냅니다. UNO는 먼저 서보 고정을 해제하고, 해제 이동 시간이 끝나면 벨트를 출발시켜 IR2까지 이동합니다. 임의 조립 대기 타이머가 없습니다.
- PAUSE는 출력을 멈추고 단계·남은 시간을 보존합니다. RESUME은 완료된 PAUSE의 UUID를 대조합니다.
- 같은 명령을 다시 받아도 C 전문을 재전송하지 않습니다. Q 조회와 저장된 결과를 사용합니다. Pi 재시작·UNO 재부팅·시리얼 단절·결과 미확인은 UNKNOWN/FAULT로 보류합니다. DB를 삭제해서 이 상태를 해제하지 마세요. 회차를 잃은 실물의 복구는 현장 대조와 승인된 복구 절차가 필요하며, 임의로 완료 처리하는 기능은 없습니다.

사용자가 확인한 배선: STEP=5, DIR=6, 액추에이터 ENA=9·IN1=7·IN2=8, IR1=4·IR2=2. 구동 시간은 아직 미정이므로 배포한 펌웨어와 Pi 설정은 운전 잠금 상태입니다.

### 팔레트 고정 서보

| 항목 | 서보 1 | 서보 2 |
| --- | --- | --- |
| UNO 신호 핀 | D3 (시험 코드의 D9에서 변경) | D10 |
| 기본·해제 각도 | 38° | 49° |
| 고정 각도 | 147° | 145° |

- 제공된 시험 방식대로 두 서보를 동시에 2500ms 동안 선형 펄스 보간하고, 20ms마다 출력합니다. 펄스 범위는 544~2400µs입니다. `delay()`나 시험용 시리얼 `1`·`2` 명령은 추가하지 않습니다.
- 기본·승인된 운전 프로필에서만 서보 신호를 활성화합니다. 기존 미승인 타이밍 프로필은 서보를 포함해 출력을 잠근 상태로 유지합니다. 승인된 프로필의 부팅 시에는 기본 위치를 출력하므로 팔레트·기구 상태를 확인한 뒤 전원을 켭니다.
- PAUSE는 마지막 서보 목표 출력을 유지하고 이동 시간을 보존합니다. RESUME은 남은 이동을 이어갑니다. watchdog 장애는 보간을 중단하고 마지막 출력을 유지하며 자동으로 해제·재출발하지 않습니다. 이는 전원 차단이나 기계의 즉시 정지·실제 파지 확인을 뜻하지 않습니다.
- 기존 v1 명령·완료 형식과 서버의 합격 저장 조건은 유지합니다. IR1 이동 완료와 IR2 이동 완료의 전체 제한시간에는 각각 고정·해제 2.5초를 포함해 현장에서 실측해야 합니다. 벨트 이동 제한 타이머는 서보 해제가 끝나 실제 이동을 시작할 때부터 계산합니다.
- 위치·파지 피드백 센서는 추가하지 않았습니다. 완료는 목표 펄스 출력과 시간 기준이며 실제 고정 여부는 현장 시험으로 확인합니다.
- UNO의 `Servo` 라이브러리는 Timer1을 사용합니다. 기존 D9 액추에이터 ENA는 속도 조절 없이 0/255만 사용했으므로, 같은 ON/OFF 동작을 `digitalWrite(LOW/HIGH)`로 유지해 PWM 충돌을 피합니다. 기존 배선은 바꾸지 않습니다.
- Arduino 라이브러리 관리자에서 **Servo 1.3.0**을 설치합니다. 서보 전원은 모델 정격·소비 전류에 맞게 공급하고 전원 GND와 UNO GND를 공통 연결합니다.

## 1. Pi에 설치

ZIP의 최상위 파일·폴더들을 `~/mobot-device`에 풉니다. 기존 폴더에 덮어쓸 때 **기존 config와 journal DB는 보존**하세요. 새 패키지에는 인증키나 운영 DB가 없습니다. 기존 배포에서 옮길 때는 설정과 저널을 보존하고 새 서비스가 같은 저널의 절대 경로를 가리키도록 설정하세요.

```bash
cd ~/mobot-device
python3 -m venv .venv
.venv/bin/python -m pip install -r devices/line_pi/requirements.txt
.venv/bin/python -m devices.line_pi --init-config --config devices/line_pi/config.json
ls -l /dev/serial/by-id/
```

설정 파일은 한 번만 생성합니다. 두 번째 생성은 기존 설정을 덮어쓰지 않고 거절합니다. 생성된 제어 키와 이벤트 키는 서로 다르며 외부에 공유하지 않습니다. 파일을 열어 실제 USB 식별 경로를 `serial_port`에 넣으세요. `/dev/ttyACM0`보다 `/dev/serial/by-id/...`를 권장합니다. USB 권한이 없으면 Pi 사용자를 dialout 그룹에 추가하고 다시 로그인합니다.

## 2. UNO 업로드와 실측 프로필

Arduino IDE에서 RobotWorkSimulation.ino를 열면 같은 폴더의 hardware_profile.h를 함께 사용합니다. 보드는 Arduino Uno, 포트는 실제 UNO 포트를 선택합니다. 이 경로의 v1 펌웨어를 업로드합니다. 업로드 중 Pi 서비스와 시리얼 모니터가 포트를 동시에 열면 안 됩니다.

`hardware_profile.h`에서 다음 값을 실측·검토한 뒤 설정합니다. 현재 0은 권장 운전값이 아니라 미설정 표시입니다.

| 값 | 의미 |
|---|---|
| PUSH_MS / RETRACT_MS | 액추에이터 전진 / 복귀 시간 |
| REVERSAL_MS | 전진 정지 후 역방향 전환 대기 |
| IR1_DELAY_MS / IR2_DELAY_MS | 해당 IR 검출 후 정차 지연. 즉시 정차는 0 |
| TRAVEL_LIMIT_MS | IR 도착을 확인하지 못하면 정지할 최대 이동 시간 |
| HEARTBEAT_LIMIT_MS | Pi의 H 전문이 끊기면 정지·고장 유지할 시간 |
| SENSOR_FILTER_MS | IR 안정 상태 확인 시간 |
| STEP_HALF_PERIOD_US | STEP 반주기. 기존 코드의 80us는 실측 승인값으로 자동 채택하지 않음 |

값과 정방향·센서 극성을 확인한 다음 TIMING_PROFILE_APPROVED를 true로 바꾸고 다시 업로드합니다. WIRING_VERIFIED는 확인받은 배선으로 true입니다. 배선이 달라지면 먼저 수정하세요. 배출 완료의 근거는 TIMER로 기록하며 실제 배출 센서가 있다고 표시하지 않습니다. 기본 코드는 스테퍼 DIR=HIGH, IR 검출=LOW를 기존 코드에서 이어받았습니다.

Pi의 config.json에도 실측 후 `hardware_profile_approved=true`와 다음 초 단위 감시값을 설정합니다.

- heartbeat_interval_seconds: Pi→UNO 생존 신호 간격
- serial_response_timeout_seconds: UNO 회신이 끊겼다고 판단할 시간
- controller_timeout_seconds: 메인 서버가 Pi 상태를 조회하지 않을 때 운전을 보류할 시간

heartbeat 간격은 UNO의 HEARTBEAT_LIMIT_MS보다 짧고, serial_response_timeout_seconds보다 짧아야 합니다. 시리얼·메인 서버 단절을 실제로 시험해 값을 확정해야 합니다. 메인 제어권을 잃으면 Pi가 heartbeat를 중단하고 UNO watchdog이 출력을 정지합니다. 정지 출력은 물리 속도·잔류 이동의 실측과 별개입니다.

## 3. 서로 다른 네트워크에서 연결

기존 공개 ngrok 장비 API는 사용하지 않습니다. 내부 VPN 경로의 HTTPS 또는 암호화된 SSH 터널을 사용합니다. 두 방향 통신이 필요합니다.

- 메인 PC → Pi의 `/device/v1` 명령·조회
- Pi → 메인 PC의 `/api/v1/device-events`

직접 내부 HTTPS로 연결할 때 Pi의 `listen_host`를 VPN 주소로, `tls_certificate`·`tls_private_key`를 실제 인증서 파일로 설정합니다. 메인 PC가 인증서의 발급자를 신뢰해야 합니다. VPN 주소 대역이 기본 사설망 목록 밖이면 Pi와 메인 서버의 internal_networks에 해당 VPN 대역을 명시적으로 추가해야 합니다. Pi의 `server_url`도 내부 메인 서버의 HTTPS 주소로 지정합니다. 자체 서명 인증서를 무조건 무시하는 옵션은 제공하지 않습니다.

SSH로 Pi에 접속할 수 있다면 메인 PC의 LINE 연결 설정을 완료한 뒤, 저장소의 server/mobot 폴더에서 다음을 실행합니다. PI_SSH_ADDRESS를 Pi의 실제 주소로 바꾸고 이 창을 운전 중 유지합니다. Pi SSH 서버의 역방향 포트는 루프백에 바인딩합니다.

~~~powershell
.\scripts\Start-LINE-Tunnel.ps1 -Pi pi@PI_SSH_ADDRESS
~~~

Pi 설정은 listen_host=127.0.0.1, listen_port=8101, server_url=http://127.0.0.1:18000을 사용합니다. 메인 PC의 LINE 주소는 http://127.0.0.1:18101입니다. 스크립트는 PC에 저장한 Pi 설정과 서버 설정의 포트·인증 정보를 대조합니다.

다른 PowerShell에서 연결 상태만 조회할 수 있습니다.

~~~powershell
.\scripts\Start-LINE-Tunnel.ps1 -CheckOnly
~~~

PiApi는 Pi의 API 응답을, UnoOnline은 USB와 v1 시리얼 협상 상태를 표시합니다. UnoOnline이 false라면 Pi의 실측 프로필·USB·UNO 펌웨어·메인 서버 연결 상태를 확인하세요. Pi는 인증된 제어 서버가 연결될 때까지 USB 협상을 시작하지 않습니다.

서버가 다시 연결되면 Pi는 통신 단절 당시 LINE이 대기 상태였는지 저널을 확인합니다. 미완료·실패·미확인 명령과 유지 중인 일시정지가 없고 마지막 배출·이송 회차가 IR2 정차까지 완료됐거나 아직 회차가 없으면, 기존 USB 연결을 닫은 뒤 새 세션으로 v1 협상을 다시 수행합니다. 승인된 프로필과 인증된 서버의 새 요청이 필요하며, 새 UNO 응답을 받기 전에는 온라인으로 표시하지 않습니다. 기록과 완료 이벤트는 보존하며 이전 명령을 재전송하지 않습니다.

배출·IR1 정차 후 아직 끝나지 않은 회차, 구동 중 단절, 프로토콜 오류, UNO가 보고한 오류는 현장 대조 대상으로 유지합니다. 자동 재검사는 LINE 통신 준비를 복구하며 공정 시작·정지 해제·이동 명령을 생성하지 않습니다.

## 4. 메인 PC 설정

Pi의 config.json을 안전한 경로로 메인 PC에 복사한 뒤 저장소의 server/mobot 폴더에서 실행합니다. 이 파일은 인증키가 있으므로 저장소에 올리지 않습니다.

```powershell
& "$env:LOCALAPPDATA\MOBOT\.venv\Scripts\python.exe" scripts/configure_live_line.py --pi-config C:\PRIVATE\pi-config.json --line-url http://127.0.0.1:18101 --cameras 0 1 2 3
```

카메라 번호 0·1·2·3은 사용법 예시입니다. 실제 네 장치와 역할을 대조해서 지정하세요. 카메라 설정을 지금 바꾸지 않으려면 `--cameras`와 숫자를 생략합니다. 설정 도구는 LINE 주소와 두 인증키만 연결하고 기존 ARM·AGV 설정을 보존합니다. 기존 파일이 있으면 같은 위치에 백업합니다. 변경 후 메인 서버를 재시작합니다. 실제 장비 주소를 알 수 없어 현재 운영 설정에 가짜 Pi 주소를 넣지는 않았습니다.

카메라 1 QR과 카메라 4 실시간 영상은 기존 메인 PC OpenCV 경로를 사용합니다. 카메라 2 좌표·카메라 3 부품 판정은 승인된 비전 모듈·보정 프로필이 필요합니다. 카메라를 연결한 것만으로 로봇팔 보정·YOLO 학습이 완료되지는 않습니다.

## 5. 초기 배포와 WPF 운전

가상환경과 장비 설정을 준비한 뒤 설비가 정지한 상태에서 배포 담당자가 **최초 한 번** 부팅 서비스를 등록합니다. 메인 PC에 SSH 접속이 설정되어 있고 패키지를 Pi의 홈 디렉터리 아래 `mobot-device`에 설치했다면, 메인 PC PowerShell에서 실행할 수 있습니다. `PI_SSH_TARGET`을 접속 가능한 실제 `사용자@호스트`로 바꾸세요.

```powershell
ssh -t PI_SSH_TARGET 'bash ~/mobot-device/devices/line_pi/install-service.sh'
```

서비스는 부팅 시 시작하여 서버의 `/device/v1` 요청을 기다립니다. 프로세스에 문제가 생기면 systemd가 다시 시작합니다. 재부팅 시 기존 명령 기록 DB는 보존하며, 모호한 장비 동작은 현장 대조를 요구합니다.

운전자는 메인 PC에서 서버와 WPF를 열고 **제작 수락 → LINE 온라인 및 설비 준비 확인 → 자동 운전 시작**을 실행합니다. 시작·정지·재개는 모두 WPF에서 처리합니다. 설치나 정비 때만 Pi 서비스 관리가 필요합니다. 운전 프로필을 설정하지 않은 동안에는 LINE 준비가 잠기며, 움직임을 시작할 수 없습니다.

## 설치된 LINE 중계기 업데이트

설비를 정지한 뒤 메인 PC PowerShell에서 새 ZIP을 보냅니다. 아래 PI_SSH_ADDRESS는 Pi의 실제 주소입니다. ZIP에는 config.json과 저널 DB가 들어 있지 않습니다.

~~~powershell
$pi = 'pi@PI_SSH_ADDRESS'
scp "$env:LOCALAPPDATA\MOBOT\releases\mobot-line-v1.zip" "${pi}:mobot-device/mobot-line-v1.zip"
ssh -t $pi 'cd ~/mobot-device && unzip -o mobot-line-v1.zip && sudo systemctl restart mobot-line.service && systemctl is-active mobot-line.service'
~~~

## 검증 범위

USB 대역을 통한 명령·완료 증거·중복·순번 조회·정지/해제·재부팅·단절 검사를 수행했습니다. Arduino CLI의 공식 Uno 보드 도구로 잠금 프로필과 별도 임시 운전 분기 빌드를 검사합니다. 임시 빌드 값은 시험 전용이며 패키지에는 포함하지 않습니다. 실제 Pi·UNO·모터·센서·카메라를 연결한 실물 시험은 아직 수행하지 않았습니다.

기준 문서는 GitHub main의 공통 통신 규약·OpenAPI·하드웨어 공정·팀 규약입니다. 문서는 온라인으로 대조했으며 이 패키지에 내려받지 않았습니다.
