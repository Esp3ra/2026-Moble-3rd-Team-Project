"""Run from server/mobot: python -B -m scripts.recover_database --help."""
import argparse
from pathlib import Path
import sys

from database_recovery import DatabaseRecoveryError, SCOPES, recover_hot_journal


def main(argv=None):
    parser = argparse.ArgumentParser(description='서버 종료 후 지정한 SQLite hot journal만 명시적으로 복구합니다.')
    parser.add_argument('--db', type=Path, required=True, help='기존 DB의 절대 경로')
    parser.add_argument('--expected-scope', choices=SCOPES, required=True)
    parser.add_argument('--confirm-offline', action='store_true', required=True,
                        help='서버와 이 DB를 사용하는 모든 프로그램을 종료했음')
    args = parser.parse_args(argv)
    try:
        result = recover_hot_journal(args.db, args.expected_scope, confirmed_offline=args.confirm_offline)
    except DatabaseRecoveryError as error:
        print(str(error), file=sys.stderr)
        return 2
    print(f"SQLite 복구 완료 · 범위 {result['scope']} · 무결성 ok · DB {result['database']}")
    print(f"원본 DB·journal 보존 위치: {result['backup']}")
    print('서버를 다시 시작한 뒤 회차·장비 상태를 별도로 확인하세요. 공정을 자동 재개하지 않았습니다.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
