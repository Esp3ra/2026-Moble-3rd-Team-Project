"""Isolated SQLite/HTTP cases; no shared DB, accounts, cameras or devices."""
import json
import unittest
from unittest.mock import patch
from datetime import datetime,timedelta,timezone
from io import BytesIO
from pathlib import Path
from pypdf import PdfReader
from jsonschema import Draft202012Validator,FormatChecker
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import test_factory_v1 as baseline
from factory_v1.common import uid, dump
from orders import connect


class StockSettlementTests(unittest.TestCase):
    def setUp(self):
        self.case=baseline.FactoryTests('test_stock_shared_and_public_privacy')
        self.case.setUp();self.addCleanup(self.case.doCleanups)
        self.client=self.case.client;self.path=self.case.path
        self.auth=self.case.auth;self.super_auth=self.case.super_auth

    def waiting(self,pallet='PALLET-01'):
        order,_=self.case.order();cycle=uid();stamp='2026-12-08T15:00:00.000Z'
        with closing(connect(self.path)) as db,db:
            db.execute("INSERT INTO V1_CYCLES(cycle_id,order_id,pallet_id,stage,closed,created_at,updated_at) VALUES(?,?,?,'CLOSED',1,?,?)",(cycle,order['order_id'],pallet,stamp,stamp))
            db.execute("UPDATE V1_PALLETS SET stage='AWAIT_MANUAL_RETURN',cycle_id=NULL,updated_at=? WHERE pallet_id=?",(stamp,pallet))
        return order,cycle,dict(request_id=uid(),return_cycle_id=cycle,expected_updated_at=stamp,confirmed=True)

    def post_return(self,data,pallet='PALLET-01',auth=None):
        return self.client.post('/api/v1/pallets/'+pallet+'/return',json=data,headers=auth or self.auth)

    def test_both_roles_return_once_without_stock_change(self):
        for number,auth in enumerate((self.auth,self.super_auth),1):
            pallet=f'PALLET-0{number}';_,cycle,data=self.waiting(pallet)
            with closing(connect(self.path)) as db:before=list(db.execute('SELECT * FROM V1_STOCK ORDER BY stock_key'))
            self.assertEqual(self.client.get('/api/v1/pallets/'+pallet+'/return',headers=auth).json['return_cycle_id'],cycle)
            response=self.post_return(data,pallet,auth);self.assertEqual(response.status_code,200,response.json)
            self.assertEqual(response.json['stage'],'READY')
            self.assertEqual(self.post_return(data,pallet,auth).json,response.json)
            result=self.client.get('/api/v1/pallets/'+pallet+'/return?request_id='+data['request_id'],headers=auth)
            self.assertEqual(result.json,response.json)
            with closing(connect(self.path)) as db:
                self.assertEqual([tuple(r) for r in before],[tuple(r) for r in db.execute('SELECT * FROM V1_STOCK ORDER BY stock_key')])
                self.assertEqual(db.execute("SELECT COUNT(*) FROM V1_AUDIT WHERE action='PALLET_RETURN' AND json_extract(body,'$.pallet_id')=?",(pallet,)).fetchone()[0],1)

    def test_confirmation_state_revision_cycle_and_auth_rejected(self):
        _,_,data=self.waiting()
        self.assertEqual(self.client.post('/api/v1/pallets/PALLET-01/return',json=data).status_code,401)
        self.assertEqual(self.post_return(dict(data,confirmed=False)).status_code,400)
        self.assertEqual(self.post_return(dict(data,confirmed=1)).status_code,400)
        self.assertEqual(self.post_return(dict(data,expected_updated_at='2026-12-08T15:00:01.000Z')).status_code,409)
        self.assertEqual(self.post_return(dict(data,return_cycle_id=uid())).status_code,409)
        with closing(connect(self.path)) as db,db:db.execute("UPDATE V1_PALLETS SET stage='READY' WHERE pallet_id='PALLET-01'")
        self.assertEqual(self.post_return(data).status_code,409)

    def test_active_assignment_and_reused_pallet_do_not_change(self):
        order,cycle,data=self.waiting()
        with closing(connect(self.path)) as db,db:db.execute("UPDATE V1_PALLETS SET cycle_id=? WHERE pallet_id='PALLET-01'",(cycle,))
        self.assertEqual(self.post_return(data).status_code,409)
        with closing(connect(self.path)) as db,db:db.execute("UPDATE V1_PALLETS SET cycle_id=NULL WHERE pallet_id='PALLET-01'")
        self.assertEqual(self.post_return(data).status_code,200)
        with closing(connect(self.path)) as db,db:db.execute("UPDATE V1_PALLETS SET stage='ASSEMBLING',cycle_id=? WHERE pallet_id='PALLET-01'",(cycle,))
        self.assertEqual(self.post_return(data).status_code,200) # Replay result, no second state transition.
        with closing(connect(self.path)) as db:self.assertEqual(db.execute("SELECT stage FROM V1_PALLETS WHERE pallet_id='PALLET-01'").fetchone()[0],'ASSEMBLING')
        self.assertEqual(self.post_return(dict(data,return_cycle_id=uid())).status_code,409)

    def test_concurrent_duplicate_and_conflicting_return(self):
        _,_,data=self.waiting()
        def run(body):
            with self.case.app.test_client() as client:
                return client.post('/api/v1/pallets/PALLET-01/return',json=body,headers=self.auth).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:self.assertEqual(list(pool.map(run,[data,data])),[200,200])
        self.assertEqual(self.post_return(dict(data,request_id=uid())).status_code,409)

    def test_previous_closed_cycle_cannot_return_a_reused_pallet(self):
        order,old_cycle,data=self.waiting();new_cycle=uid()
        with closing(connect(self.path)) as db,db:
            # Same timestamp does not permit an ABA return against an older cycle.
            db.execute("INSERT INTO V1_CYCLES(cycle_id,order_id,pallet_id,stage,closed,created_at,updated_at) VALUES(?,?,'PALLET-01','CLOSED',1,?,?)",
                       (new_cycle,order['order_id'],data['expected_updated_at'],data['expected_updated_at']))
        self.assertEqual(self.post_return(data).status_code,409)
        self.assertEqual(self.post_return(dict(data,return_cycle_id=new_cycle)).status_code,200)

    def report(self,start='2026-12-08T15:00:00Z',end='2026-12-09T15:00:00Z',auth=None):
        return self.client.post('/api/v1/settlements/query',json=dict(from_utc=start,to_utc=end,report_kind='OPERATIONS'),headers=auth or self.super_auth)

    def validate(self,data,definition):
        schema=json.loads((Path(__file__).parents[1]/'factory_v1/stock_operations.schema.json').read_text(encoding='utf-8'))
        schema['$ref']='#/$defs/'+definition
        Draft202012Validator(schema,format_checker=FormatChecker()).validate(data)

    def test_feature_contract_and_actual_indeterminate_verdict(self):
        order,cycle,data=self.waiting();oid=order['order_id']
        context=self.client.get('/api/v1/pallets/PALLET-01/return',headers=self.auth)
        self.validate(context.json,'ReturnContext');self.assertTrue(context.json['can_return'])
        self.validate(data,'ReturnRequest');self.validate(self.post_return(data).json,'ReturnReceipt')
        inspection=uid();self.history(oid,cycle,'INSPECTION_INDETERMINATE','2026-12-09T01:00:00Z',inspection)
        response=self.report();self.validate(response.json,'OperationReport')
        values={m['key']:m['value'] for m in response.json['metrics']}
        self.assertEqual(values['inspection_unknown'],1)
        self.assertEqual(response.headers['X-Mobot-Feature-Contract'],'stock-operations-v1')
        self.assertEqual(self.client.post('/api/v1/settlements/query',json=[],headers=self.super_auth).status_code,400)

    def history(self,order,cycle,kind,stamp,inspection=None):
        with closing(connect(self.path)) as db,db:
            db.execute('INSERT INTO V1_HISTORY VALUES(?,?,?,?,?,?,?,?,?,?)',(uid(),order,cycle,None,inspection,stamp,'CLOSED',kind,'시험',dump({})))

    def test_occurrence_period_kst_boundaries_and_attempt_counts(self):
        order,cycle,_=self.waiting();oid=order['order_id']
        with closing(connect(self.path)) as db,db:
            db.execute('UPDATE V1_ORDERS SET created_at=?,dispatch_station=3 WHERE order_id=?',('2026-12-08T15:00:00Z',oid))
        for kind in ['DISPENSE_REQUESTED','DISPENSE_REQUESTED','ARM_TAUGHT_SEQUENCE_COMPLETED','UNLOAD_FINISHED','STANDBY_RETURNED','QR_UNREADABLE']:
            self.history(oid,cycle,kind,'2026-12-09T00:00:00.000Z')
        self.history(oid,cycle,'QR_SAVE_FAILED','2026-12-09T15:00:00Z') # Exclusive upper bound.
        self.history(oid,cycle,'RECOVERY_REQUIRED','2026-12-08T14:59:59.999Z')
        first,second=uid(),uid()
        with closing(connect(self.path)) as db,db:
            db.execute('INSERT INTO V1_INSPECTIONS(inspection_id,cycle_id,order_id,attempt_number) VALUES(?,?,?,1)',(first,cycle,oid))
            db.execute('INSERT INTO V1_INSPECTIONS(inspection_id,cycle_id,order_id,attempt_number,previous_inspection_id) VALUES(?,?,?,2,?)',(second,cycle,oid,first))
        self.history(oid,cycle,'INSPECTION_PART_MISSING','2026-12-09T01:00:00Z',first)
        self.history(oid,cycle,'INSPECTION_PASS','2026-12-09T02:00:00Z',second)
        self.history(oid,cycle,'INSPECTION_PASS','2026-12-09T02:00:00Z',second)
        response=self.report();self.assertEqual(response.status_code,200,response.json)
        values={r['key']:r['value'] for r in response.json['metrics']}
        for key in ['orders_received','production_started','assembly_completed','unloaded','returned','qr_unreadable','inspection_pass','inspection_missing','reinspection']:
            self.assertEqual(values[key],1,key)
        self.assertEqual(values['inspections'],2)
        self.assertEqual(values['qr_save_failed'],0);self.assertEqual(values['faults'],0)
        self.assertEqual(response.json['daily_orders'],[dict(date='2026-12-09',count=1)])
        self.assertEqual(response.json['hubs'],[dict(destination=3,count=1)])
        self.assertNotIn('sales_krw',response.json)

    def test_permissions_empty_results_period_and_legacy_contract(self):
        self.assertEqual(self.report(auth=self.auth).status_code,403)
        response=self.report();self.assertEqual(response.status_code,200,response.json)
        self.assertTrue(all(m['value']==0 for m in response.json['metrics']))
        self.assertEqual(self.report(end='2026-12-08T15:00:00Z').status_code,422)
        self.assertEqual(self.report(start='2026-01-01T00:00:00Z',end='2028-01-01T00:00:00Z').status_code,422)
        self.assertEqual(self.report(start='2026-12-08Z').status_code,400)
        old=self.client.post('/api/v1/settlements/query',json=dict(from_utc='2026-01-01T00:00:00Z',to_utc='2027-01-01T00:00:00Z'),headers=self.super_auth)
        self.assertEqual(old.status_code,503)

    def test_cancellation_recorded_once_and_immutable_pdf_snapshot(self):
        order,_=self.case.order();oid=order['order_id'];data=dict(request_id=uid())
        path='/api/v1/orders/'+oid+'/cancel'
        self.assertEqual(self.client.post(path,json=data,headers=self.auth).status_code,200)
        self.assertEqual(self.client.post(path,json=dict(request_id=uid()),headers=self.auth).status_code,200)
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM V1_HISTORY WHERE kind='ORDER_CANCELLED'").fetchone()[0],1)
        report=self.report();rid=report.json['report_id']
        self.history(oid,None,'RECOVERY_REQUIRED','2026-12-09T00:00:00Z')
        pdf=self.client.get('/api/v1/settlements/'+rid+'/pdf',headers=self.super_auth)
        self.assertEqual(pdf.status_code,200,pdf.get_data()[:200]);self.assertTrue(pdf.data.startswith(b'%PDF-'))
        parsed=PdfReader(BytesIO(pdf.data))
        self.assertIn('MOBOT 공정 실적 보고서',parsed.pages[0].extract_text())
        self.assertIn(rid,parsed.pages[0].extract_text())
        fonts=[font.get_object() for page in parsed.pages for font in page['/Resources']['/Font'].get_object().values()]
        self.assertTrue(any('/FontFile2' in font.get('/FontDescriptor',{}).get_object() for font in fonts if '/FontDescriptor' in font))
        with closing(connect(self.path)) as db:
            saved=json.loads(db.execute('SELECT body FROM V1_OPERATION_REPORTS WHERE report_id=?',(rid,)).fetchone()[0])
        self.assertEqual(saved,report.json)
        self.assertEqual(self.client.get('/api/v1/settlements/'+rid+'/pdf',headers=self.auth).status_code,403)
        self.assertEqual(self.client.get('/api/v1/settlements/'+uid()+'/pdf',headers=self.super_auth).status_code,404)

    def test_pdf_pagination_actor_and_missing_font(self):
        start=datetime(2026,1,1,tzinfo=timezone.utc)
        with closing(connect(self.path)) as db,db:
            for i in range(300):
                stamp=(start+timedelta(days=i)).isoformat().replace('+00:00','Z')
                db.execute('INSERT INTO V1_ORDERS(order_id,internal_number,company,phone,address,spec,payment_method,target_station,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                           (uid(),1000+i,'격리 PDF 시험','test','서울',dump(dict(target_head_id='H1',target_arm_l_id='L1',target_arm_r_id='R1')),'card',3,stamp,stamp))
            db.execute('INSERT INTO ACCOUNTS(role_id,login_id,name,password_hash) VALUES(1,?,?,?)',('other-report','다른 관리자',baseline.HASH))
        response=self.report('2026-01-01T00:00:00Z','2027-01-01T00:00:00Z')
        rid=response.json['report_id'];path='/api/v1/settlements/'+rid+'/pdf'
        pdf=self.client.get(path,headers=self.super_auth)
        self.assertEqual(pdf.status_code,200)
        parsed=PdfReader(BytesIO(pdf.data));self.assertGreater(len(parsed.pages),3)
        self.assertIn('2026-01-01',''.join(page.extract_text() for page in parsed.pages))
        other=self.client.post('/api/v1/auth/login',json=dict(login_id='other-report',password='test')).json['token']
        self.assertEqual(self.client.get(path,headers={'Authorization':'Bearer '+other}).status_code,404)
        with patch('factory_v1.settlement_pdf.Path.is_file',return_value=False):
            self.assertEqual(self.client.get(path,headers=self.super_auth).status_code,503)


if __name__=='__main__':unittest.main()
