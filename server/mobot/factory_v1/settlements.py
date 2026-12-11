"""Bounded operations reports with immutable query snapshots (no monetary data)."""
from datetime import timedelta
from .common import *

POLICY = 'operations-events-kst-v1'
KST = timezone(timedelta(hours=9))
ERROR_KINDS = ('RECOVERY_REQUIRED', 'QR_UNREADABLE', 'QR_SAVE_FAILED',
               'INSPECTION_PART_MISSING', 'INSPECTION_MISMATCH', 'INSPECTION_INDETERMINATE', 'INSPECTION_UNKNOWN')
ERROR_HISTORY_LIMIT = 200
METRICS = (
    ('orders_received', '접수 주문', '건'), ('orders_cancelled', '취소 기록', '건'),
    ('production_started', '생산 시작 회차', '회차'), ('assembly_completed', '조립 동작 완료 회차', '회차'),
    ('inspections', '검사 시도', '회'), ('inspection_pass', '검사 합격', '회'),
    ('inspection_missing', '부품 누락 판정', '회'), ('inspection_mismatch', '오장착·불일치 판정', '회'),
    ('inspection_unknown', '판정 보류', '회'), ('reinspection', '재검사 시도', '회'),
    ('rework_requested', '재작업 요청', '회'), ('unloaded', '하역 완료 회차', '회차'),
    ('returned', 'AGV 복귀 완료 회차', '회차'), ('faults', '복구 필요 발생', '건'),
    ('qr_unreadable', 'QR 판독 실패', '건'), ('qr_save_failed', 'QR 배정 저장 실패', '건'))


def period(data, max_days=366):
    utc(data['from_utc']); utc(data['to_utc'])
    try:
        start = datetime.fromisoformat(data['from_utc'].replace('Z', '+00:00'))
        end = datetime.fromisoformat(data['to_utc'].replace('Z', '+00:00'))
    except ValueError:
        raise Fault(400, 'BAD_REQUEST', '조회 시각 형식을 확인하세요.')
    require(start.tzinfo is not None and end.tzinfo is not None and
            start.utcoffset()==timedelta(0) and end.utcoffset()==timedelta(0), 'UTC 시각이 필요합니다.')
    require(start < end and (max_days is None or end-start <= timedelta(days=max_days)), '조회 기간은 최대 366일이며 종료가 시작보다 뒤여야 합니다.', 422, 'CONFLICT')
    return start, end


def query(data):
    object_fields(data, ('from_utc', 'to_utc'), ('report_kind',))
    # The existing monetary DTO is not filled with invented zero prices.
    if 'report_kind' not in data:
        period(data, max_days=None)
        raise Fault(503, 'DEVICE_UNAVAILABLE', '금액 결산은 미제공입니다. 공정 실적 보고서를 선택하세요.', 'OPERATOR')
    require(data['report_kind'] == 'OPERATIONS', '지원하지 않는 결산 유형입니다.')
    start, end = period(data)
    bounds = (start.isoformat(), end.isoformat())
    where = 'julianday(recorded_at)>=julianday(?) AND julianday(recorded_at)<julianday(?)'
    with transaction() as db:
        orders = db.execute('SELECT COUNT(*) FROM V1_ORDERS WHERE julianday(created_at)>=julianday(?) '
                            'AND julianday(created_at)<julianday(?)', bounds).fetchone()[0]
        # Group in SQLite rather than loading the full history into application memory.
        kinds = {r['kind']: r['n'] for r in db.execute(
            f'''SELECT kind,COUNT(*) n FROM V1_HISTORY WHERE {where} AND kind IN
            ('ORDER_CANCELLED','REWORK_REQUESTED','RECOVERY_REQUIRED','QR_UNREADABLE','QR_SAVE_FAILED') GROUP BY kind''', bounds)}
        def cycles(*names):
            return db.execute(f'SELECT COUNT(DISTINCT cycle_id) FROM V1_HISTORY WHERE {where} '
                              f'AND kind IN({",".join("?" for _ in names)})', (*bounds, *names)).fetchone()[0]
        inspection_where = f'''{where} AND h.inspection_id IS NOT NULL
          AND h.kind IN ('INSPECTION_PASS','INSPECTION_PART_MISSING','INSPECTION_MISMATCH','INSPECTION_INDETERMINATE','INSPECTION_UNKNOWN')'''
        attempts = db.execute(f'SELECT COUNT(DISTINCT h.inspection_id) FROM V1_HISTORY h WHERE {inspection_where}', bounds).fetchone()[0]
        repeats = db.execute(f'''SELECT COUNT(DISTINCT h.inspection_id) FROM V1_HISTORY h
            JOIN V1_INSPECTIONS i ON i.inspection_id=h.inspection_id WHERE {inspection_where} AND i.attempt_number>1''', bounds).fetchone()[0]
        verdicts = {r[0]: r[1] for r in db.execute(f'''SELECT h.kind,COUNT(DISTINCT h.inspection_id)
            FROM V1_HISTORY h WHERE {inspection_where} GROUP BY h.kind''', bounds)}
        totals = dict(orders_received=orders, orders_cancelled=kinds.get('ORDER_CANCELLED', 0),
                      production_started=cycles('DISPENSE_REQUESTED'),
                      assembly_completed=cycles('ARM_STANDBY_AFTER_ASSEMBLY','ARM_TAUGHT_SEQUENCE_COMPLETED'),
                      inspections=attempts, inspection_pass=verdicts.get('INSPECTION_PASS', 0),
                      inspection_missing=verdicts.get('INSPECTION_PART_MISSING', 0),
                      inspection_mismatch=verdicts.get('INSPECTION_MISMATCH', 0),
                      inspection_unknown=verdicts.get('INSPECTION_INDETERMINATE',0)+verdicts.get('INSPECTION_UNKNOWN', 0), reinspection=repeats,
                      rework_requested=kinds.get('REWORK_REQUESTED', 0), unloaded=cycles('UNLOAD_FINISHED'),
                      returned=cycles('STANDBY_RETURNED'), faults=kinds.get('RECOVERY_REQUIRED', 0),
                      qr_unreadable=kinds.get('QR_UNREADABLE', 0), qr_save_failed=kinds.get('QR_SAVE_FAILED', 0))
        hubs = [dict(destination=r[0], count=r[1]) for r in db.execute(f'''SELECT CASE WHEN o.dispatch_station IN(3,4,5,6,7) THEN o.dispatch_station END station,COUNT(DISTINCT h.cycle_id)
            FROM V1_HISTORY h JOIN V1_ORDERS o ON o.order_id=h.order_id
            WHERE {where} AND h.kind='UNLOAD_FINISHED' GROUP BY station ORDER BY station''', bounds)]
        errors = [dict(kind=r['kind'], count=r['n']) for r in db.execute(f'''SELECT kind,COUNT(*) n
            FROM V1_HISTORY WHERE {where} AND kind IN ('RECOVERY_REQUIRED','QR_UNREADABLE','QR_SAVE_FAILED',
            'INSPECTION_PART_MISSING','INSPECTION_MISMATCH','INSPECTION_INDETERMINATE','INSPECTION_UNKNOWN') GROUP BY kind ORDER BY kind''', bounds)]
        days = [dict(date=r[0], count=r[1]) for r in db.execute('''SELECT date(created_at,'+9 hours'),COUNT(*)
            FROM V1_ORDERS WHERE julianday(created_at)>=julianday(?) AND julianday(created_at)<julianday(?)
            GROUP BY date(created_at,'+9 hours') ORDER BY 1''', bounds)]
        # Count a completed cycle once, on its first completion recorded inside this report.
        assembly_days = dict(db.execute(f'''SELECT date(completed_at,'+9 hours'),COUNT(*) FROM (
            SELECT MIN(julianday(recorded_at)) completed_at FROM V1_HISTORY WHERE {where}
            AND kind IN ('ARM_STANDBY_AFTER_ASSEMBLY','ARM_TAUGHT_SEQUENCE_COMPLETED')
            AND cycle_id IS NOT NULL GROUP BY cycle_id) GROUP BY 1''', bounds))
        error_filter = ','.join('?' for _ in ERROR_KINDS)
        error_days = dict(db.execute(f'''SELECT date(recorded_at,'+9 hours'),COUNT(*)
            FROM V1_HISTORY WHERE {where} AND kind IN ({error_filter}) GROUP BY 1''', (*bounds, *ERROR_KINDS)))
        order_days = {row['date']: row['count'] for row in days}
        activity = []
        day, last_day = start.astimezone(KST).date(), (end-timedelta(microseconds=1)).astimezone(KST).date()
        while day <= last_day:
            key = day.isoformat()
            activity.append(dict(date=key, orders_received=order_days.get(key, 0),
                                 assembly_completed=assembly_days.get(key, 0), error_events=error_days.get(key, 0)))
            day += timedelta(days=1)
        # Keep the snapshot bounded; never export arbitrary extra payloads or customer data.
        error_history = []
        for row in db.execute(f'''SELECT h.record_id,h.recorded_at,h.kind,h.stage,h.message,h.cycle_id,
            h.command_id,h.extra,o.internal_number FROM V1_HISTORY h
            JOIN V1_ORDERS o ON o.order_id=h.order_id WHERE {where} AND h.kind IN ({error_filter})
            ORDER BY julianday(h.recorded_at) DESC,h.record_id DESC LIMIT ?''', (*bounds, *ERROR_KINDS, ERROR_HISTORY_LIMIT)):
            try:
                extra = json.loads(row['extra'])
            except (ValueError, TypeError):
                extra = {}
            extra = extra if isinstance(extra, dict) else {}
            error = extra.get('error')
            error = error if isinstance(error, dict) else {}
            def short(value, limit):
                return value[:limit] if isinstance(value, str) else None
            error_history.append(dict(record_id=row['record_id'], recorded_at=row['recorded_at'], kind=row['kind'],
                stage=row['stage'], message=row['message'][:400], order_number=row['internal_number'],
                cycle_id=row['cycle_id'], command_id=row['command_id'],
                device_id=short(extra.get('device_id'), 32), error_code=short(error.get('code'), 80)))
        legacy_cancelled = db.execute("SELECT COUNT(*) FROM V1_ORDERS o WHERE factory_status='CANCELLED' "
            "AND NOT EXISTS(SELECT 1 FROM V1_HISTORY h WHERE h.order_id=o.order_id AND h.kind='ORDER_CANCELLED')").fetchone()[0]
        result = dict(report_id=uid(), report_kind='OPERATIONS', policy_version=POLICY, timezone='Asia/Seoul',
                      environment=current_app.config['V1_MODE'],
                      from_utc=start.isoformat(timespec='milliseconds').replace('+00:00','Z'),
                      to_utc=end.isoformat(timespec='milliseconds').replace('+00:00','Z'), generated_at=now(),
                      metrics=[dict(key=k, label=label, unit=unit, value=totals[k]) for k,label,unit in METRICS],
                      hubs=hubs, errors=errors, daily_orders=days, daily_activity=activity,
                      error_history=error_history, error_history_total=sum(error_days.values()),
                      notes=['기간은 시작 포함·종료 제외이며 각 접수·처리 기록 시각을 한국시간으로 표시합니다.',
                             '검사는 시도별 집계입니다. 재검사·불합격·합격을 서로 다른 제품 수로 더하지 않습니다.',
                             '조립 동작 완료는 물리적 조립 합격을 뜻하지 않습니다. 장비 결과의 서버 기록 시각 기준입니다.',
                             f'정확한 취소 시각 기록이 없는 과거 주문 {legacy_cancelled}건은 취소 발생 집계에서 제외합니다.',
                             '판매금액·원가·손익은 집계하지 않습니다.',
                             '날짜별 그래프는 접수 주문(건), 조립 동작 완료(회차), 오류·불합격 기록(건)을 구분해 표시합니다.',
                             f'오류 상세는 조회 기간의 최신 {ERROR_HISTORY_LIMIT}건까지이며, 분류별 합계와 그래프는 전체 기록을 집계합니다.'])
        db.execute('INSERT INTO V1_OPERATION_REPORTS VALUES(?,?,?,?)',
                   (result['report_id'], g.account['account_id'], result['generated_at'], dump(result)))
        return result


def register(api):
    @api.get('/settlements/<report_id>/pdf')
    @admin(True)
    def settlement_pdf(report_id):
        identifier(report_id)
        with transaction() as db:
            row = db.execute('SELECT body FROM V1_OPERATION_REPORTS WHERE report_id=? AND actor=?',
                             (report_id, g.account['account_id'])).fetchone()
        require(row is not None, '본인이 조회한 결산 결과가 없습니다.', 404, 'NOT_FOUND')
        from .settlement_pdf import render
        from flask import Response
        response = Response(render(json.loads(row[0])), mimetype='application/pdf')
        response.headers['Content-Disposition'] = f'attachment; filename="mobot-operations-{report_id}.pdf"'
        response.headers['X-Mobot-Report-Id'] = report_id
        return response
