# 비정상 종료 후 SQLite 기동 복구

서버 시작 중 `SQLITE_READONLY_ROLLBACK/776` 안내가 나오면 SQLite가 미완료
트랜잭션을 롤백해야 하지만, 운영·모의 DB 범위를 확인하는 읽기 전용 연결에서는
그 쓰기를 할 수 없는 상태입니다. 서버는 원본을 자동 복구하지 않고 시작을 멈춥니다.
`database_scope` 검사를 없애거나, `-journal` 파일을 삭제해 우회하지 않습니다.

이 절차는 **단일 rollback journal DB**만 대상으로 합니다. WAL/SHM, 다중 DB
super-journal, 손상, 권한 오류는 이 도구로 강제 복구하지 않습니다.

## 실행 전 확인

1. 업무 서버와 해당 DB를 사용하는 다른 서버·조회 도구를 모두 종료합니다.
   WPF나 시작 프로그램이 서버를 다시 띄우지 않게 하고, 복구가 끝날 때까지 유지합니다.
   `--confirm-offline`은 이 현장 확인을 기록하는 필수 인자이며, 모든 프로세스를
   자동 탐지하거나 강제 종료했다는 뜻은 아닙니다.
2. 실제 `MOBOT_DB` 경로와 DB 용도를 확인합니다. 운영은 `PRODUCTION`, 별도로 만든
   모의 검증 DB는 `SIMULATION`입니다. 서버 실행 모드 `HARDWARE`와 DB 범위
   `PRODUCTION`을 혼동하지 않습니다. 범위 기록이 없는 기존 DB는 운영으로 취급합니다.
3. 원본 DB와 journal을 보존할 디스크 공간을 확보합니다. 도구는 원본 옆
   `sqlite-recovery-backups/<UTC시각>-<식별자>/`에 **복구 전 DB와 journal**,
   경로·SHA-256·처리 상태를 담은 `manifest.json`을 남깁니다. 복사본에는 주문·계정 등
   운영 데이터가 포함될 수 있으므로 운영 DB와 같은 접근 제한을 유지하고 Git에 넣지 않습니다.

## 명시적 복구

`server/mobot` 폴더에서 기존 서버 가상환경을 사용합니다. 다음 예시는 기본 위치의
운영 DB입니다. 다른 DB를 사용 중이면 `--db`에 확인한 **절대 경로**를 지정합니다.

~~~powershell
& "$env:LOCALAPPDATA\MOBOT\.venv\Scripts\python.exe" -B -m scripts.recover_database --db "$env:LOCALAPPDATA\MOBOT\instance\mobot.sqlite3" --expected-scope PRODUCTION --confirm-offline
~~~

도구는 다음 순서로 처리합니다.

1. DB 형식·sidecar를 확인하고, 읽기 전용 검사에서 실제 오류 776이 발생하는지 확인합니다.
2. 원본 DB와 journal을 함께 보존하고 크기·해시를 대조합니다.
3. 보존본의 별도 작업 복사본에서 SQLite 자체 롤백을 수행하여 예상 범위와
   `PRAGMA integrity_check`를 확인합니다. 범위가 다르면 원본 DB·journal을 그대로 두고 거절합니다.
4. 원본의 파일 식별 정보·크기·해시와 sidecar가 바뀌지 않았는지 다시 확인한 뒤,
   SQLite 쓰기 가능 연결의 실제 조회로 원본을 복구하고 범위·무결성을 재확인합니다.
   연결을 열고 닫기만 해서는 복구가 실행되지 않습니다.

복사본을 열기 전에 [SQLite rollback journal 형식](https://www.sqlite.org/fileformat2.html#the_rollback_journal)에
따라 동기화된 각 구간의 레코드 길이·페이지 번호·체크섬을 검사합니다. 마지막 구간은
아직 동기화되지 않아 헤더 앞 12바이트가 0일 수 있습니다. 그 뒤에 추가 구간이 있거나
구간의 경계가 불분명하면 원본 복구 전에 중단합니다. SQLite 체크섬은 페이지 일부만
검사하므로 손상 의심 시 보존본과 기존 백업을 대조하세요.

원본 journal의 롤백과 정리는 SQLite가 수행합니다. 도구가 원본 journal을 수동으로
삭제하거나 보존본으로 원본을 덮어쓰지 않습니다. 해시 대조는 그 시점까지 관측한
변경을 찾는 것이며, 다른 프로그램이 나중에 실행되는 것을 막지는 못합니다.
원본 복구 시 SQLite 잠금을 얻지 못하면 기다리거나 강제로 풀지 않고 오류로 종료합니다.

## 결과와 다음 단계

- 성공하면 `SQLite 복구 완료`, DB 범위, 무결성 `ok`, 보존 위치가 출력됩니다.
  기존 서버를 다시 시작하고 주문·회차·장비 상태를 확인합니다. 이 도구는 스키마 이전,
  회차 정리, `UNKNOWN`/`FAULT` 삭제, 장비 연결, 명령 재전송, 공정 재개를 하지 않습니다.
- 실패하면 표시된 사유와 보존 위치를 확인합니다. 원본 검증 중 실패할 수도 있으므로
  오류가 났다는 이유만으로 원본이 반드시 복구 전 상태라고 단정하지 않습니다.
  `manifest.json`의 `BACKED_UP`, `ORIGINAL_RECOVERY_STARTED`, `RECOVERED`는 진행 지점이며,
  `ORIGINAL_RECOVERY_STARTED`는 복구 완료 증거가 아닙니다.
- `SQLITE_BUSY`는 다른 DB 사용 프로그램을 종료한 뒤 다시 확인합니다. 범위 불일치는
  경로·용도를 재확인합니다. WAL·손상·권한 오류는 원본과 보존본을 유지한 채 별도 점검합니다.
  journal 삭제, 범위 강제 수정, `immutable=1`로 복구 무시, 운영 DB 초기화는 하지 않습니다.

## 격리 검증

~~~powershell
python -B -m unittest discover -s tests -p test_database_recovery.py -v
~~~

시험은 임시 DB에 실제 비정상 종료 journal을 만들고 정상 기동, 원본 보존, 커밋 데이터
유지와 미커밋 변경 롤백, 양방향 범위 거절, WAL/손상/권한 오류, 원본 외부 변경,
다른 SQLite reader의 잠금으로 인한 복구 거절을 확인합니다. 운영 DB와 장비는 사용하지 않습니다.
