"""Dated charts and bounded error details use an immutable, isolated DB snapshot."""
import json
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from io import BytesIO

from pypdf import PdfReader
from orders import connect
from factory_v1.common import dump, uid
from factory_v1.settlement_pdf import render
import test_stock_settlement as stock_fixture


class SettlementDetailsTests(unittest.TestCase):
    def setUp(self):
        self.fixture = stock_fixture.StockSettlementTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_daily_counts_kst_boundaries_deduplication_and_private_fields(self):
        f = self.fixture
        order, cycle, _ = f.waiting()
        with closing(connect(f.path)) as db, db:
            db.execute('UPDATE V1_ORDERS SET created_at=? WHERE order_id=?',
                       ('2026-12-10T15:00:00Z', order['order_id']))
        for kind, stamp in [('ARM_TAUGHT_SEQUENCE_COMPLETED','2026-12-10T16:00:00Z'),
                            ('ARM_STANDBY_AFTER_ASSEMBLY','2026-12-11T16:00:00Z'),
                            ('RECOVERY_REQUIRED','2026-12-10T14:59:59Z'),
                            ('RECOVERY_REQUIRED','2026-12-10T15:00:00Z'),
                            ('QR_UNREADABLE','2026-12-11T15:00:00Z'),
                            ('QR_UNREADABLE','2026-12-12T15:00:00Z')]:
            f.history(order['order_id'],cycle,kind,stamp)
        with closing(connect(f.path)) as db, db:
            db.execute("UPDATE V1_HISTORY SET message=?,extra=? WHERE kind='RECOVERY_REQUIRED'", (
                '관절 응답 확인 실패 <get_angles>', dump(dict(device_id='ARM', error=dict(code='RECONCILE_REQUIRED'),
                  token='must-not-export',customer_phone='must-not-export',nested=dict(password='must-not-export')))))
        response = f.report('2026-12-10T15:00:00Z','2026-12-12T15:00:00Z')
        self.assertEqual(response.status_code,200,response.json)
        report = response.json
        f.validate(report,'OperationReport')
        self.assertEqual(report['daily_activity'], [
            dict(date='2026-12-11',orders_received=1,assembly_completed=1,error_events=1),
            dict(date='2026-12-12',orders_received=0,assembly_completed=0,error_events=1)])
        self.assertEqual(report['error_history_total'],2)
        self.assertEqual(len(report['error_history']),2)
        fault = next(r for r in report['error_history'] if r['kind']=='RECOVERY_REQUIRED')
        self.assertEqual(fault['device_id'],'ARM')
        self.assertEqual(fault['error_code'],'RECONCILE_REQUIRED')
        self.assertNotIn('must-not-export',json.dumps(report))
        self.assertFalse({'phone','company','address'} & fault.keys())
        # The saved report is not rebuilt from later history during PDF download.
        f.history(order['order_id'],cycle,'QR_SAVE_FAILED','2026-12-11T18:00:00Z')
        pdf = f.client.get('/api/v1/settlements/'+report['report_id']+'/pdf',headers=f.super_auth)
        self.assertEqual(pdf.status_code,200)
        text = '\n'.join(page.extract_text() for page in PdfReader(BytesIO(pdf.data)).pages)
        self.assertIn('날짜별 실적 추이',text)
        self.assertIn('전체 2건 중 최신 2건',text)
        self.assertIn('관절 응답 확인 실패 <get_angles>',text)
        self.assertIn('RECONCILE_REQUIRED',text)
        self.assertNotIn('must-not-export',text)

    def test_zero_days_and_latest_detail_limit_keep_full_counts(self):
        f = self.fixture
        order, cycle, _ = f.waiting()
        base = datetime(2026,12,11,tzinfo=timezone.utc)
        for i in range(205):
            f.history(order['order_id'],cycle,'QR_UNREADABLE',(base+timedelta(seconds=i)).isoformat().replace('+00:00','Z'))
        report = f.report('2026-12-10T15:00:00Z','2026-12-12T15:00:00Z').json
        f.validate(report,'OperationReport')
        self.assertEqual(report['error_history_total'],205)
        self.assertEqual(len(report['error_history']),200)
        self.assertEqual(report['error_history'][0]['recorded_at'],'2026-12-11T00:03:24Z')
        self.assertEqual(report['error_history'][-1]['recorded_at'],'2026-12-11T00:00:05Z')
        self.assertEqual(report['daily_activity'][-1]['error_events'],0)
        self.assertEqual(sum(d['error_events'] for d in report['daily_activity']),205)
        pdf = render(report)
        pages = PdfReader(BytesIO(pdf)).pages
        self.assertGreater(len(pages),3)
        self.assertIn('5건을 생략','\n'.join(p.extract_text() for p in pages))

    def test_long_period_monthly_chart_and_legacy_snapshot(self):
        f = self.fixture
        report = f.report('2026-01-01T00:00:00Z','2027-01-01T00:00:00Z').json
        self.assertEqual(len(report['daily_activity']),366)
        text = '\n'.join(p.extract_text() for p in PdfReader(BytesIO(render(report))).pages)
        self.assertIn('월별 합계',text)
        self.assertIn('오류·불합격 기록이 없습니다',text)
        self.assertIn('2026-01',text)
        self.assertIn('2027-01',text)
        for key in ('daily_activity','error_history','error_history_total'):
            report.pop(key)
        f.validate(report,'OperationReport')
        old_text = '\n'.join(p.extract_text() for p in PdfReader(BytesIO(render(report))).pages)
        self.assertIn('이전 조회 스냅샷',old_text)

    def test_multiline_error_details_fit_the_page_without_dropping_words(self):
        f = self.fixture
        order, cycle, _ = f.waiting()
        f.history(order['order_id'],cycle,'RECOVERY_REQUIRED','2026-12-09T00:00:00Z')
        with closing(connect(f.path)) as db, db:
            db.execute("UPDATE V1_HISTORY SET message=?,extra=? WHERE kind='RECOVERY_REQUIRED'", (
                'line\n'*80, dump(dict(device_id='ARM\n\n',error=dict(code='RECONCILE_REQUIRED\n')))))
        report = f.report().json
        self.assertEqual(report['error_history'][0]['message'],'line\n'*80)
        text = '\n'.join(page.extract_text() for page in PdfReader(BytesIO(render(report))).pages)
        self.assertEqual(text.count('line'),80)
        self.assertIn('오류 코드: RECONCILE_REQUIRED',text)
        self.assertIn('장치: ARM',text)


if __name__ == '__main__':
    unittest.main()
