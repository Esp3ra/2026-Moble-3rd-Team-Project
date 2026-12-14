"""Human-confirmed return; never a device command or a stock adjustment."""
from .common import *


def context(db, pallet_id):
    text(pallet_id, 64)
    row = db.execute('SELECT * FROM V1_PALLETS WHERE pallet_id=?', (pallet_id,)).fetchone()
    require(row is not None, '팔레트가 없습니다.', 404, 'NOT_FOUND')
    cycle = db.execute('SELECT cycle_id FROM V1_CYCLES WHERE pallet_id=? AND closed=1 '
                       'ORDER BY rowid DESC LIMIT 1', (pallet_id,)).fetchone()
    occupied=db.execute('SELECT 1 FROM V1_CYCLES WHERE pallet_id=? AND closed=0',(pallet_id,)).fetchone()
    return dict(pallet_id=row['pallet_id'], stage=row['stage'], updated_at=row['updated_at'],
                return_cycle_id=cycle[0] if cycle else None,
                can_return=bool(cycle and row['stage']=='AWAIT_MANUAL_RETURN' and row['cycle_id'] is None and not occupied))


def register(api):
    @api.get('/pallets/<pallet_id>/return')
    @admin()
    def pallet_return_context(pallet_id):
        with transaction() as db:
            if request.args.get('request_id'):
                request_id = identifier(request.args['request_id'])
                row = db.execute('SELECT response FROM V1_REQUESTS WHERE scope=? AND request_id=?',
                                 ('pallet-return:' + g.account['account_id'], request_id)).fetchone()
                require(row is not None, '등록 결과가 없습니다.', 404, 'NOT_FOUND')
                result = json.loads(row[0])
                require(result['pallet_id'] == pallet_id, '요청의 팔레트가 다릅니다.', 409, 'CONFLICT')
                return result
            return context(db, pallet_id)

    @api.post('/pallets/<pallet_id>/return')
    @admin()
    def pallet_return(pallet_id):
        data = object_fields(request.get_json(silent=True),
                             ('request_id', 'return_cycle_id', 'expected_updated_at', 'confirmed'))
        data = dict(data,return_cycle_id=identifier(data['return_cycle_id']),request_id=identifier(data['request_id']))
        utc(data['expected_updated_at'])
        require(data['confirmed'] is True, '실제 회수·재적재 확인이 필요합니다.')
        payload = dict(pallet_id=pallet_id, **data)
        scope = 'pallet-return:' + g.account['account_id']
        with transaction() as db:
            prior = cached(db, scope, data['request_id'], payload)
            if prior: return prior
            before = context(db, pallet_id)
            require(before['stage'] == 'AWAIT_MANUAL_RETURN' and
                    before['return_cycle_id'] == data['return_cycle_id'] and
                    datetime.fromisoformat(before['updated_at'].replace('Z','+00:00')) == datetime.fromisoformat(data['expected_updated_at'].replace('Z','+00:00')),
                    '팔레트 상태·회차가 변경됐습니다. 다시 조회하세요.', 409, 'BAD_TRANSITION', 'QUERY_FIRST')
            occupied = db.execute('SELECT 1 FROM V1_CYCLES WHERE pallet_id=? AND closed=0', (pallet_id,)).fetchone()
            assigned = db.execute('SELECT cycle_id FROM V1_PALLETS WHERE pallet_id=?', (pallet_id,)).fetchone()[0]
            require(not occupied and assigned is None, '진행 회차에 배정된 팔레트입니다.', 409, 'BAD_TRANSITION')
            stamp = now()
            db.execute("UPDATE V1_PALLETS SET stage='READY',updated_at=? WHERE pallet_id=?", (stamp, pallet_id))
            # Keep the older QR registration table consistent; no inventory write.
            db.execute("UPDATE PALLETS SET current_status='READY',updated_at=? WHERE pallet_id=?", (stamp,pallet_id))
            result = dict(request_id=data['request_id'], pallet_id=pallet_id, stage='READY',
                          return_cycle_id=data['return_cycle_id'], updated_at=stamp)
            db.execute('INSERT INTO V1_AUDIT VALUES(?,?,?,?,?)',
                       (uid(), g.account['account_id'], 'PALLET_RETURN', dump(payload), stamp))
            return remember(db, scope, data['request_id'], payload, result)
