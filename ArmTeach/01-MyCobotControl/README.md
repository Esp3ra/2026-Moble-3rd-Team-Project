# 01 · 초기 관절 각도 제어기

`src/`의 WinForms 화면과 `backend/robot_bridge.py`가 함께 동작합니다. Windows에서 .NET 10 SDK와 Python 3가 필요합니다. `Setup.ps1`은 `py -3`로 가상환경을 만들고 `app/`에 프로그램을 빌드합니다.

## 장비 없이 확인하기

이 폴더에서 PowerShell로 실행하세요.

```powershell
.\Setup.ps1
.\.venv\Scripts\python.exe -B -m unittest discover -s backend
.\app\MyCobotControl.exe --simulate
```

`Start.cmd`는 일반 실행용입니다. SSH로 서버를 시작하는 기능은 초기 Pi의 `~/mycobot-test` 안에 설치된 `start_server.py`와 제조사 `Server_280.py`의 해시를 확인합니다. 그 당시의 서버 설치본은 포함하지 않았습니다. 02의 서버는 다른 버전이므로 초기 서버 대신 사용하거나 해시 검사를 해제하지 마세요.
