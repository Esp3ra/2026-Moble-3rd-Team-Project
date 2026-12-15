# 02 · 관절 미세 조정과 비전 실험

`app.py`에서 카메라와 관절 상태를 확인하고 `manual.py`에서 J1~J6를 조정합니다. `fine_jog.py`와 `continuous_jog.py`에는 미세 이동과 연속 이동 처리가 있습니다.

## Windows에서 화면 확인하기

Tkinter가 포함된 Python 3와 `python` 명령이 필요합니다. 이 폴더에서 `Setup.ps1`을 실행하면 가상환경 생성, 패키지 설치, 단위 테스트가 진행됩니다.

```powershell
.\Setup.ps1
.\Start-Manual.cmd
```

`Start-Manual.cmd`는 미세 조정 탭을 열고 `Start.cmd`는 기본 화면을 엽니다. 장비 없이 확인할 때는 **모의장치**를 유지하세요. `Start-Temperature-Check.cmd`는 실장비 진단용입니다.

## 테스트와 Pi 보조 코드

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests
```

`tests/test_thermal_feedback.py` 중 3개는 별도 보관한 원본 기록을 읽습니다. `test-artifacts/`에 해당 기록이 없을 때는 그 검사만 건너뜁니다.

`pi-recovery/`는 당시 Pi에서 사용한 TCP 브리지 보조 코드입니다. PC 화면과 단위 테스트에는 제조사 서버가 필요하지 않습니다. 브리지를 별도로 구성하는 경우 [제조사 Server_280.py](https://github.com/elephantrobotics/pymycobot/blob/main/demo/Server_280.py)가 필요합니다. 원본은 이 폴더에 재배포하지 않습니다. 당시 사용한 파일의 SHA-256은 아래와 같습니다. 링크의 최신 버전은 달라질 수 있습니다.

```text
58668451bb6260b673f3f2df146df993b05e9902a78d6da68f487d6009d11cb3
```
