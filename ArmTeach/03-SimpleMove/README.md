# 03 · 단일 좌표 이동 도구

`simple_move.py`는 베이스 기준 플랜지 좌표와 자세를 이름으로 관리합니다. `query_transport.py`는 장비의 조회 응답을 처리합니다. 위치를 하나씩 확인할 때 쓴 도구입니다. 집게 동작까지 묶으려면 [TeachStudio](../04-TeachStudio/)를 사용하세요.

## 장비 없이 확인하기

이 폴더에서 Python 3로 실행합니다. `--help`와 `--list`는 로봇 포트를 열지 않습니다.

```sh
python -B simple_move.py --help
python -B simple_move.py --list
python -B -m unittest discover -s tests
```

기본 저장 파일은 `~/.local/state/mobot/simple-points.json`이며 `--poses`로 지정할 수 있습니다. 좌표 파일은 포함하지 않습니다. 실제 장비에서 사용할 때는 해당 환경에 `python -m pip install -r requirements.txt`로 의존성을 설치해야 합니다. 조회 옵션 없이 시작하면 장비에 연결하므로 오프라인 확인에는 위 명령만 사용하세요.
