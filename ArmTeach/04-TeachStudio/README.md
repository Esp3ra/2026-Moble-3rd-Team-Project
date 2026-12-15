# 04 · 로봇팔 티칭과 시퀀스 편집기

조립에 필요한 관절 자세를 이름으로 저장하고, 이동·집게 동작을 순서대로 배치해 부품별 작업을 구성하는 프로그램입니다. 예를 들어 팔의 집기와 인출 자세를 등록한 뒤 왼쪽 또는 오른쪽 장착 자세에 연결할 수 있습니다.

## PC에서 편집기 열기

Tkinter가 포함된 Python 3로 이 폴더에서 실행하세요. 데모는 SSH나 로봇을 사용하지 않으며 `.demo.json` 파일에 따로 저장합니다.

```sh
python -B teach_app.py --demo
```

테스트는 다음 명령으로 실행합니다.

```sh
python -B -m unittest discover -s tests
```

## 파일 구성

| 파일 | 역할 |
| --- | --- |
| `teach_app.py` | PC의 자세 등록, 시퀀스 편집 및 실행 화면 |
| `teach_model.py` | 자세와 단계 데이터의 검증 및 저장 처리 |
| `teach_worker.py` | Pi에서 명령을 처리하고 장치 상태와 실행 기록을 관리 |
| `simple_move.py`, `query_transport.py` | 이동과 직렬 응답 처리. 03과 같은 소스를 포함 |

## 실장비 연결에 필요한 설정

PC에는 OpenSSH 클라이언트가 필요합니다. Pi에는 `teach_worker.py`, `teach_model.py`, `simple_move.py`, `query_transport.py`를 한 폴더에 두고, SSH에서 실행되는 `python3` 환경에 `requirements.txt`의 패키지를 설치합니다. `--host`에는 로컬 SSH 설정의 별칭, `--remote`에는 Pi의 `teach_worker.py` 절대 경로를 지정합니다. Pi의 작업 폴더에는 실행 기록 `events.jsonl`을 쓸 수 있어야 합니다.

기본 프로젝트 경로는 `~/MOBOT/assembly-poses.json`이며 `--project`로 바꿀 수 있습니다. 실제 조립 자세와 키는 저장소에서 제외했습니다. 연결 전에 기기와 작업 환경에 맞는 자세 파일을 별도로 확인하세요.
