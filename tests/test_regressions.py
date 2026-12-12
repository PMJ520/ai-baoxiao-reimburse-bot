"""使用临时数据库与原件的报销流程回归测试，不连接 IM/OCR/模型服务。"""
import hashlib
import json
import logging
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock
from pdf_fixture import pdf_bytes

# 导入配置前固定隔离目录，避免接触开发者的真实数据库。
_BOOT = tempfile.TemporaryDirectory(prefix='expense-hub-tests-')
os.environ['DATA_DIR'] = _BOOT.name
os.environ['API_TOKEN'] = 'regression-api-token'
os.environ['ADMIN_PASSWORD'] = 'old-password'
os.environ.pop('DB_URL', None)

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from PIL import Image
from sqlalchemy import select

from app.config import settings
from app.db import base as DB, models as M
from app.services import batch as B, export as EX, review as RV, ingest, dedup, settings_store as ST
from app.pipeline import matcher as MT, parsers
from app.admin import auth
from app.main import app
from app.conversation import handlers as H, state as S

logging.disable(logging.CRITICAL)


class Channel:
    name = 'feishu'
    def __init__(self): self.messages = []
    def send_text(self, *args): self.messages.append(args)
    def send_file(self, *args): self.messages.append(args)
    def send_post(self, *args): self.messages.append(args)


class RegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='expense-hub-case-')
        object.__setattr__(settings, 'data_dir', Path(self.tmp.name))
        self.engine = DB._make_engine()
        DB.engine = self.engine
        DB.SessionLocal.configure(bind=self.engine)
        DB.init_db()
        self.s = DB.SessionLocal()
        self.now = datetime(2026, 7, 1, 9)
        self.counter = 0

    def tearDown(self):
        self.s.close()
        self.engine.dispose()
        self.tmp.cleanup()

    def document(self, amount=10, when='default', kind=M.KIND_PAYMENT, parsed=None, status=M.ST_PARSED):
        self.counter += 1
        filename = f'file-{self.counter}.png' if kind == M.KIND_PAYMENT else f'file-{self.counter}.pdf'
        path = settings.blob_dir / filename
        if kind == M.KIND_PAYMENT: Image.new('RGB', (12, 20), 'white').save(path)
        else: path.write_bytes(pdf_bytes(label=f'Document {self.counter}'))
        d = M.Document(sha256=hashlib.sha256(str(self.counter).encode()).hexdigest(),
            filename=filename, rel_path=filename, kind=kind, status=status, amount=amount,
            occurred_at=self.now if when == 'default' else when, parsed=parsed or {})
        self.s.add(d); self.s.commit()
        return d

    def trips(self, n, when=None):
        start = when or self.now
        rows = [{'n':i+1, 'time':(start+timedelta(hours=i, minutes=5)).strftime('%Y-%m-%d %H:%M'),
                 'amt':10, 'route':f'A{i} → B{i}'} for i in range(n)]
        return self.document(None, kind=M.KIND_ITINERARY, parsed={'rows':rows, 'total':n*10})

    def batch(self):
        return B.create_batch(self.s, self.now-timedelta(days=1), self.now+timedelta(days=4))[0]

    def ready(self, batch):
        RV.decide(self.s, batch, [i.seq for i in batch.items], 'include')
        for it in batch.items: it.detail='出差交通'; it.category='交通费'
        batch.requester=batch.handler='测试'
        self.s.commit()
        return batch

    def test_chinese_and_abbreviated_date_ranges_keep_all_months(self):
        for text in ['09月01日到11月30日', '9月1号至11月30号', '09月01到11月30',
                     '09-01 至 11-30', '09/01～11/30', '2026年09月01日至11月30日',
                     '2026-09-01 到 2026-11-30', '2026/09/01 - 11/30']:
            with self.subTest(text=text):
                p=S.parse_period(text,datetime(2026,12,10))
                self.assertEqual(p,[datetime(2026,9,1),datetime(2026,11,30,23,59,59,999999)])
        self.assertEqual(S.parse_period('2025年12月1日到2026年2月28日',self.now),
                         [datetime(2025,12,1),datetime(2026,2,28,23,59,59,999999)])

    def test_month_periods_remain_supported_with_explicit_year(self):
        for text in ['9-11月', '9月到11月', '2026年9月至11月']:
            with self.subTest(text=text):
                self.assertEqual(S.parse_period(text,self.now),
                    [datetime(2026,9,1),datetime(2026,11,30,23,59,59,999999)])
        self.assertEqual(S.parse_period('整理2024年2月报销',self.now),
            [datetime(2024,2,1),datetime(2024,2,29,23,59,59,999999)])
        self.assertEqual(S.parse_period('7 月',self.now)[0],datetime(2026,7,1))

    def test_invalid_period_does_not_throw_or_fall_back_to_first_month(self):
        for text in ['9月31日到11月30日', '11月30日到9月1日', '11月到9月',
                     '13月', '0月', '2026-02-29 至 2026-11-30', '9月1日到11月',
                     '9月1到11', '9月到未知', '9月1日', '整理报销', None]:
            with self.subTest(text=text):
                self.assertIsNone(S.parse_period(text,self.now))

    def test_reported_september_november_payments_are_not_limited_to_september(self):
        amounts={9:[152.4,32.6,71.06,174.3,162.3,32.1,36.9,85.8],
                 10:[36.5,79.2,56.7,33.9,88.9,135.5,24.1,23.9],
                 11:[166,90.1,29.1,101.3,26.5,141.6,35.1,151.5,38.5,31.5,165.2]}
        for month,values in amounts.items():
            for day,value in enumerate(values,1):
                self.document(value,datetime(2026,month,day,12))
        self.document(151.6,datetime(2026,8,27,21,22))
        self.document(999,datetime(2026,12,1))
        for value in [991.1,493.86,221.7]:
            self.document(value,datetime(2026,12,9),kind=M.KIND_INVOICE)
        period=S.parse_command('整理09月01日到11月30日的报销',datetime(2026,12,10))['period']
        full,rec=B.create_batch(self.s,*period)
        september,old=B.create_batch(self.s,*S.parse_period('9月',self.now))
        self.assertEqual(len(full.items),27)
        self.assertEqual(rec['summary']['total'],2202.56)
        self.assertEqual(old['summary']['total'],747.46)
        self.assertEqual(len(september.items),8)
        self.assertEqual(rec['invoice_check']['invoice_pool_total'],1706.66)
        self.assertEqual(rec['invoice_check']['invoice_not_included'],1706.66)
        self.assertEqual(full.period_end.month,11)

    def test_chat_period_reply_creates_full_range_and_rejects_invalid_dates(self):
        for month in [9,10,11]:self.document(100,datetime(2026,month,15))
        conv=S.get_or_create(self.s,'feishu','void-chat','alice')
        channel=Channel()
        H._on_text(channel,self.s,conv,self.chat_message('整理报销'))
        self.assertEqual(conv.context['awaiting'],'period')
        H._on_text(channel,self.s,conv,self.chat_message('9月31日到11月30日'))
        self.assertIsNone(conv.batch_id)
        H._on_text(channel,self.s,conv,self.chat_message('2026年09月01日到11月30日'))
        b=self.s.get(M.Batch,conv.batch_id)
        self.assertEqual(len(b.items),3)
        self.assertEqual(b.period_end.month,11)
        self.assertIn('2026-09-01 至 2026-11-30',str(channel.messages))

    def test_period_includes_last_day_subsecond_expenses(self):
        last=self.document(30,datetime(2026,11,30,23,59,59,500000))
        self.document(40,datetime(2026,12,1))
        b,_=B.create_batch(self.s,*S.parse_period('9月1日到11月30日',self.now))
        self.assertEqual([i.document_id for i in b.items],[last.id])

    def test_material_overview_shows_unmatched_invoices_and_pending_trips(self):
        from app.services import material_check as MC
        self.document(10);self.trips(3)
        self.document(30,kind=M.KIND_INVOICE,parsed={})
        # 一张无法关联的跨期开票，不能从材料核对的金额展示中消失。
        unmatched=self.document(1200,datetime(2026,12,9),kind=M.KIND_INVOICE)
        b,rec=B.create_batch(self.s,self.now-timedelta(days=1),self.now+timedelta(days=4))
        check=rec['invoice_check']
        self.assertEqual(check['invoice_pool_total'],1230)
        self.assertEqual(check['pending_trip_total'],20)
        self.assertEqual(check['invoice_included'],10)
        self.assertEqual(check['invoice_not_included'],1220)
        self.assertIn(unmatched.id,[v['id'] for v in rec['unmatched_invoices']])
        self.assertEqual(sum(float(i.amount) for i in b.items),30)
        self.assertEqual(check,MC.for_batch(self.s,b))
        pending=[i.seq for i in RV.pending(b)]
        RV.decide(self.s,b,pending,'defer');self.s.commit()
        check=MC.for_batch(self.s,b)
        self.assertEqual(check['pending_trip_total'],0)
        self.assertEqual(check['invoice_not_included'],1220)
        for terminal in [M.B_DONE,M.B_VOID]:
            b.status=terminal
            self.assertIsNone(MC.for_batch(self.s,b))

    def test_material_overview_partial_invoice_balance_and_unknown_amount(self):
        from app.services import material_check as MC
        self.document(400);invoice=self.document(1000,kind=M.KIND_INVOICE)
        self.s.add(M.InvoiceBalance(document_id=invoice.id,used=400));self.s.commit()
        self.document(None,kind=M.KIND_INVOICE)
        b=self.batch();check=MC.for_batch(self.s,b)
        self.assertEqual(check['invoice_pool_total'],1000)
        self.assertEqual(check['invoice_available_total'],600)
        self.assertEqual(check['unknown_invoice_count'],1)
        self.assertIn('金额未识别',str(MC.lines(check)))

    def test_material_overview_api_and_admin_show_period_and_invoice_pool(self):
        self.document(100,datetime(2026,10,15));invoice=self.document(1200,kind=M.KIND_INVOICE)
        client=TestClient(app);headers={'Authorization':'Bearer regression-api-token'}
        response=client.post('/batches',headers=headers,json={'start':'2026-09-01','end':'2026-11-30T23:59:59'})
        self.assertEqual(response.status_code,200,response.text)
        data=response.json();bid=data['batch_id']
        self.assertTrue(data['period'][1].startswith('2026-11-30'))
        self.assertEqual(data['invoice_check']['invoice_not_included'],1200)
        self.assertEqual(data['unmatched_invoices'][0]['id'],invoice.id)
        self.assertEqual(client.get(f'/batches/{bid}',headers=headers).json()['invoice_check']['invoice_pool_total'],1200)
        client.cookies.set(auth.COOKIE,auth.make_token('admin'))
        page=client.get(f'/admin/batches/{bid}')
        self.assertEqual(page.status_code,200)
        for text in ['本批消费时间：2026-09-01 至 2026-11-30','发票金额去向','1200.00',invoice.filename]:
            self.assertIn(text,page.text)

    def test_invoice_only_chat_acknowledges_receipts_without_inventing_expenses(self):
        self.document(1200,kind=M.KIND_INVOICE)
        conv=S.get_or_create(self.s,'feishu','void-chat','alice');channel=Channel()
        H._on_text(channel,self.s,conv,self.chat_message('整理2026年9月1日到11月30日'))
        self.assertIn('1200.00',str(channel.messages))
        self.assertIn('没有可整理的支付或行程记录',str(channel.messages))
        self.assertIsNone(conv.batch_id)
        self.assertEqual(list(self.s.scalars(select(M.ExpenseItem))),[])

    def test_duplicate_drafts_cannot_both_finalize(self):
        self.document(60)
        first, second = self.ready(self.batch()), self.ready(self.batch())
        paths = EX.build_ledger(self.s, first)
        self.assertEqual(first.status, M.B_DONE)
        self.assertEqual(paths, EX.build_ledger(self.s, first))
        self.assertFalse(self.s.in_transaction())
        with self.assertRaisesRegex(ValueError, '报销|使用'):
            EX.build_ledger(self.s, second)
        self.assertEqual(second.status, M.B_DRAFT)

    def test_concurrent_drafts_one_winner(self):
        self.document(60)
        ids = [self.ready(self.batch()).id for _ in range(2)]
        def export(bid):
            with DB.SessionLocal() as s:
                try: EX.build_ledger(s, s.get(M.Batch, bid)); return True
                except ValueError: return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(export, ids)), [False, True])

    def test_failed_render_releases_claims_and_preserves_status(self):
        d = self.document(60); b=self.ready(self.batch())
        with patch('app.services.export._render_ledger', side_effect=RuntimeError('render failed')):
            with self.assertRaises(RuntimeError): EX.build_ledger(self.s,b)
        self.assertEqual(list(self.s.scalars(select(M.ReimbursementClaim))), [])
        self.assertEqual(d.status, M.ST_PARSED)
        self.assertNotEqual(b.status,M.B_DONE)

    def test_amend_immediate_export_excludes_removed_rows(self):
        self.document(60); self.document(70, self.now+timedelta(hours=1))
        b=self.ready(self.batch())
        c=M.Conversation(platform='feishu',chat_id='chat',state=S.SHEET_REVIEW,context={},batch_id=b.id)
        self.s.add(c);self.s.commit()
        with patch('app.services.llm.get_client',return_value=SimpleNamespace(
                complete=lambda *a,**k:json.dumps({'keep_only':[1]}))):
            H._amend(Channel(),self.s,c,SimpleNamespace(text='只保留第1笔',chat_id='chat'))
        self.assertEqual(len(RV.selected(b)),1)
        self.assertEqual(len(b.items),2)  # 暂缓决定留存，避免丢失审计记录。
        ws=load_workbook(b.datasheet_path)['报销明细']
        self.assertEqual(ws.cell(2,3).value,60)
        self.assertEqual(ws.cell(3,2).value,'合计')
        self.assertEqual(b.items[1].evidence.decision,'defer')

    def test_allocations_do_not_overwrite_each_other(self):
        pays=[{'id':1,'amount':60,'occurred_at':self.now,'invoice_id':None},
              {'id':2,'amount':70,'occurred_at':self.now+timedelta(minutes=10),'invoice_id':None}]
        invs=[{'id':10,'amount':90},{'id':11,'amount':110}]
        trips=[{'doc_id':20,'total':90,'rows':[{'time_dt':self.now+timedelta(minutes=1),'amt':40},
                    {'time_dt':self.now+timedelta(minutes=11),'amt':50}]},
               {'doc_id':21,'total':110,'rows':[{'time_dt':self.now+timedelta(minutes=1),'amt':50},
                    {'time_dt':self.now+timedelta(minutes=11),'amt':60}]}]
        plans,_=MT.plan_allocation(pays,invs,trips)
        assigned={}
        for plan in plans:
            for pid in plan['shares']:
                self.assertNotIn(pid,assigned)
                assigned[pid]=plan['invoice']['id']
            pays,_=MT.allocate_invoice(pays,plan['invoice'],plan['shares'])
        p=[{'id':1,'amount':20,'invoice_id':10}]
        with self.assertRaises(ValueError): MT.allocate_invoice(p,{'id':11,'amount':20},{1:20})

    def test_missing_amount_and_time_block_both_exports(self):
        d=self.document(None, None, status=M.ST_NEEDS_REVIEW)
        b=self.ready(self.batch())
        self.assertEqual(len(b.items),1)
        for export in (EX.build_datasheet, EX.build_ledger):
            with self.assertRaisesRegex(ValueError,'金额|时间'): export(self.s,b)
        self.assertNotEqual(d.status,M.ST_USED)
        d.amount=25;d.occurred_at=self.now;d.status=M.ST_PARSED;self.s.commit()
        EX.build_ledger(self.s,b)
        self.assertEqual(b.items[0].amount,25)

    def test_deferred_invalid_record_does_not_block_or_get_used(self):
        valid=self.document(60); invalid=self.document(None,None,status=M.ST_NEEDS_REVIEW)
        b=self.batch(); self.ready(b)
        RV.decide(self.s,b,[it.seq for it in b.items if it.document_id==invalid.id],'defer')
        self.s.commit(); EX.build_ledger(self.s,b)
        self.assertEqual(valid.status,M.ST_USED)
        self.assertNotEqual(invalid.status,M.ST_USED)

    def test_password_change_revokes_all_sessions(self):
        token=auth.make_token('admin')
        self.assertEqual(auth.verify(token),'admin')
        ST.set_admin_password(self.s,'new-password')
        self.assertIsNone(auth.verify(token))
        self.assertEqual(auth.verify(auth.make_token('admin')),'admin')
        client=TestClient(app);client.cookies.set(auth.COOKIE,token)
        self.assertEqual(client.get('/admin/settings',follow_redirects=False).status_code,302)
        self.assertIsNone(auth.verify('admin:not-a-time:invalid'))

    def test_thirty_trips_twenty_payments_lists_ten(self):
        for i in range(20): self.document(10,self.now+timedelta(hours=i))
        self.trips(30)
        b=self.batch()
        self.assertEqual(len(b.items),30)
        self.assertEqual(len(RV.selected(b)),20)
        self.assertEqual(len(RV.pending(b)),10)
        self.assertTrue(all(i.evidence.kind=='trip_only' for i in RV.pending(b)))
        RV.decide(self.s,b,[i.seq for i in RV.pending(b)],'include')
        for i in b.items:i.detail='交通';i.category='交通费'
        b.requester=b.handler='测试';self.s.commit()
        EX.build_datasheet(self.s,b)
        ws=load_workbook(b.datasheet_path)['材料核对']
        self.assertEqual(ws.max_row,31)
        text=EX.build_ledger(self.s,b)[2]
        self.assertIn('缺支付截图',text)
        self.assertTrue(all(i.document_id is None for i in b.items[20:]))
        # 完成后行程资源不会在下次整理时变成新的单边候选。
        later=self.batch()
        self.assertEqual(len(later.items),0)

    def test_thirty_payments_twenty_trips_lists_ten(self):
        for i in range(30): self.document(10,self.now+timedelta(hours=i))
        self.trips(20)
        b=self.batch()
        self.assertEqual(len(b.items),30)
        self.assertEqual(len(RV.pending(b)),10)
        self.assertTrue(all(i.evidence.kind=='payment_only' for i in RV.pending(b)))

    def test_itinerary_only_and_period_filter(self):
        self.trips(30)
        b,_=B.create_batch(self.s,self.now,self.now+timedelta(hours=9,minutes=30))
        self.assertEqual(len(b.items),10)
        self.assertEqual(len(RV.pending(b)),10)
        with self.assertRaisesRegex(ValueError,'核对'):EX.build_datasheet(self.s,b)

    def test_ambiguity_is_not_guessed_and_explicit_pair_works(self):
        self.document(10);self.document(10)
        self.trips(1)
        b=self.batch()
        self.assertEqual(len(RV.pending(b)),3)
        pay=next(i for i in b.items if i.document_id)
        trip=next(i for i in b.items if not i.document_id)
        RV.pair(self.s,b,pay.seq,trip.seq)
        other=next(i for i in b.items if i.document_id and i.id!=pay.id)
        RV.decide(self.s,b,[other.seq],'defer')
        self.assertEqual(len(RV.selected(b)),1)
        self.assertEqual(pay.evidence.kind,'matched')

    def test_same_order_different_images_only_one_expense(self):
        parsed={'order_no':'AB-12345678','order_type':'订单号','payment_platform':'alipay'}
        a=self.document(10,parsed=parsed);b=self.document(10,parsed=parsed)
        batch=self.batch()
        self.assertEqual(len(batch.items),1)
        link=self.s.get(M.PaymentDuplicate,b.id)
        self.assertEqual(link.canonical_id,a.id)
        self.assertFalse(link.conflict)

    def test_order_conflicts_block_export_until_review(self):
        parsed={'order_no':'AB-12345678','order_type':'订单号','payment_platform':'alipay'}
        a=self.document(10,parsed=parsed);b=self.document(11,parsed=parsed)
        batch=self.ready(self.batch())
        with self.assertRaisesRegex(ValueError,'冲突'):EX.build_ledger(self.s,batch)
        dedup.resolve(self.s,b.id,'same')
        EX.build_ledger(self.s,batch)
        self.assertEqual(a.status,M.ST_USED)
        self.assertEqual(b.status,M.ST_USED)

    def test_datasheet_order_conflict_is_persisted_reported_and_retryable(self):
        from app.services.export_status import report
        parsed={'order_no':'CONFLICT-123','order_type':'订单号','payment_platform':'alipay'}
        canonical=self.document(10,parsed=parsed);duplicate=self.document(11,parsed=parsed)
        b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        S.transition(self.s,conv,S.CONFIRMING,awaiting='confirm')
        H._export(channel,self.s,conv,self.chat_message('确认'))
        self.assertIn('本次请求已停止',str(channel.messages))
        self.assertIn(f'副文件 #{duplicate.id}',str(channel.messages))
        self.assertIn('不会后台自动继续',str(channel.messages))
        self.assertNotEqual(conv.state,S.SHEET_REVIEW)
        self.assertFalse(b.datasheet_path)
        with DB.SessionLocal() as other:
            state=report(other,other.get(M.Batch,b.id))
            self.assertEqual(state['status'],'blocked')
            self.assertFalse(state['available'])
            self.assertIn('冲突原件',str(state['errors']))
        client=TestClient(app);client.cookies.set(auth.COOKIE,auth.make_token('admin'))
        page=client.get(f'/admin/batches/{b.id}').text
        self.assertIn('生成被阻止，待复核',page)
        self.assertIn(f'href="/admin/documents/{canonical.id}"',page)
        self.assertIn(f'href="/admin/documents/{duplicate.id}"',page)
        self.assertIn('生成被阻止',client.get('/admin/batches').text)
        dedup.resolve(self.s,duplicate.id,'same')
        H._export(channel,self.s,conv,self.chat_message('确认'))
        self.assertEqual(report(self.s,b)['status'],'delivered')
        self.assertEqual(conv.state,S.SHEET_REVIEW)
        self.assertEqual(b.status,M.B_READY)
        self.assertNotEqual(canonical.status,M.ST_USED)
        self.assertEqual(list(self.s.scalars(select(M.ReimbursementClaim))),[])

    def test_material_query_reports_order_conflict_before_first_export(self):
        parsed={'order_no':'CONFLICT-123','order_type':'订单号','payment_platform':'alipay'}
        original=self.document(10,parsed=parsed);duplicate=self.document(11,parsed=parsed)
        b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        with patch('app.services.llm.get_client',side_effect=AssertionError('no model')):
            H._on_text(channel,self.s,conv,self.chat_message('检查下我还缺少材料吗？'))
        text=str(channel.messages)
        self.assertIn('同订单原件待复核',text)
        self.assertIn('金额不同',text)
        self.assertIn(f'主文件 #{original.id}',text)
        self.assertIn(f'副文件 #{duplicate.id}',text)
        self.assertFalse(self.s.get(M.PaymentDuplicate,duplicate.id).confirmed)

    def test_datasheet_render_failure_and_retry_have_distinct_persisted_results(self):
        from app.services.export_status import report
        self.document(10);b=self.ready(self.batch())
        with patch('app.pipeline.datasheet.build',side_effect=RuntimeError('render fixture failure')):
            with self.assertRaisesRegex(RuntimeError,'render fixture failure'):
                EX.build_datasheet(self.s,b)
        self.assertEqual(report(self.s,b)['status'],'failed')
        self.assertFalse(report(self.s,b)['available'])
        self.assertFalse(b.datasheet_path)
        self.assertEqual(b.status,M.B_DRAFT)
        EX.build_datasheet(self.s,b)
        self.assertEqual(report(self.s,b)['status'],'generated')
        self.assertEqual(report(self.s,b)['errors'],[])
        self.assertTrue(report(self.s,b)['available'])
        self.assertEqual(b.status,M.B_READY)

    def test_generated_sheet_delivery_failure_can_be_downloaded_and_retried(self):
        from app.services.export_status import report
        class UnavailableFileChannel(Channel):
            def send_file(self,*args):raise RuntimeError('upload fixture failure')
        self.document(10);b=self.ready(self.batch());conv=self.conversation(b)
        S.transition(self.s,conv,S.CONFIRMING,awaiting='confirm')
        channel=UnavailableFileChannel()
        H._export(channel,self.s,conv,self.chat_message('确认'))
        self.assertEqual(report(self.s,b)['status'],'delivery_failed')
        self.assertIn('已生成，但发送失败',str(channel.messages))
        self.assertNotEqual(conv.state,S.SHEET_REVIEW)
        client=TestClient(app);client.cookies.set(auth.COOKIE,auth.make_token('admin'))
        result=client.get(f'/admin/batches/{b.id}/datasheet')
        self.assertEqual(result.status_code,200)
        self.assertEqual(result.content,Path(b.datasheet_path).read_bytes())
        H._export(Channel(),self.s,conv,self.chat_message('确认'))
        self.assertEqual(conv.state,S.SHEET_REVIEW)
        self.assertEqual(report(self.s,b)['status'],'delivered')

    def test_backend_can_generate_download_and_show_failure_without_claiming_payments(self):
        from app.services.export_status import report
        doc=self.document(10);b=self.ready(self.batch());client=TestClient(app)
        self.assertEqual(client.get(f'/admin/batches/{b.id}/datasheet',follow_redirects=False).status_code,302)
        self.assertEqual(client.post(f'/admin/batches/{b.id}/datasheet',follow_redirects=False).status_code,302)
        client.cookies.set(auth.COOKIE,auth.make_token('admin'))
        self.assertEqual(client.get(f'/admin/batches/{b.id}/datasheet').status_code,404)
        with patch('app.pipeline.datasheet.build',side_effect=RuntimeError('test backend render')):
            response=client.post(f'/admin/batches/{b.id}/datasheet')
        self.assertEqual(response.status_code,200)
        self.assertIn('生成失败，待重试',response.text)
        self.assertIn('test backend render',response.text)
        response=client.post(f'/admin/batches/{b.id}/datasheet')
        self.assertIn('通用表已生成',response.text)
        self.s.expire_all();self.assertEqual(report(self.s,b)['status'],'generated')
        self.assertEqual(b.status,M.B_READY)
        self.assertNotEqual(doc.status,M.ST_USED)
        self.assertEqual(client.get(f'/admin/batches/{b.id}/datasheet').status_code,200)
        self.assertIn('台账未出表',client.get('/admin/batches').text)

    def test_output_status_and_conflicts_are_exposed_by_api(self):
        self.document(10);b=self.ready(self.batch());EX.build_datasheet(self.s,b)
        client=TestClient(app);headers={'Authorization':'Bearer regression-api-token'}
        result=client.get(f'/batches/{b.id}',headers=headers).json()
        self.assertEqual(result['datasheet_export']['status'],'generated')
        self.assertTrue(result['datasheet_export']['available'])
        self.assertEqual(result['order_conflicts'],[])
        RV.decide(self.s,b,[1],'defer');self.s.commit()
        result=client.get(f'/batches/{b.id}',headers=headers).json()
        self.assertIn('需重新生成',result['datasheet_export']['label'])
        self.assertFalse(result['datasheet_export']['available'])
        client.cookies.set(auth.COOKIE,auth.make_token('admin'))
        self.assertEqual(client.get(f'/admin/batches/{b.id}/datasheet').status_code,404)

    def test_expense_invoice_gap_is_separate_from_zero_unused_invoice_balance(self):
        from app.services import material_check as MC
        # 24 笔合成费用：模拟 8 笔覆盖不足，发票全部分配也仍有费用缺口。
        paid=[90]*16+[100]*7+[62.56]
        shares=[90]*16+[35]*7+[21.66]
        for i,value in enumerate(paid):self.document(value,self.now+timedelta(hours=i))
        invoice=self.document(1706.66,kind=M.KIND_INVOICE)
        b=self.ready(self.batch())
        for item,share in zip(b.items,shares):item.invoice=invoice;item.invoice_amount=share
        self.s.commit();check=MC.for_batch(self.s,b)
        self.assertEqual(check['included_total'],2202.56)
        self.assertEqual(check['included_payment_total'],2202.56)
        self.assertEqual(check['expense_invoice_covered'],1706.66)
        self.assertEqual(check['invoice_gap_total'],495.90)
        self.assertEqual(check['invoice_not_included'],0)
        self.assertEqual(check['invoice_shortage_lower_bound'],495.90)
        self.assertEqual(len(check['invoice_gap_rows']),8)
        self.assertAlmostEqual(sum(row['gap'] for row in check['invoice_gap_rows']),495.90)
        channel=Channel();conv=self.conversation(b)
        H._on_text(channel,self.s,conv,self.chat_message('检查下我还缺少材料吗？'))
        answer=str(channel.messages)
        self.assertIn('仍有 495.90 元费用未获发票覆盖',answer)
        self.assertIn('2202.56',answer)
        self.assertIn('此余额不是费用缺票金额',answer)
        client=TestClient(app);client.cookies.set(auth.COOKIE,auth.make_token('admin'))
        page=client.get(f'/admin/batches/{b.id}').text
        self.assertIn('费用缺票金额 495.90',page)
        self.assertIn('票面仍至少不足 495.90',page)
        self.assertEqual(len(b.items),24)

    def test_invoice_gap_does_not_use_unlinked_invoice_pool_as_expense_coverage(self):
        from app.services import material_check as MC
        self.document(300);self.document(1000,kind=M.KIND_INVOICE)
        b=self.ready(self.batch());check=MC.for_batch(self.s,b)
        self.assertEqual(check['invoice_gap_total'],300)
        self.assertEqual(check['invoice_shortage_lower_bound'],0)
        self.assertEqual(check['expense_invoice_covered'],0)
        self.assertIn('关联已有发票',str(MC.lines(check)))

    def test_invoice_gap_separates_selected_pending_deferred_and_excluded_amounts(self):
        from app.services import material_check as MC
        for i,value in enumerate([100,200,300,400]):self.document(value,self.now+timedelta(hours=i))
        b=self.batch();RV.decide(self.s,b,[1],'include');RV.decide(self.s,b,[2],'defer')
        RV.decide(self.s,b,[3],'exclude');self.s.commit()
        check=MC.for_batch(self.s,b)
        self.assertEqual(check['payment_candidate_total'],1000)
        self.assertEqual(check['included_total'],100)
        self.assertEqual(check['invoice_gap_total'],100)
        self.assertEqual(check['deferred_payment_total'],200)
        self.assertEqual(check['excluded_payment_total'],300)
        self.assertEqual(check['pending_payment_total'],400)

    def test_invoice_gap_keeps_trip_only_and_unknown_amounts_explicit(self):
        from app.services import material_check as MC
        self.trips(1);self.document(None,None,status=M.ST_NEEDS_REVIEW)
        b=self.ready(self.batch());check=MC.for_batch(self.s,b)
        self.assertEqual(check['included_trip_total'],10)
        self.assertEqual(check['included_payment_total'],0)
        self.assertEqual(check['invoice_gap_total'],10)
        self.assertEqual(check['unknown_expense_count'],1)
        self.assertIn('不能核账通过',str(MC.lines(check)))

    def test_full_invoice_coverage_does_not_hide_order_conflicts(self):
        parsed={'order_no':'CONFLICT-123','order_type':'订单号','payment_platform':'alipay'}
        self.document(10,parsed=parsed);duplicate=self.document(11,parsed=parsed)
        self.document(10,kind=M.KIND_INVOICE)
        b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        H._on_text(channel,self.s,conv,self.chat_message('材料齐全了吗？'))
        self.assertIn('均有发票覆盖',str(channel.messages))
        self.assertIn(f'副文件 #{duplicate.id}',str(channel.messages))
        self.assertIn('原件待复核',str(channel.messages))

    def test_legacy_order_conflict_explains_uncertain_identity_despite_equal_amount_time(self):
        self.document(10,parsed={'order_no':'2026070122001234567890'})
        self.document(10,parsed={'order_no':'2026070122001234567890',
                                'order_type':'订单号','payment_platform':'alipay'})
        b=self.ready(self.batch());conflicts=RV.order_conflicts(self.s,b)
        self.assertEqual(len(conflicts),1)
        self.assertEqual(conflicts[0]['reasons'],['支付平台或订单编号类型不明确'])

    def test_backend_datasheet_retry_rejects_terminal_batches_and_preserves_history(self):
        from app.services.batch_lifecycle import void_batch
        from app.services.export_status import report
        self.document(10);b=self.ready(self.batch());EX.build_datasheet(self.s,b)
        path=Path(b.datasheet_path);contents=path.read_bytes()
        void_batch(self.s,b)
        client=TestClient(app);client.cookies.set(auth.COOKIE,auth.make_token('admin'))
        self.assertEqual(client.post(f'/admin/batches/{b.id}/datasheet').status_code,409)
        self.assertEqual(client.get(f'/admin/batches/{b.id}/datasheet').content,contents)
        self.s.expire_all();self.assertEqual(b.status,M.B_VOID)
        self.assertEqual(report(self.s,b)['status'],'generated')

    def test_platform_false_delivery_result_is_not_recorded_as_success(self):
        from app.services.export_status import report
        class RefusedFileChannel(Channel):
            def send_file(self,*args):return False
        self.document(10);b=self.ready(self.batch());conv=self.conversation(b)
        H._export(RefusedFileChannel(),self.s,conv,self.chat_message('确认'))
        self.assertEqual(report(self.s,b)['status'],'delivery_failed')
        self.assertNotEqual(conv.state,S.SHEET_REVIEW)
        self.assertTrue(report(self.s,b)['available'])

    def test_blocked_export_prioritizes_text_then_attaches_requested_originals(self):
        parsed={'order_no':'CONFLICT-123','order_type':'订单号','payment_platform':'alipay'}
        first=self.document(10,parsed=parsed);second=self.document(11,parsed=parsed)
        docs=[first,second];paths={str(settings.blob_dir/d.rel_path) for d in docs}
        originals={d.id:(settings.blob_dir/d.rel_path).read_bytes() for d in docs}
        b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        H._export(channel,self.s,conv,self.chat_message('确认'))
        self.assertFalse(any(len(m)==3 and m[1] in paths for m in channel.messages))
        self.assertIn('主件：10.00 元',str(channel.messages))
        self.assertIn('副件：11.00 元',str(channel.messages))
        self.assertIn('差额（副件－主件）+1.00 元',str(channel.messages))
        self.assertNotIn('conflict_files_sent',conv.context)
        H._on_text(channel,self.s,conv,self.chat_message('查看复核原件'))
        attachments=[m for m in channel.messages if len(m)==3 and m[1] in paths]
        self.assertEqual(len(attachments),2)
        self.assertIn(f'候选1_主文件_文件{first.id}',attachments[0][2])
        self.assertIn(f'候选1_冲突副件_文件{second.id}',attachments[1][2])
        self.assertEqual({m[1] for m in attachments},paths)
        self.assertEqual(set(conv.context['conflict_files_sent']),{first.id,second.id})
        for d in docs:self.assertEqual(originals[d.id],(settings.blob_dir/d.rel_path).read_bytes())
        self.assertFalse(self.s.get(M.PaymentDuplicate,second.id).confirmed)
        self.assertEqual(b.status,M.B_DRAFT)

    def test_conflict_attachment_cache_is_per_conversation_and_explicit_resend_works(self):
        parsed={'order_no':'CONFLICT-123','order_type':'订单号','payment_platform':'alipay'}
        docs=[self.document(10,parsed=parsed),self.document(11,parsed=parsed)]
        paths={str(settings.blob_dir/d.rel_path) for d in docs}
        b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        def count():return sum(len(m)==3 and m[1] in paths for m in channel.messages)
        H._on_text(channel,self.s,conv,self.chat_message('材料齐全了吗？'))
        self.assertEqual(count(),0)
        H._status(channel,self.s,conv,self.chat_message('到哪了'))
        self.assertEqual(count(),0)
        self.assertIn('查看复核原件',str(channel.messages[-1]))
        with patch('app.services.llm.get_client',side_effect=AssertionError('no model')):
            H._on_text(channel,self.s,conv,self.chat_message('查看复核原件'))
            self.assertEqual(count(),2)
            H._on_text(channel,self.s,conv,self.chat_message('重发复核文件'))
        self.assertEqual(count(),4)
        other=self.conversation(b,chat_id='another-chat')
        H._status(channel,self.s,other,self.chat_message('进度',chat_id='another-chat'))
        self.assertEqual(count(),4)
        H._on_text(channel,self.s,other,self.chat_message('查看复核原件',chat_id='another-chat'))
        self.assertEqual(count(),6)
        self.assertTrue(all(m[0]=='another-chat' for m in channel.messages[-3:] if len(m)==3 and m[1] in paths))

    def test_multiple_conflicts_send_shared_canonical_original_once(self):
        parsed={'order_no':'CONFLICT-123','order_type':'订单号','payment_platform':'alipay'}
        docs=[self.document(n,parsed=parsed) for n in [10,11,12]]
        paths={str(settings.blob_dir/d.rel_path) for d in docs}
        b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        H._send_conflict_files(channel,self.s,conv,self.chat_message('复核'),b)
        attachments=[m for m in channel.messages if len(m)==3 and m[1] in paths]
        self.assertEqual(len(attachments),3)
        self.assertEqual(len({m[1] for m in attachments}),3)
        self.assertEqual(sum('主文件' in m[2] for m in attachments),1)

    def test_failed_review_attachment_is_reported_and_retry_sends_only_failed_original(self):
        parsed={'order_no':'CONFLICT-123','order_type':'订单号','payment_platform':'alipay'}
        first=self.document(10,parsed=parsed);second=self.document(11,parsed=parsed)
        second_path=str(settings.blob_dir/second.rel_path)
        class PartiallyFailingChannel(Channel):
            failed=True
            def send_file(self,chat_id,path,filename=None):
                self.messages.append((chat_id,path,filename))
                if path==second_path and self.failed:return False
        b=self.ready(self.batch());conv=self.conversation(b);channel=PartiallyFailingChannel()
        H._send_conflict_files(channel,self.s,conv,self.chat_message('复核'),b)
        self.assertEqual(conv.context['conflict_files_sent'],[first.id])
        self.assertIn(f'文件 #{second.id}',str(channel.messages[-1]))
        self.assertIn('发送失败',str(channel.messages[-1]))
        self.assertIn('重发复核文件',str(channel.messages[-1]))
        channel.failed=False;channel.messages.clear()
        H._send_conflict_files(channel,self.s,conv,self.chat_message('复核'),b)
        attachments=[m for m in channel.messages if len(m)==3]
        self.assertEqual(len(attachments),1)
        self.assertEqual(attachments[0][1],second_path)
        self.assertEqual(set(conv.context['conflict_files_sent']),{first.id,second.id})
        self.assertFalse(self.s.get(M.PaymentDuplicate,second.id).confirmed)

    def test_missing_review_original_is_not_reported_as_delivered(self):
        parsed={'order_no':'CONFLICT-123','order_type':'订单号','payment_platform':'alipay'}
        first=self.document(10,parsed=parsed);second=self.document(11,parsed=parsed)
        (settings.blob_dir/second.rel_path).unlink()
        b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        H._send_conflict_files(channel,self.s,conv,self.chat_message('复核'),b)
        self.assertEqual(conv.context['conflict_files_sent'],[first.id])
        self.assertIn('服务器原件缺失',str(channel.messages[-1]))
        self.assertIn('补传',str(channel.messages[-1]))
        self.assertEqual(len([m for m in channel.messages if len(m)==3]),1)

    def test_review_attachment_does_not_restore_context_after_concurrent_cancel(self):
        from app.services.batch_lifecycle import void_batch
        parsed={'order_no':'CONFLICT-123','order_type':'订单号','payment_platform':'alipay'}
        self.document(10,parsed=parsed);self.document(11,parsed=parsed)
        b=self.ready(self.batch());conv=self.conversation(b)
        class CancellingChannel(Channel):
            cancelled=False
            def send_file(inner,*args):
                inner.messages.append(args)
                if not inner.cancelled:
                    inner.cancelled=True
                    with DB.SessionLocal() as other:void_batch(other,other.get(M.Batch,b.id))
        H._send_conflict_files(CancellingChannel(),self.s,conv,self.chat_message('复核'),b)
        self.s.refresh(conv)
        self.assertIsNone(conv.batch_id)
        self.assertEqual(conv.state,S.IDLE)
        self.assertEqual(conv.context,{})

    def test_conflict_text_displays_complete_fields_and_unknowns_without_fabrication(self):
        original=self.document(10,parsed={'order_no':'2026070122001234567890'})
        original.merchant='滴滴';self.s.commit()
        duplicate=self.document(10,self.now+timedelta(minutes=2),
            parsed={'order_no':'2026070122001234567890','order_type':'订单号','payment_platform':'alipay'})
        b=self.ready(self.batch());conflict=RV.order_conflicts(self.s,b)[0]
        self.assertEqual(conflict['canonical_order_no'],'2026070122001234567890')
        self.assertIsNone(conflict['canonical_platform'])
        self.assertEqual(conflict['duplicate_platform'],'alipay')
        text='\n'.join(H._conflict_text(conflict))
        for value in ['订单号：2026070122001234567890', '【两份一致】', '【信息待补】',
                      '副件：alipay','副件：订单号','主件：滴滴','副件：未识别','相差 120 秒','金额：10.00 元',
                      '消费时间不同','支付平台或订单编号类型不明确']:
            self.assertIn(value,text)
        before=(original.amount,duplicate.amount)
        conflict['duplicate_amount']=None;conflict['duplicate_time']=None
        text='\n'.join(H._conflict_text(conflict))
        self.assertIn('副件：未识别',text)
        self.assertIn('差额未知',text)
        self.assertIn('时间差未知',text)
        self.assertEqual(before,(original.amount,duplicate.amount))

    def order_pair(self, number='ORDER-CHAT-123', when=None):
        parsed={'order_no':number,'order_type':'订单号','payment_platform':'alipay'}
        return (self.document(10,when=when or self.now,parsed=parsed),
                self.document(11,when=when or self.now,parsed=parsed))

    def test_phone_confirmation_exact_screenshot_resolves_and_resumes_blocked_sheet(self):
        parsed={'order_no':'2026091523001427991426335973'}
        first=self.document(36.9,parsed=parsed);second=self.document(36.9,parsed=parsed)
        originals=[(settings.blob_dir/d.rel_path).read_bytes() for d in [first,second]]
        b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        H._export(channel,self.s,conv,self.chat_message('确认'))
        self.assertTrue(self.s.get(M.PaymentDuplicate,second.id).conflict)
        channel.messages.clear()
        with patch('app.services.llm.get_client',side_effect=AssertionError('must not use model')):
            H._on_text(channel,self.s,conv,self.chat_message('确认「同一交易」'))
        self.assertTrue(self.s.get(M.PaymentDuplicate,second.id).confirmed)
        self.assertFalse(self.s.get(M.PaymentDuplicate,second.id).conflict)
        self.assertEqual(conv.state,S.SHEET_REVIEW)
        self.assertTrue(Path(b.datasheet_path).is_file())
        self.assertEqual(len(RV.selected(b)),1)
        self.assertIn('每组只计一次',str(channel.messages))
        self.assertNotIn('请在后台',str(channel.messages))
        self.assertEqual(originals,[(settings.blob_dir/d.rel_path).read_bytes() for d in [first,second]])
        self.assertEqual(list(self.s.scalars(select(M.ReimbursementClaim))),[])
        self.assertEqual(b.items[0].evidence.facts['order_reviews'],[{'duplicate_id':second.id,'action':'same'}])

    def test_phone_confirmation_before_export_only_saves_decision(self):
        _,duplicate=self.order_pair();b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        H._on_text(channel,self.s,conv,self.chat_message('材料齐全了吗？'))
        with patch('app.conversation.handlers._export') as export:
            H._on_text(channel,self.s,conv,self.chat_message('是同一笔交易'))
            export.assert_not_called()
        self.assertTrue(self.s.get(M.PaymentDuplicate,duplicate.id).confirmed)
        self.assertIn('回复「确认」生成通用表',str(channel.messages))

    def test_phone_multiple_conflicts_need_target_and_can_resolve_by_candidate_or_file(self):
        _,a=self.order_pair();_,bdoc=self.order_pair('ORDER-CHAT-456',self.now+timedelta(hours=1))
        batch=self.ready(self.batch());conv=self.conversation(batch);channel=Channel()
        H._on_text(channel,self.s,conv,self.chat_message('确认同一交易'))
        self.assertIn('多组冲突',str(channel.messages))
        self.assertTrue(self.s.get(M.PaymentDuplicate,a.id).conflict)
        self.assertTrue(self.s.get(M.PaymentDuplicate,bdoc.id).conflict)
        H._on_text(channel,self.s,conv,self.chat_message('第1笔确认为同一交易'))
        self.assertTrue(self.s.get(M.PaymentDuplicate,a.id).confirmed)
        self.assertTrue(self.s.get(M.PaymentDuplicate,bdoc.id).conflict)
        H._on_text(channel,self.s,conv,self.chat_message(f'副文件 #{bdoc.id} 同一交易'))
        self.assertTrue(self.s.get(M.PaymentDuplicate,bdoc.id).confirmed)

    def test_phone_distinct_transactions_become_separate_pending_candidates(self):
        first,second=self.order_pair();batch=self.ready(self.batch());conv=self.conversation(batch);channel=Channel()
        old_detail=batch.items[0].detail
        with patch('app.conversation.handlers._export') as export:
            H._on_text(channel,self.s,conv,self.chat_message('候选1不同交易'))
            export.assert_not_called()
        self.assertIsNone(self.s.get(M.PaymentDuplicate,second.id))
        self.assertTrue(second.parsed['_distinct_order'])
        self.assertEqual({it.document_id for it in batch.items},{first.id,second.id})
        second_item=next(it for it in batch.items if it.document_id==second.id)
        self.assertEqual(second_item.evidence.decision,'pending')
        self.assertEqual(batch.items[0].detail,old_detail)
        self.assertIn('是否纳入',str(channel.messages))

    def test_phone_confirmation_cannot_target_another_batch_or_change_void_batch(self):
        from app.services.batch_lifecycle import void_batch
        _,duplicate=self.order_pair();batch=self.ready(self.batch());conv=self.conversation(batch)
        _,outside=self.order_pair('ORDER-OUTSIDE',self.now+timedelta(days=20));dedup.sync(self.s);self.s.commit()
        channel=Channel();H._on_text(channel,self.s,conv,self.chat_message(f'副文件 {outside.id} 同一交易'))
        self.assertIn('不在本批',str(channel.messages))
        self.assertFalse(self.s.get(M.PaymentDuplicate,outside.id).confirmed)
        void_batch(self.s,batch)
        with self.assertRaisesRegex(ValueError,'已作废'):
            RV.resolve_order_conflicts(self.s,batch,'same')
        self.s.rollback()
        self.assertFalse(self.s.get(M.PaymentDuplicate,duplicate.id).confirmed)

    def test_phone_bulk_confirmation_rolls_back_all_if_one_resolution_fails(self):
        _,a=self.order_pair();_,bdoc=self.order_pair('ORDER-CHAT-456',self.now+timedelta(hours=1))
        batch=self.ready(self.batch());conv=self.conversation(batch);channel=Channel()
        original=dedup.resolve;calls=[]
        def resolve(*args,**kwargs):
            calls.append(args[1])
            if len(calls)==2:raise RuntimeError('fixture second resolution failed')
            return original(*args,**kwargs)
        with patch('app.services.dedup.resolve',side_effect=resolve):
            H._on_text(channel,self.s,conv,self.chat_message('确认全部同一交易'))
        self.s.expire_all()
        self.assertFalse(self.s.get(M.PaymentDuplicate,a.id).confirmed)
        self.assertFalse(self.s.get(M.PaymentDuplicate,bdoc.id).confirmed)
        self.assertIn('未保存',str(channel.messages))
        H._on_text(channel,self.s,conv,self.chat_message('确认全部同一交易'))
        self.assertTrue(self.s.get(M.PaymentDuplicate,a.id).confirmed)
        self.assertTrue(self.s.get(M.PaymentDuplicate,bdoc.id).confirmed)

    def test_phone_confirmation_rechecks_changed_data_against_shown_comparison(self):
        _,duplicate=self.order_pair();batch=self.ready(self.batch());conv=self.conversation(batch);channel=Channel()
        H._on_text(channel,self.s,conv,self.chat_message('材料齐全了吗？'))
        duplicate.amount=25;self.s.commit()
        H._on_text(channel,self.s,conv,self.chat_message('确认同一交易'))
        self.assertFalse(self.s.get(M.PaymentDuplicate,duplicate.id).confirmed)
        self.assertIn('复核数据已变化',str(channel.messages))
        self.assertIn('25.00 元',str(channel.messages))
        H._on_text(channel,self.s,conv,self.chat_message('确认同一交易'))
        self.assertTrue(self.s.get(M.PaymentDuplicate,duplicate.id).confirmed)
        self.assertEqual(float(batch.items[0].amount),10)

    def test_phone_repeat_confirmation_is_idempotent(self):
        _,duplicate=self.order_pair();batch=self.ready(self.batch());conv=self.conversation(batch);channel=Channel()
        H._on_text(channel,self.s,conv,self.chat_message('确认同一交易'))
        before=list(batch.items[0].evidence.facts['order_reviews'])
        with patch('app.conversation.handlers._export') as export:
            H._on_text(channel,self.s,conv,self.chat_message('确认同一交易'))
            export.assert_not_called()
        self.assertEqual(batch.items[0].evidence.facts['order_reviews'],before)
        self.assertTrue(self.s.get(M.PaymentDuplicate,duplicate.id).confirmed)
        self.assertIn('无需重复确认',str(channel.messages))

    def test_failed_comparison_delivery_does_not_authorize_blind_confirmation(self):
        _,duplicate=self.order_pair();batch=self.ready(self.batch());conv=self.conversation(batch)
        class RefusedPostChannel(Channel):
            def send_post(self,*args):self.messages.append(args);return False
        channel=RefusedPostChannel()
        H._on_text(channel,self.s,conv,self.chat_message('材料齐全了吗？'))
        self.assertEqual(conv.context['order_review_prompt'],[])
        H._on_text(channel,self.s,conv,self.chat_message('确认同一交易'))
        self.assertFalse(self.s.get(M.PaymentDuplicate,duplicate.id).confirmed)

    def test_generic_confirmation_and_questions_never_resolve_order_identity(self):
        _,duplicate=self.order_pair();batch=self.ready(self.batch());conv=self.conversation(batch);channel=Channel()
        H._on_text(channel,self.s,conv,self.chat_message('确认'))
        self.assertFalse(self.s.get(M.PaymentDuplicate,duplicate.id).confirmed)
        for text in ['确认同一交易吗？','不要确认同一交易','如果是同一交易怎么办']:
            self.assertFalse(H._order_review_command(channel,self.s,conv,self.chat_message(text)))
        self.assertFalse(self.s.get(M.PaymentDuplicate,duplicate.id).confirmed)

    def test_order_comparison_mobile_sections_deduplicate_identical_long_fields(self):
        number='2026091523001427991426335973'
        parsed={'order_no':number}
        self.document(36.9,parsed=parsed);self.document(36.9,parsed=parsed)
        batch=self.ready(self.batch());conv=self.conversation(batch);channel=Channel()
        H._export(channel,self.s,conv,self.chat_message('确认'))
        cards=[m for m in channel.messages if len(m)==3 and m[1].startswith('订单复核 ·')]
        self.assertEqual(len(cards),1)
        text='\n'.join(cards[0][2])
        self.assertEqual(text.count(number),1)
        self.assertIn('【两份一致】',text);self.assertIn('【信息待补】',text);self.assertIn('【手机处理】',text)
        self.assertNotIn('【存在差异】',text)
        self.assertNotIn('请在后台',str(channel.messages))
        self.assertEqual(str(channel.messages).count('上次生成请求已停止'),1)

    def test_feishu_send_post_preserves_mobile_sections_and_returns_delivery_result(self):
        from app.im.feishu.channel import FeishuChannel
        channel=FeishuChannel.__new__(FeishuChannel)
        lines=['【存在差异】','主件：10.00 元\n副件：11.00 元','','【手机处理】','确认同一交易']
        with patch.object(channel,'_send',return_value=False) as send:
            self.assertFalse(channel.send_post('chat','订单复核',lines))
            content=send.call_args.args[2]['zh_cn']
            self.assertEqual(content['title'],'订单复核')
            self.assertEqual([row[0]['text'] for row in content['content']],lines)
        with patch.object(channel,'_send',return_value=False):self.assertFalse(channel.send_text('chat','test'))

    def test_distinct_resolution_rolls_back_if_refresh_fails(self):
        _,duplicate=self.order_pair();batch=self.ready(self.batch());conv=self.conversation(batch);channel=Channel()
        with patch('app.services.batch.refresh_review',side_effect=RuntimeError('fixture refresh failed')):
            H._on_text(channel,self.s,conv,self.chat_message('确认不同交易'))
        self.s.expire_all()
        self.assertFalse(duplicate.parsed.get('_distinct_order'))
        self.assertTrue(self.s.get(M.PaymentDuplicate,duplicate.id).conflict)
        self.assertEqual(len(batch.items),1)
        self.assertIn('未保存',str(channel.messages))

    def substitute_fixture(self):
        paid=[80]*16+[100]*7+[85.66]
        fares=[80]*16+[55]*7+[41.66]
        for i,value in enumerate(paid):self.document(value,self.now+timedelta(hours=i))
        rows=[{'n':i+1,'time':(self.now+timedelta(hours=i,minutes=5)).strftime('%Y-%m-%d %H:%M'),
               'amt':value,'route':f'A{i} → B{i}'} for i,value in enumerate(fares)]
        self.document(None,kind=M.KIND_ITINERARY,parsed={'rows':rows,'total':1706.66})
        original=self.document(1706.66,kind=M.KIND_INVOICE)
        b=self.ready(self.batch())
        substitute=self.document(378.63,datetime(2026,12,11),kind=M.KIND_INVOICE)
        return b,original,substitute

    def test_substitute_designation_covers_screenshot_gap_preserves_fees_and_originals(self):
        from app.services import substitute as SUB, material_check as MC
        b,original,sub=self.substitute_fixture()
        self.assertEqual(EX.category_summary(b)['sub_total'],359)
        before=[(it.id,it.amount,it.invoice_document_id,it.invoice_amount,it.detail) for it in b.items]
        result=SUB.designate(self.s,b,[sub.id]);self.s.commit()
        self.assertEqual(result[0]['used'],359)
        self.assertEqual(result[0]['remaining'],19.63)
        self.assertEqual(before,[(it.id,it.amount,it.invoice_document_id,it.invoice_amount,it.detail) for it in b.items])
        self.assertEqual(len(b.items),24)
        self.assertAlmostEqual(sum(float(SUB.covered(it)) for it in b.items),359)
        summary=EX.category_summary(b)
        self.assertEqual(summary['total'],2065.66)
        self.assertEqual(summary['inv_ledger'],2065.66)
        self.assertEqual(summary['sub_total'],0)
        self.assertEqual(summary['substitute_covered'],359)
        check=MC.for_batch(self.s,b)
        self.assertEqual(check['invoice_gap_total'],0)
        self.assertEqual(check['invoice_not_included'],19.63)
        self.assertEqual(check['substitute_covered_total'],359)
        SUB.designate(self.s,b,[sub.id]);self.s.commit();B.refresh_review(self.s,b)
        self.assertEqual(EX.category_summary(b)['substitute_covered'],359)
        self.assertTrue(all(it.invoice_document_id==original.id for it in b.items))

    def test_substitute_attachment_caption_and_followup_question_are_handled_without_model(self):
        b,_,sub=self.substitute_fixture();conv=self.conversation(b,state=S.SHEET_REVIEW);channel=Channel()
        msg=SimpleNamespace(text='这一份作为替票',chat_id='void-chat',user_id='alice',message_id='sub-upload',
            attachments=[SimpleNamespace(filename=sub.filename,fetch=lambda:b'invoice fixture')])
        with patch('app.services.ingest.ingest_bytes',return_value=(sub,True)):
            self.assertEqual(H._on_files(channel,self.s,conv,msg),1)
        self.assertIn('本批使用 359.00 元，剩余 19.63 元',str(channel.messages))
        self.assertFalse(b.datasheet_path)
        self.assertEqual(conv.state,S.CONFIRMING)
        channel.messages.clear()
        with patch('app.services.llm.get_client',side_effect=AssertionError('no model')):
            H._on_text(channel,self.s,conv,self.chat_message('我不是已经发送替票给你了吗？'))
        self.assertIn('359.00',str(channel.messages));self.assertIn('19.63',str(channel.messages))
        self.assertNotIn('尚未指定替票',str(channel.messages))
        channel.messages.clear()
        H._on_text(channel,self.s,conv,self.chat_message('材料齐全了吗？'))
        self.assertIn('发票覆盖不足 0 笔',str(channel.messages))
        self.assertNotIn('发票覆盖不足 8 笔',str(channel.messages))

    def test_substitute_export_includes_allocation_sheet_archive_and_actual_reservation(self):
        from app.services import substitute as SUB
        from app.services.invoice_usage import available
        b,original,sub=self.substitute_fixture();SUB.designate(self.s,b,[sub.id]);self.s.commit()
        raw=(settings.blob_dir/sub.rel_path).read_bytes()
        EX.build_datasheet(self.s,b)
        book=load_workbook(b.datasheet_path)
        self.assertIn('替票分摊',book.sheetnames)
        self.assertAlmostEqual(sum(row[3].value for row in list(book['替票分摊'].rows)[1:]),359)
        rows=EX._rows(b)
        self.assertTrue(all(r['invoice_amount']==r['amount'] for r in rows))
        self.assertTrue(any('用户指定替票' in (r['note'] or '') for r in rows))
        _,manifest,text=EX.build_ledger(self.s,b)
        self.assertEqual(float(self.s.get(M.BatchInvoiceUse,(b.id,original.id)).amount),1706.66)
        self.assertEqual(float(self.s.get(M.BatchInvoiceUse,(b.id,sub.id)).amount),359)
        self.assertEqual(float(available(self.s,sub)),19.63)
        self.assertEqual(sub.status,M.ST_PARSED)
        self.assertIn('本批使用 359.00 元，当前剩余 19.63 元',text)
        archived=list((Path(manifest).parent/'材料').glob('替票_*'))
        self.assertEqual(len(archived),1)
        self.assertEqual(archived[0].read_bytes(),raw)
        self.assertEqual((settings.blob_dir/sub.rel_path).read_bytes(),raw)

    def embedded_pdfs(self, path):
        import zipfile
        from app.pipeline.ole_package import extract_pdf
        with zipfile.ZipFile(path) as archive:
            return [extract_pdf(archive.read(key)) for key in archive.namelist()
                    if key.startswith('xl/embeddings/expensePdfOle')]

    def test_pdf_originals_of_invoice_substitute_and_itinerary_are_embedded_in_both_exports(self):
        from app.services import substitute as SUB
        b,original,sub=self.substitute_fixture()
        SUB.designate(self.s,b,[sub.id]);self.s.commit()
        docs=EX._pdf_documents(self.s,b)
        self.assertEqual(len(docs),3)
        self.assertEqual(next(d.rows for d in docs if d.document_id==original.id),tuple(range(1,25)))
        self.assertEqual(next(d.rows for d in docs if d.document_id==sub.id),tuple(range(17,25)))
        expected={d.path.read_bytes() for d in docs}
        summary=EX.category_summary(b)
        sheet=EX.build_datasheet(self.s,b)
        self.assertEqual(set(self.embedded_pdfs(sheet)),expected)
        self.assertEqual(len(self.embedded_pdfs(sheet)),3)
        book=load_workbook(sheet)
        self.assertIn('行程单',book.sheetnames)
        self.assertEqual(len(book['报销明细']._images),24)
        book.close()
        # 再生成从干净底稿开始，不在已含 OLE 的文件上用 openpyxl 重存。
        EX.build_datasheet(self.s,b)
        self.assertEqual(len(self.embedded_pdfs(sheet)),3)
        ledger,_,text=EX.build_ledger(self.s,b)
        self.assertEqual(set(self.embedded_pdfs(ledger)),expected)
        self.assertEqual(EX.category_summary(b),summary)
        self.assertIn('3 份 PDF 原件已嵌入台账',text)
        self.assertNotIn('拖入',text)

    def test_pdf_collection_uses_contiguous_export_rows_and_excludes_unused_materials(self):
        for i in range(3):self.document(10,self.now+timedelta(hours=i))
        trip=self.trips(3)
        used=self.document(30,kind=M.KIND_INVOICE)
        unused=self.document(999,kind=M.KIND_INVOICE)
        b=self.ready(self.batch())
        RV.decide(self.s,b,[2],'defer');self.s.commit()
        docs=EX._pdf_documents(self.s,b)
        self.assertEqual({d.document_id for d in docs},{trip.id,used.id})
        self.assertNotIn(unused.id,{d.document_id for d in docs})
        self.assertTrue(all(d.rows==(1,2) for d in docs))
        sheet=EX.build_datasheet(self.s,b)
        self.assertEqual(len(self.embedded_pdfs(sheet)),2)

    def test_missing_pdf_export_fails_without_marking_done_or_reserving_invoice(self):
        self.document(10);self.trips(1)
        invoice=self.document(10,kind=M.KIND_INVOICE)
        b=self.ready(self.batch())
        (settings.blob_dir/invoice.rel_path).unlink()
        with self.assertRaisesRegex(ValueError,'PDF 原件.*缺失'):
            EX.build_datasheet(self.s,b)
        self.assertFalse(b.datasheet_path)
        self.assertEqual(self.s.get(M.DatasheetExport,b.id).status,'failed')
        self.assertFalse((settings.out_dir/f'batch-{b.id}'/'报销明细表.xlsx').exists())
        with self.assertRaisesRegex(ValueError,'PDF 原件.*缺失'):
            EX.build_ledger(self.s,b)
        self.assertNotEqual(b.status,M.B_DONE)
        self.assertFalse(b.ledger_path)
        self.assertIsNone(self.s.get(M.BatchInvoiceUse,(b.id,invoice.id)))
        self.assertEqual(list(self.s.scalars(select(M.ReimbursementClaim))),[])
        self.assertFalse((settings.out_dir/f'batch-{b.id}'/'费用报销台账.xlsx').exists())

    def test_failed_pdf_regeneration_keeps_last_complete_file_and_reports_failure(self):
        self.document(10);invoice=self.document(10,kind=M.KIND_INVOICE)
        b=self.ready(self.batch());sheet=EX.build_datasheet(self.s,b)
        previous=Path(sheet).read_bytes()
        (settings.blob_dir/invoice.rel_path).write_bytes(b'broken original')
        with self.assertRaisesRegex(ValueError,'无法嵌入'):
            EX.build_datasheet(self.s,b)
        self.assertEqual(Path(sheet).read_bytes(),previous)
        from app.services.export_status import report
        self.assertFalse(report(self.s,b)['available'])
        self.assertEqual(report(self.s,b)['status'],'failed')

    def test_custom_ledger_preserves_template_main_sheet_and_wps_payment_screenshots(self):
        import zipfile
        from app.pipeline.template_spec import TemplateSpec,ColumnSpec
        self.document(10);invoice=self.document(10,kind=M.KIND_INVOICE)
        b=self.ready(self.batch())
        spec=TemplateSpec('测试模版',sheet_name='发票',columns=[ColumnSpec('A',source='amount')],
                          image_sheet={'name':'支付截图','per_row':20,'mode':'dispimg'})
        template=M.Template(name='测试模版',kind='custom',spec=spec.to_dict())
        self.s.add(template);self.s.flush();b.template_id=template.id;self.s.commit()
        ledger,_,text=EX.build_ledger(self.s,b)
        self.assertEqual(self.embedded_pdfs(ledger),[(settings.blob_dir/invoice.rel_path).read_bytes()])
        with zipfile.ZipFile(ledger) as archive:
            self.assertIn('xl/cellimages.xml',archive.namelist())
            self.assertIn('xl/media/image1.jpeg',archive.namelist())
        book=load_workbook(ledger)
        self.assertEqual(book['发票']['A2'].value,10)
        self.assertIn('发票原件',book.sheetnames)
        book.close()
        self.assertIn('「发票原件」',text)

    def test_payment_pdf_is_embedded_without_entering_image_conversion(self):
        payment=self.document(10)
        payment.filename='支付凭证.pdf';payment.rel_path='payment.pdf'
        raw=pdf_bytes(label='Payment original')
        (settings.blob_dir/payment.rel_path).write_bytes(raw)
        self.s.commit();b=self.ready(self.batch())
        with patch.object(EX.L,'make_thumb',side_effect=AssertionError('PDF must stay original')):
            sheet=EX.build_datasheet(self.s,b)
            ledger=EX.build_ledger(self.s,b)[0]
        self.assertEqual(self.embedded_pdfs(sheet),[raw])
        self.assertEqual(self.embedded_pdfs(ledger),[raw])
        book=load_workbook(sheet)
        self.assertEqual(book['支付凭证']['C2'].value,'支付凭证')
        book.close()

    def test_substitute_file_command_and_legacy_upload_question_provide_real_file_choice(self):
        b,_,sub=self.substitute_fixture();conv=self.conversation(b);channel=Channel()
        H._on_text(channel,self.s,conv,self.chat_message('我已经发替票了吗？'))
        self.assertIn(f'发票 {sub.id} 作为替票',str(channel.messages))
        self.assertEqual(list(self.s.scalars(select(M.BatchSubstituteInvoice))),[])
        H._on_text(channel,self.s,conv,self.chat_message(f'发票 {sub.id} 作为替票'))
        self.assertEqual(EX.category_summary(b)['sub_total'],0)

    def test_substitute_role_excludes_accidental_original_match(self):
        from app.services import substitute as SUB
        self.document(100);invoice=self.document(100,kind=M.KIND_INVOICE);b=self.ready(self.batch())
        self.assertEqual(b.items[0].invoice_document_id,invoice.id)
        SUB.designate(self.s,b,[invoice.id]);self.s.commit()
        self.assertIsNone(b.items[0].invoice_document_id)
        self.assertEqual(float(SUB.covered(b.items[0])),100)
        B.refresh_review(self.s,b)
        self.assertIsNone(b.items[0].invoice_document_id)
        self.assertEqual(b.items[0].voucher_type,'替票（已补）')
        self.assertEqual(EX.category_summary(b)['total'],100)

    def test_multiple_substitutes_cover_only_remaining_gap_and_preserve_unused_amount(self):
        from app.services import substitute as SUB
        self.document(100);a=self.document(25,kind=M.KIND_INVOICE);c=self.document(90,kind=M.KIND_INVOICE)
        b=self.ready(self.batch());SUB.designate(self.s,b,[a.id,c.id]);self.s.commit()
        summaries=SUB.plan(self.s,b)[1]
        self.assertEqual([row['used'] for row in summaries],[25,75])
        self.assertEqual([row['remaining'] for row in summaries],[0,15])
        self.assertEqual(len(b.items),1)
        self.assertEqual(EX.category_summary(b)['inv_ledger'],100)

    def test_insufficient_substitute_and_deferred_expense_leave_explicit_gap(self):
        from app.services import substitute as SUB, material_check as MC
        self.document(100);self.document(200,self.now+timedelta(hours=1))
        invoice=self.document(50,kind=M.KIND_INVOICE);b=self.ready(self.batch())
        SUB.designate(self.s,b,[invoice.id]);self.s.commit()
        self.assertEqual(MC.for_batch(self.s,b)['invoice_gap_total'],250)
        RV.decide(self.s,b,[1],'defer');self.s.commit()
        self.assertEqual(float(SUB.covered(b.items[0])),0)
        self.assertEqual(float(SUB.covered(b.items[1])),50)
        self.assertEqual(MC.for_batch(self.s,b)['invoice_gap_total'],150)

    def test_substitute_invoice_budget_is_not_reused_across_drafts(self):
        from app.services import substitute as SUB
        from app.services.invoice_usage import available
        self.document(60);invoice=self.document(100,kind=M.KIND_INVOICE)
        first=self.ready(self.batch());SUB.designate(self.s,first,[invoice.id]);self.s.commit()
        self.document(80,self.now+timedelta(days=20))
        second,_=B.create_batch(self.s,self.now+timedelta(days=19),self.now+timedelta(days=21))
        self.ready(second);SUB.designate(self.s,second,[invoice.id]);self.s.commit()
        EX.build_ledger(self.s,first)
        EX.build_ledger(self.s,second)
        self.assertEqual(float(self.s.get(M.BatchInvoiceUse,(second.id,invoice.id)).amount),40)
        self.assertEqual(EX.category_summary(second)['sub_total'],40)
        self.assertEqual(float(available(self.s,invoice)),0)

    def test_invalid_substitute_designation_changes_nothing_and_does_not_use_payment_as_invoice(self):
        from app.services import substitute as SUB
        payment=self.document(100);valid=self.document(50,kind=M.KIND_INVOICE)
        invalid=self.document(None,kind=M.KIND_INVOICE);b=self.ready(self.batch())
        for ids in [[payment.id],[valid.id,invalid.id]]:
            with self.assertRaises(ValueError):SUB.designate(self.s,b,ids)
            self.s.rollback()
            self.assertEqual(SUB.invoice_ids(self.s,b),[])

    def test_substitute_reservations_roll_back_if_ledger_render_fails(self):
        from app.services import substitute as SUB
        from app.services.invoice_usage import available
        self.document(100);invoice=self.document(150,kind=M.KIND_INVOICE);b=self.ready(self.batch())
        SUB.designate(self.s,b,[invoice.id]);self.s.commit()
        with patch('app.services.export._render_ledger',side_effect=RuntimeError('fixture failure')):
            with self.assertRaises(RuntimeError):EX.build_ledger(self.s,b)
        self.assertIsNone(self.s.get(M.BatchInvoiceUse,(b.id,invoice.id)))
        self.assertEqual(float(available(self.s,invoice)),150)
        self.assertEqual(float(SUB.covered(b.items[0])),100)
        self.assertNotEqual(b.status,M.B_DONE)

    def test_substitute_information_is_visible_in_admin_api_and_mobile_summary(self):
        from app.services import substitute as SUB
        b,_,sub=self.substitute_fixture();SUB.designate(self.s,b,[sub.id]);self.s.commit()
        client=TestClient(app);client.cookies.set(auth.COOKIE,auth.make_token('admin'))
        page=client.get(f'/admin/batches/{b.id}').text
        self.assertIn('本批使用 359.00 元，剩余 19.63 元',page)
        self.assertIn('费用缺票金额 0.00',page)
        response=client.get(f'/batches/{b.id}',headers={'Authorization':'Bearer regression-api-token'}).json()
        self.assertEqual(response['invoice_check']['substitute_covered_total'],359)
        self.assertAlmostEqual(sum(it['substitute_amount'] for it in response['items']),359)
        self.assertIn('已补替票 359.00',str(H._summary_lines(EX.category_summary(b))))

    def test_feishu_rich_file_caption_in_title_is_preserved_for_substitute_intent(self):
        from app.im.feishu.channel import _post_text, _post_media
        body={'title':'这一份作为替票','content':[[]],'files':[{'file_key':'file-123','file_name':'invoice.pdf'}]}
        self.assertEqual(_post_text(body),'这一份作为替票')
        self.assertEqual(list(_post_media(body)),[('file-123','invoice.pdf')])

    def test_platforms_and_identifier_types_are_distinct(self):
        for platform,typ in [('alipay','订单号'),('wechat','订单号'),('alipay','商户订单号')]:
            self.document(10,parsed={'order_no':'12345678','payment_platform':platform,'order_type':typ})
        self.assertEqual(len(self.batch().items),3)

    def test_unlabeled_orders_and_no_order_are_not_amount_deduped(self):
        self.document(10);self.document(10)
        self.assertEqual(len(self.batch().items),2)

    def test_parser_supports_labeled_alphanumeric_orders(self):
        data=parsers.read_shot([('支付宝',0,.1,.2,.03),('-10.00',0,.2,.2,.03),
            ('订单号',.1,.5,.2,.03),('AB-12345678',.5,.5,.3,.03)])
        self.assertEqual(data['order_no'],'AB-12345678')
        self.assertEqual(data['payment_platform'],'alipay')
        self.assertEqual(data['order_type'],'订单号')

    def test_ingest_retains_duplicate_raw_files(self):
        def parse(doc):
            doc.amount=10;doc.occurred_at=self.now;doc.status=M.ST_PARSED
            doc.parsed={'order_no':'12345678','order_type':'订单号','payment_platform':'wechat'}
        with patch('app.services.ingest.parse_document',side_effect=parse):
            first,new=ingest.ingest_bytes(self.s,b'raw-one','one.png')
            second,new2=ingest.ingest_bytes(self.s,b'raw-two','two.png')
        self.assertTrue(new);self.assertFalse(new2)
        self.assertEqual(first.id,second.id)
        self.assertEqual(self.s.query(M.Document).count(),2)
        self.assertEqual(self.s.query(M.PaymentDuplicate).count(),1)

    def test_chat_review_decisions_and_admin_page(self):
        self.document(10);b=self.batch()
        c=M.Conversation(platform='feishu',chat_id='chat',state=S.CONFIRMING,
            context={'awaiting':'review'},batch_id=b.id)
        self.s.add(c);self.s.commit()
        with patch('app.conversation.handlers._propose') as propose:
            self.assertTrue(H._review_command(Channel(),self.s,c,SimpleNamespace(text='核对 全部 纳入',chat_id='chat')))
            propose.assert_called_once()
        client=TestClient(app);client.cookies.set(auth.COOKIE,auth.make_token('admin'))
        for path in [f'/admin/batches/{b.id}',f'/admin/documents/{b.items[0].document_id}']:
            self.assertEqual(client.get(path).status_code,200)
        response=client.post(f'/admin/batches/{b.id}/review',data={'seq':1,'decision':'defer'},follow_redirects=False)
        self.assertEqual(response.status_code,302)
        self.s.expire_all()
        self.assertEqual(b.items[0].evidence.decision,'defer')

    def test_concurrent_order_uploads_converge(self):
        def parse(doc):
            doc.amount=10;doc.occurred_at=self.now;doc.status=M.ST_PARSED
            doc.parsed={'order_no':'12345678','order_type':'订单号','payment_platform':'wechat'}
        def upload(i):
            with DB.SessionLocal() as session:
                return ingest.ingest_bytes(session,f'raw-{i}'.encode(),f'{i}.png')[0].id
        with patch('app.services.ingest.parse_document',side_effect=parse):
            with ThreadPoolExecutor(max_workers=4) as pool:
                ids=list(pool.map(upload,range(4)))
        self.assertEqual(len(set(ids)),1)
        self.assertEqual(self.s.query(M.Document).count(),4)
        self.assertEqual(len(self.batch().items),1)

    def test_concurrent_identical_file_uploads_converge(self):
        def parse(doc):
            doc.amount=10;doc.occurred_at=self.now;doc.status=M.ST_PARSED;doc.parsed={}
        def upload(i):
            with DB.SessionLocal() as session:
                return ingest.ingest_bytes(session,b'identical',f'same.png')[0].id
        with patch('app.services.ingest.parse_document',side_effect=parse):
            with ThreadPoolExecutor(max_workers=4) as pool:
                ids=list(pool.map(upload,range(4)))
        self.assertEqual(len(set(ids)),1)
        self.assertEqual(self.s.query(M.Document).count(),1)

    def test_legacy_order_backfill_requires_review_not_double_expense(self):
        old=self.document(10,parsed={'order_no':'2026070122001234567890'})
        DB.init_db()
        new=self.document(10,parsed={'order_no':'2026070122001234567890','order_type':'订单号','payment_platform':'alipay'})
        batch=self.ready(self.batch())
        self.assertEqual(len(batch.items),1)
        self.assertTrue(self.s.get(M.PaymentDuplicate,new.id).conflict)
        with self.assertRaisesRegex(ValueError,'冲突'):EX.build_ledger(self.s,batch)
        dedup.resolve(self.s,new.id,'same')
        EX.build_ledger(self.s,batch)
        self.assertEqual(batch.items[0].document_id,old.id)

    def test_explicit_distinct_order_remains_two_expenses(self):
        parsed={'order_no':'12345678','order_type':'订单号','payment_platform':'wechat'}
        self.document(10,parsed=parsed);other=self.document(11,parsed=parsed)
        dedup.sync(self.s);self.s.commit()
        dedup.resolve(self.s,other.id,'distinct')
        self.assertEqual(len(self.batch().items),2)

    def test_exclude_persists_and_defer_returns_next_time(self):
        self.document(10);self.document(20,self.now+timedelta(hours=1))
        b=self.batch()
        RV.decide(self.s,b,[1],'exclude');RV.decide(self.s,b,[2],'defer');self.s.commit()
        later=self.batch()
        self.assertEqual([int(it.amount) for it in later.items],[20])
        RV.decide(self.s,b,[1],'include');self.s.commit()
        self.assertEqual(len(self.batch().items),2)

    def test_later_screenshot_of_reimbursed_itinerary_is_blocked(self):
        self.trips(1);first=self.ready(self.batch());EX.build_ledger(self.s,first)
        self.document(10)
        later=self.ready(self.batch())
        self.assertEqual(len(later.items),1)
        with self.assertRaisesRegex(ValueError,'已报销'):EX.build_ledger(self.s,later)

    def test_old_draft_gains_missing_trips_preserving_details(self):
        pay=self.document(10);self.trips(2)
        b=M.Batch(period_start=self.now,period_end=self.now+timedelta(days=1),status=M.B_DRAFT)
        b.items=[M.ExpenseItem(seq=1,document_id=pay.id,amount=10,occurred_at=self.now,detail='旧明细',category='交通费')]
        self.s.add(b);self.s.commit()
        B.ensure_review(self.s,b)
        self.assertEqual(len(b.items),2)
        self.assertEqual(b.items[0].detail,'旧明细')
        self.assertEqual(len(RV.pending(b)),1)
        B.ensure_review(self.s,b)
        self.assertEqual(len(b.items),2)

    def test_api_exposes_cross_check_and_persists_decisions(self):
        self.document(10);self.trips(2)
        client=TestClient(app);client.headers['Authorization']='Bearer regression-api-token'
        body={'start':'2026-07-01T00:00:00+08:00','end':'2026-07-04T23:59:59+08:00'}
        result=client.post('/batches',json=body)
        self.assertEqual(result.status_code,200,result.text)
        data=result.json();bid=data['batch_id']
        self.assertEqual(len(data['unmatched_trips']),1)
        self.assertEqual(len(data['candidates']),2)
        result=client.patch(f'/batches/{bid}/items',json=[{'seq':2,'decision':'defer'}])
        self.assertEqual(result.status_code,200,result.text)
        result=client.get(f'/batches/{bid}')
        self.assertEqual(result.json()['items'][1]['review']['decision'],'defer')
        invalid=client.post('/batches/preview',json={'start':body['end'],'end':body['start']})
        self.assertEqual(invalid.status_code,422)

    def test_finished_batch_and_payment_are_immutable_via_api(self):
        doc=self.document(10);b=self.ready(self.batch());EX.build_ledger(self.s,b)
        client=TestClient(app);client.headers['Authorization']='Bearer regression-api-token'
        self.assertEqual(client.patch(f'/batches/{b.id}/items',json=[{'seq':1,'detail':'改掉'}]).status_code,409)
        self.assertEqual(client.patch(f'/batches/{b.id}/people',json={'requester':'改掉'}).status_code,409)
        self.assertEqual(client.patch(f'/documents/{doc.id}',json={'amount':99}).status_code,409)

    def test_partial_aggregate_invoice_can_finish_deferred_trips_later(self):
        for i in range(2):self.document(10,self.now+timedelta(hours=i))
        self.trips(3)
        invoice=self.document(30,kind=M.KIND_INVOICE)
        first=self.batch()
        for it in RV.pending(first):RV.decide(self.s,first,[it.seq],'defer')
        for it in RV.selected(first):it.detail='交通';it.category='交通费'
        first.requester=first.handler='测试';self.s.commit()
        EX.build_ledger(self.s,first)
        self.assertEqual(invoice.status,M.ST_PARSED)
        self.assertEqual(self.s.get(M.InvoiceBalance,invoice.id).used,20)
        later=self.ready(self.batch())
        self.assertEqual(len(later.items),1)
        self.assertEqual(later.items[0].invoice_document_id,invoice.id)
        EX.build_ledger(self.s,later)
        self.assertEqual(self.s.get(M.InvoiceBalance,invoice.id,populate_existing=True).used,30)
        self.assertEqual(invoice.status,M.ST_USED)

    def test_invoice_capacity_blocks_overuse_across_batches(self):
        self.document(10)
        invoice=self.document(10,kind=M.KIND_INVOICE)
        first=self.ready(self.batch());EX.build_ledger(self.s,first)
        self.document(10,self.now+timedelta(hours=2))
        later=self.ready(self.batch())
        later.items[0].invoice_document_id=invoice.id
        later.items[0].invoice_amount=10
        self.s.commit()
        with self.assertRaisesRegex(ValueError,'额度'):EX.build_ledger(self.s,later)
        self.assertEqual(self.s.get(M.InvoiceBalance,invoice.id,populate_existing=True).used,10)

    def test_deferred_payment_can_be_reimbursed_after_first_batch_done(self):
        self.document(10);self.document(20,self.now+timedelta(hours=1))
        first=self.ready(self.batch())
        RV.decide(self.s,first,[2],'defer');self.s.commit()
        EX.build_ledger(self.s,first)
        later=self.ready(self.batch())
        self.assertEqual([int(it.amount) for it in later.items],[20])
        EX.build_ledger(self.s,later)
        self.assertEqual(later.status,M.B_DONE)

    def test_invalid_money_patch_is_rejected(self):
        doc=self.document(10)
        client=TestClient(app);client.headers['Authorization']='Bearer regression-api-token'
        self.assertEqual(client.patch(f'/documents/{doc.id}',json={'amount':-1}).status_code,422)
        client.cookies.set(auth.COOKIE,auth.make_token('admin'))
        self.assertEqual(client.post(f'/admin/documents/{doc.id}',data={'amount':'not-money'}).status_code,400)
        self.assertEqual(client.post(f'/admin/documents/{doc.id}',data={'amount':'Infinity'}).status_code,400)
        self.s.refresh(doc);self.assertEqual(doc.amount,10)

    def test_pair_and_decision_survive_reopening_session(self):
        self.document(10);self.document(10);self.trips(1)
        b=self.batch();pay=b.items[0];trip=next(it for it in b.items if not it.document_id)
        RV.pair(self.s,b,pay.seq,trip.seq)
        RV.decide(self.s,b,[b.items[1].seq],'defer');self.s.commit()
        with DB.SessionLocal() as another:
            reopened=another.get(M.Batch,b.id)
            self.assertEqual(len(RV.selected(reopened)),1)
            self.assertEqual(reopened.items[0].evidence.facts['amount_source'],'payment')
            self.assertEqual(reopened.items[0].evidence.itinerary_document_id,trip.evidence.itinerary_document_id)

    def test_incomplete_itinerary_row_is_listed_and_manually_correctable(self):
        self.document(None,kind=M.KIND_ITINERARY,parsed={'rows':[{'n':1,'time':'unknown','amt':None,'route':'A → B'}],'total':None})
        b=self.ready(self.batch())
        self.assertEqual(len(b.items),1)
        self.assertEqual(b.items[0].evidence.kind,'unparsed')
        with self.assertRaisesRegex(ValueError,'金额|时间'):EX.build_ledger(self.s,b)
        RV.correct_trip(self.s,b,1,10,self.now);self.s.commit()
        result=EX.build_ledger(self.s,b)
        self.assertIn('缺支付截图',result[2])
        self.assertIn('支付截图    材料/      0 张',result[2])
        self.assertTrue(b.items[0].evidence.facts['corrected_by_user'])

    def test_ambiguous_bulk_include_requires_pairing_first(self):
        self.document(10);self.document(10);self.trips(1)
        b=self.batch()
        with self.assertRaisesRegex(ValueError,'配对'):
            RV.decide(self.s,b,[it.seq for it in b.items],'include')
        self.assertEqual(len(RV.pending(b)),3)

    def test_timezone_aware_trip_correction_uses_configured_local_time(self):
        self.trips(1);b=self.batch()
        client=TestClient(app);client.headers['Authorization']='Bearer regression-api-token'
        response=client.patch(f'/batches/{b.id}/items',json=[{'seq':1,'amount':12,'occurred_at':'2026-07-01T01:05:00Z'}])
        self.assertEqual(response.status_code,200,response.text)
        self.s.expire_all()
        self.assertEqual(b.items[0].occurred_at,self.now+timedelta(minutes=5))

    def test_startup_and_health_with_new_tables(self):
        with patch('app.im.runner.start_all'),patch('app.pipeline.ocr.engine.available',return_value='manual'),patch('app.pipeline.ocr.engine.describe',return_value='test'):
            with TestClient(app) as client:
                self.assertEqual(client.get('/health').status_code,200)
                self.assertEqual(client.get('/documents').status_code,401)
                client.cookies.set(auth.COOKIE,auth.make_token('admin'))
                for path in ['/admin','/admin/documents','/admin/batches','/admin/templates','/admin/settings']:
                    self.assertEqual(client.get(path).status_code,200)

    def test_late_screenshot_complements_existing_trip_candidate(self):
        self.trips(1);b=self.batch()
        self.assertIsNone(b.items[0].document_id)
        b.items[0].detail='已填写用途';b.items[0].category='交通费';self.s.commit()
        doc=self.document(10)
        B.refresh_review(self.s,b)
        self.assertEqual(len(b.items),1)
        self.assertEqual(b.items[0].seq,1)
        self.assertEqual(b.items[0].document_id,doc.id)
        self.assertEqual(b.items[0].document.id,doc.id)
        self.assertEqual(b.items[0].detail,'已填写用途')
        self.assertEqual(b.items[0].evidence.kind,'matched')
        self.assertFalse(RV.pending(b))
        b.requester=b.handler='测试';self.s.commit()
        EX.build_datasheet(self.s,b)
        self.assertEqual(EX._rows(b)[0]['_doc'].id,doc.id)

    def test_refresh_preserves_deferred_decision(self):
        self.trips(1);b=self.batch()
        RV.decide(self.s,b,[1],'defer');self.s.commit()
        self.document(10)
        B.refresh_review(self.s,b)
        self.assertEqual(len(b.items),1)
        self.assertEqual(b.items[0].evidence.decision,'defer')
        self.assertEqual(len(RV.selected(b)),0)

    def test_export_and_material_rows_use_same_chronological_order(self):
        self.document(10);self.trips(2);b=self.batch()
        trip=next(it for it in b.items if not it.document_id)
        RV.correct_trip(self.s,b,trip.seq,7,self.now-timedelta(minutes=10))
        self.ready(b)
        rows=EX._rows(b)
        self.assertEqual([r['amount'] for r in rows],[7,10])
        text=EX.build_ledger(self.s,b)[2]
        self.assertIn('第 2 行的支付凭证',text)
        self.assertIn(f'候选 {trip.seq}：纳入，导出第 1 行',text)

    def conversation(self, batch, state=S.CONFIRMING, chat_id='void-chat'):
        conv=M.Conversation(platform='feishu',chat_id=chat_id,user_id='alice',
            state=state,context={'awaiting':'review','history':[{'role':'user','text':'整理'}]},batch_id=batch.id)
        self.s.add(conv);self.s.commit()
        return conv

    def chat_message(self, text, chat_id='void-chat', message_id='void-message'):
        return SimpleNamespace(text=text,chat_id=chat_id,user_id='alice',message_id=message_id,
                               has_files=False,is_p2p=True,raw={})

    def intent_client(self, *actions):
        return SimpleNamespace(complete=Mock(return_value=json.dumps({'actions':list(actions)})))

    def test_intent_pure_attachments_do_not_call_intent_or_enrichment_models(self):
        payment=self.document(10);invoice=self.document(10,kind=M.KIND_INVOICE)
        conv=S.get_or_create(self.s,'feishu','void-chat','alice');channel=Channel()
        msg=self.chat_message('  ');msg.has_files=True
        msg.attachments=[SimpleNamespace(filename=d.filename,fetch=lambda:b'fixture') for d in [payment,invoice]]
        with patch('app.services.llm.get_client',side_effect=AssertionError('pure attachments must not call model')) as model:
            with patch.object(ingest,'ingest_bytes',side_effect=[(payment,False),(invoice,False)]):
                self.assertEqual(H._on_files(channel,self.s,conv,msg),2)
        model.assert_not_called()
        self.assertEqual(conv.context['last_attachment_ids'],[payment.id,invoice.id])
        self.assertEqual(conv.context['dialogue'][-2]['attachment_ids'],[payment.id,invoice.id])

    def test_intent_pure_attachment_refresh_keeps_decisions_without_model(self):
        self.document(10);b=self.ready(self.batch());conv=self.conversation(b)
        document=self.document(20,self.now+timedelta(hours=1))
        msg=self.chat_message('');msg.has_files=True
        msg.attachments=[SimpleNamespace(filename=document.filename,fetch=lambda:b'fixture')]
        with patch('app.services.llm.get_client',side_effect=AssertionError('no intent')) as model:
            with patch.object(ingest,'ingest_bytes',return_value=(document,True)):
                H._on_files(Channel(),self.s,conv,msg)
        model.assert_not_called()
        self.assertEqual(len(b.items),2)
        self.assertEqual(b.items[0].evidence.decision,'include')
        self.assertEqual(b.items[1].evidence.decision,'pending')

    def test_intent_pdf_caption_uses_same_message_file_and_then_checks_gap(self):
        from app.services import substitute as SUB
        b,_,invoice=self.substitute_fixture();conv=self.conversation(b);channel=Channel()
        previous=self.document(999,kind=M.KIND_INVOICE)
        conv.context={**conv.context,'last_attachment_ids':[previous.id]};self.s.commit()
        msg=self.chat_message('拿这份票补上这批缺的，顺便看看还差多少钱');msg.has_files=True
        msg.attachments=[SimpleNamespace(filename=invoice.filename,fetch=lambda:b'fixture')]
        client=self.intent_client({'action':'substitute','reference':'attached'},
                                  {'action':'inspect','topic':'materials'})
        with patch('app.services.llm.get_client',return_value=client):
            with patch.object(ingest,'ingest_bytes',return_value=(invoice,True)):
                H._on_files(channel,self.s,conv,msg)
        client.complete.assert_called_once()
        payload=json.loads(client.complete.call_args.args[1])
        self.assertEqual(payload['facts']['attached_ids'],[invoice.id])
        self.assertEqual(SUB.invoice_ids(self.s,b),[invoice.id])
        self.assertIn('本批使用 359.00 元，剩余 19.63 元',str(channel.messages))
        self.assertIn('发票覆盖不足 0 笔',str(channel.messages))

    def test_intent_pure_text_query_uses_real_facts_and_keeps_workflow(self):
        b,_,_=self.substitute_fixture();conv=self.conversation(b);channel=Channel()
        before=[(float(it.amount),float(it.invoice_amount),it.detail,it.category) for it in b.items]
        client=self.intent_client({'action':'inspect','topic':'materials'})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(channel,self.s,conv,self.chat_message('我传的票够不够抵这批费用？'))
        client.complete.assert_called_once()
        self.assertIn('359.00',str(channel.messages))
        self.assertEqual(before,[(float(it.amount),float(it.invoice_amount),it.detail,it.category) for it in b.items])
        self.assertEqual(conv.context['awaiting'],'review')

    def test_intent_natural_bulk_category_works_during_review_without_legacy_amend(self):
        self.document(10);self.trips(1);b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        client=self.intent_client({'action':'update','all_items':True,'category':'交通费','from_sources':True})
        with patch('app.services.llm.get_client',return_value=client), patch.object(H,'_amend',side_effect=AssertionError('no second intent parser')):
            H._on_text(channel,self.s,conv,self.chat_message('统一归交通这一类吧，说明照行程上的写就行'))
        client.complete.assert_called_once()
        self.assertEqual(b.items[0].detail,'A0 → B0')
        self.assertEqual(b.items[0].category,'交通费')
        self.assertIn('已更新 1 笔',str(channel.messages))

    def test_intent_natural_review_decision_is_applied_to_explicit_candidates(self):
        self.document(10);self.document(20,self.now+timedelta(hours=1))
        b=self.batch();conv=self.conversation(b)
        client=self.intent_client({'action':'review_decision','seqs':[1,2],'decision':'include'})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(Channel(),self.s,conv,self.chat_message('这两笔都报进去，别落下了'))
        self.assertEqual([it.evidence.decision for it in b.items],['include','include'])
        client.complete.assert_called_once()

    def test_intent_recent_file_reference_survives_separate_message(self):
        from app.services import substitute as SUB
        b,_,invoice=self.substitute_fixture();conv=self.conversation(b);channel=Channel()
        msg=self.chat_message('');msg.has_files=True
        msg.attachments=[SimpleNamespace(filename=invoice.filename,fetch=lambda:b'fixture')]
        with patch.object(ingest,'ingest_bytes',return_value=(invoice,True)):
            H._on_files(channel,self.s,conv,msg)
        client=self.intent_client({'action':'substitute','reference':'recent'})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(channel,self.s,conv,self.chat_message('刚传给你的那份就拿来补缺口吧'))
        self.assertEqual(SUB.invoice_ids(self.s,b),[invoice.id])
        payload=json.loads(client.complete.call_args.args[1])
        self.assertEqual(payload['facts']['recent_ids'],[invoice.id])
        self.assertTrue(any(row.get('attachment_ids')==[invoice.id] for row in payload['dialogue']))

    def test_intent_singular_reference_does_not_pick_one_of_multiple_invoices(self):
        from app.services import substitute as SUB
        self.document(100);b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        docs=[self.document(50,kind=M.KIND_INVOICE) for _ in range(2)]
        msg=self.chat_message('这一份补上');msg.has_files=True
        msg.attachments=[SimpleNamespace(filename=doc.filename,fetch=lambda:b'fixture') for doc in docs]
        client=self.intent_client({'action':'substitute','reference':'attached'})
        with patch('app.services.llm.get_client',return_value=client), patch.object(ingest,'ingest_bytes',side_effect=[(d,True) for d in docs]):
            result=H._on_files(channel,self.s,conv,msg)
        self.assertEqual(result,2);self.assertFalse(result.complete)
        self.assertEqual(SUB.invoice_ids(self.s,b),[])
        self.assertIn('多张发票',str(channel.messages))

    def test_intent_partial_upload_failure_preserves_files_but_skips_caption_actions(self):
        from app.services import substitute as SUB
        b,_,invoice=self.substitute_fixture();conv=self.conversation(b);channel=Channel()
        msg=self.chat_message('这两张都用作替票');msg.has_files=True
        msg.attachments=[SimpleNamespace(filename=invoice.filename,fetch=lambda:b'fixture'),
                         SimpleNamespace(filename='failed.pdf',fetch=lambda:None)]
        client=self.intent_client({'action':'substitute','reference':'attached','plural':True})
        with patch('app.services.llm.get_client',return_value=client),patch.object(ingest,'ingest_bytes',return_value=(invoice,True)):
            result=H._on_files(channel,self.s,conv,msg)
        client.complete.assert_called_once()
        self.assertFalse(result.complete)
        self.assertEqual(SUB.invoice_ids(self.s,b),[])
        self.assertTrue((settings.blob_dir/invoice.rel_path).exists())
        self.assertIn('附件未全部收到',str(channel.messages))

    def test_intent_schema_rejects_amount_changes_and_unknown_actions(self):
        self.document(10);b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        for action in [{'action':'update','updates':[{'seq':1,'amount':999}]},{'action':'run_sql','sql':'delete'}]:
            client=self.intent_client(action)
            with patch('app.services.llm.get_client',return_value=client):
                result=H._on_text(channel,self.s,conv,self.chat_message('请处理我刚说的要求'))
            self.assertIs(result,H.UNHANDLED)
            client.complete.assert_called_once()
            self.assertEqual(b.items[0].amount,10)

    def test_intent_stale_snapshot_prevents_write_after_model_returns(self):
        self.document(10);b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        def understand(*args,**kwargs):
            b.items[0].amount=11;self.s.commit()
            return json.dumps({'actions':[{'action':'update','all_items':True,'category':'办公费'}]})
        client=SimpleNamespace(complete=Mock(side_effect=understand))
        with patch('app.services.llm.get_client',return_value=client):
            result=H._on_text(channel,self.s,conv,self.chat_message('统一调成办公支出'))
        self.assertIs(result,H.UNHANDLED)
        self.assertEqual(b.items[0].category,'交通费')
        self.assertIn('发生变化',str(channel.messages))

    def test_intent_first_failed_step_prevents_following_export(self):
        self.document(10);b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        client=self.intent_client({'action':'substitute','reference':'explicit','document_ids':[99999]},
                                  {'action':'generate','target':'datasheet'})
        with patch('app.services.llm.get_client',return_value=client),patch.object(H,'_export') as export:
            H._on_text(channel,self.s,conv,self.chat_message('用那张票补上，然后重新出表'))
        export.assert_not_called()
        self.assertFalse(b.datasheet_path)
        self.assertIn('后续操作未执行',str(channel.messages))

    def test_intent_query_after_datasheet_does_not_accidentally_finalize(self):
        self.document(10);b=self.ready(self.batch());EX.build_datasheet(self.s,b)
        conv=self.conversation(b,state=S.SHEET_REVIEW);channel=Channel()
        client=self.intent_client({'action':'inspect','topic':'materials'})
        with patch('app.services.llm.get_client',return_value=client),patch.object(H,'_make_ledger') as ledger:
            H._on_text(channel,self.s,conv,self.chat_message('先别出表，看看还差多少票'))
        ledger.assert_not_called()
        self.assertEqual(b.status,M.B_READY)
        self.assertEqual(conv.state,S.SHEET_REVIEW)
        self.assertIn('10.00',str(channel.messages))

    def test_intent_caption_failure_keeps_progress_and_does_not_claim_success(self):
        b,_,invoice=self.substitute_fixture();conv=self.conversation(b);channel=Channel()
        msg=self.chat_message('你知道这张该怎么处理吧');msg.has_files=True
        msg.attachments=[SimpleNamespace(filename=invoice.filename,fetch=lambda:b'fixture')]
        client=SimpleNamespace(complete=Mock(side_effect=RuntimeError('offline')))
        with patch('app.services.llm.get_client',return_value=client),patch.object(ingest,'ingest_bytes',return_value=(invoice,True)):
            result=H._on_files(channel,self.s,conv,msg)
        self.assertFalse(result.complete)
        client.complete.assert_called_once()
        self.assertEqual(conv.batch_id,b.id)
        self.assertIn(invoice.id,conv.context['last_attachment_ids'])
        self.assertIn('本句操作未执行',str(channel.messages))

    def test_intent_history_retains_caption_queries_and_export_receipts(self):
        self.document(10);b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        client=self.intent_client({'action':'generate','target':'datasheet'})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(channel,self.s,conv,self.chat_message('帮我把明细表做出来'))
        self.assertEqual(conv.state,S.SHEET_REVIEW)
        self.assertTrue(any('帮我把明细表做出来' in row['text'] for row in conv.context['dialogue']))
        self.assertTrue(any('已发送文件' in row['text'] for row in conv.context['dialogue']))
        client=self.intent_client({'action':'inspect','topic':'status'})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(channel,self.s,conv,self.chat_message('刚才那个任务现在怎样了'))
        payload=json.loads(client.complete.call_args.args[1])
        self.assertTrue(any('帮我把明细表做出来' in row['text'] for row in payload['dialogue']))

    def test_intent_natural_cancel_voids_current_draft(self):
        self.document(10);b=self.ready(self.batch());conv=self.conversation(b)
        client=self.intent_client({'action':'cancel'})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(Channel(),self.s,conv,self.chat_message('这批先不要了，留着原件我下次重新弄'))
        self.assertEqual(b.status,M.B_VOID)
        self.assertIsNone(conv.batch_id)

    def test_intent_conflict_review_uses_server_targets_and_then_generates(self):
        first,second=self.order_pair();b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        H._send_order_cards(channel,self.s,conv,self.chat_message('核对'),b)
        client=self.intent_client({'action':'identity','decision':'same','document_id':second.id},
                                  {'action':'generate','target':'datasheet'})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(channel,self.s,conv,self.chat_message('副件就是这笔的另一个截图，合并后继续生成'))
        self.assertFalse(self.s.get(M.PaymentDuplicate,second.id).conflict)
        self.assertTrue(b.datasheet_path)
        self.assertEqual(len(b.items),1)
        self.assertEqual(b.items[0].amount,first.amount)
        self.assertIn('只计一次费用',str(channel.messages))

    def test_intent_generic_confirmation_does_not_resolve_order_conflict(self):
        _,second=self.order_pair();b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        client=self.intent_client({'action':'confirm'})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(channel,self.s,conv,self.chat_message('嗯继续下一步吧'))
        self.assertTrue(self.s.get(M.PaymentDuplicate,second.id).conflict)
        self.assertFalse(b.datasheet_path)

    def test_intent_read_receipt_uses_actual_result_not_model_reply(self):
        self.document(10);b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        b.items[0].category='办公费';self.s.commit()
        client=self.intent_client({'action':'update','all_items':True,'category':'办公费'})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(channel,self.s,conv,self.chat_message('都按办公支出处理'))
        self.assertIn('无需重复修改',str(channel.messages))
        self.assertNotIn('已更新 1 笔',str(channel.messages))

    def test_intent_excluded_candidate_is_not_changed_by_model_update(self):
        self.document(10);b=self.ready(self.batch());RV.decide(self.s,b,[1],'exclude');self.s.commit()
        conv=self.conversation(b);old=b.items[0].detail;channel=Channel()
        client=self.intent_client({'action':'update','updates':[{'seq':1,'detail':'错误修改'}]})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(channel,self.s,conv,self.chat_message('改一下第一笔说明'))
        self.assertEqual(b.items[0].detail,old)
        self.assertIn('先核对纳入决定',str(channel.messages))

    def test_intent_organize_natural_period_and_switch_confirmation(self):
        self.document(10)
        conv=S.get_or_create(self.s,'feishu','void-chat','alice');channel=Channel()
        client=self.intent_client({'action':'organize','start':'2026-07-01','end':'2026-07-03'})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(channel,self.s,conv,self.chat_message('帮我处理七月前三天这些报销'))
        first=self.s.get(M.Batch,conv.batch_id)
        self.assertEqual(first.period_end,datetime(2026,7,3,23,59,59,999999))
        client=self.intent_client({'action':'organize','start':'2026-08-01','end':'2026-08-31'})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(channel,self.s,conv,self.chat_message('改整理八月那一批吧'))
        self.assertEqual(conv.batch_id,first.id)
        self.assertEqual(conv.context['awaiting'],'switch_batch')
        client=self.intent_client({'action':'continue_current'})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(channel,self.s,conv,self.chat_message('先算了，继续眼前这批'))
        self.assertNotEqual(conv.context['awaiting'],'switch_batch')
        self.assertEqual(conv.batch_id,first.id)

    def test_intent_invalid_period_does_not_create_batch(self):
        conv=S.get_or_create(self.s,'feishu','void-chat','alice');channel=Channel()
        client=self.intent_client({'action':'organize','start':'2026-09-31','end':'2026-11-30'})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(channel,self.s,conv,self.chat_message('把这段时间整理出来'))
        self.assertIsNone(conv.batch_id)
        self.assertEqual(list(self.s.scalars(select(M.Batch))),[])
        self.assertIn('日期无效',str(channel.messages))

    def test_intent_keep_only_also_defers_other_pending_candidates(self):
        for i in range(3):self.document(10,self.now+timedelta(hours=i))
        b=self.batch();conv=self.conversation(b)
        client=self.intent_client({'action':'keep_only','seqs':[1]})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(Channel(),self.s,conv,self.chat_message('只要第一笔，其他先不要'))
        self.assertEqual([it.evidence.decision for it in b.items],['include','defer','defer'])
        self.assertEqual(conv.context['awaiting'],'confirm')

    def test_intent_people_and_ledger_are_executed_in_order(self):
        self.document(10);b=self.ready(self.batch());EX.build_datasheet(self.s,b)
        b.requester=b.handler=None;self.s.commit()
        conv=self.conversation(b,state=S.ASK_PEOPLE);S.transition(self.s,conv,S.ASK_PEOPLE,awaiting='people')
        client=self.intent_client({'action':'people','requester':'张三','handler':'张三'},
                                  {'action':'generate','target':'ledger'})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(Channel(),self.s,conv,self.chat_message('我和经办人都是张三，就用这个名字出最终台账'))
        self.assertEqual((b.requester,b.handler),('张三','张三'))
        self.assertEqual(b.status,M.B_DONE)
        self.assertTrue(Path(b.ledger_path).exists())
        client.complete.assert_called_once()

    def test_intent_ordinary_statement_clarifies_without_changing_invoice_role(self):
        from app.services import substitute as SUB
        b,_,invoice=self.substitute_fixture();conv=self.conversation(b);channel=Channel()
        msg=self.chat_message('这是发票');msg.has_files=True
        msg.attachments=[SimpleNamespace(filename=invoice.filename,fetch=lambda:b'fixture')]
        client=self.intent_client({'action':'clarify','question':'这份发票需要作为本批替票吗？'})
        with patch('app.services.llm.get_client',return_value=client),patch.object(ingest,'ingest_bytes',return_value=(invoice,True)):
            H._on_files(channel,self.s,conv,msg)
        self.assertEqual(SUB.invoice_ids(self.s,b),[])
        self.assertIn('需要明确',str(channel.messages))

    def test_intent_partial_update_is_rolled_back_when_a_target_is_invalid(self):
        self.document(10);b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        before=b.items[0].detail
        client=self.intent_client({'action':'update','updates':[{'seq':1,'detail':'不应保存'},{'seq':999,'detail':'不存在'}]})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(channel,self.s,conv,self.chat_message('改第一笔和刚才说的另一笔说明'))
        self.assertEqual(b.items[0].detail,before)
        self.assertIn('无法确定',str(channel.messages))

    def test_intent_rejects_terminal_action_before_other_steps(self):
        self.document(10);b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        client=self.intent_client({'action':'generate','target':'datasheet'},
                                  {'action':'update','all_items':True,'category':'办公费'})
        with patch('app.services.llm.get_client',return_value=client),patch.object(H,'_export') as export:
            H._on_text(channel,self.s,conv,self.chat_message('先生成明细表再把类别变一下'))
        export.assert_not_called()
        self.assertEqual(b.items[0].category,'交通费')
        self.assertIn('本句操作未执行',str(channel.messages))

    def test_intent_first_identity_confirmation_displays_current_conflict_before_resolving(self):
        _,second=self.order_pair();b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        client=self.intent_client({'action':'identity','decision':'same','document_id':second.id})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(channel,self.s,conv,self.chat_message('这两个截图是同一笔呀'))
        self.assertTrue(self.s.get(M.PaymentDuplicate,second.id).conflict)
        self.assertIn('order_review_prompt',conv.context)
        self.assertIn('订单冲突',str(channel.messages))

    def test_intent_completed_batch_cannot_be_modified_by_late_plan(self):
        self.document(10);b=self.ready(self.batch());EX.build_ledger(self.s,b)
        conv=self.conversation(b);channel=Channel();before=b.items[0].detail
        client=self.intent_client({'action':'update','all_items':True,'detail':'不应修改'})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(channel,self.s,conv,self.chat_message('统一换个说明吧'))
        self.assertEqual(b.items[0].detail,before)
        self.assertEqual(b.status,M.B_DONE)

    def test_intent_caption_rejection_is_not_marked_done_by_message_handler(self):
        b,_,invoice=self.substitute_fixture();conv=self.conversation(b);channel=Channel()
        reactions=[];channel.react=lambda mid,emoji:reactions.append(emoji)
        msg=self.chat_message('把这里不明确的事情都替我办好');msg.has_files=True
        msg.attachments=[SimpleNamespace(filename=invoice.filename,fetch=lambda:b'fixture')]
        client=SimpleNamespace(complete=Mock(side_effect=RuntimeError('offline')))
        with patch('app.services.llm.get_client',return_value=client),patch.object(ingest,'ingest_bytes',return_value=(invoice,True)):
            H.handle(channel,msg)
        self.assertEqual(reactions[-1],H.EMOJI_FAIL)
        self.assertIn('本句操作未执行',str(channel.messages))

    def test_intent_replayed_message_does_not_repeat_model_or_business_action(self):
        self.document(10);b=self.ready(self.batch());self.conversation(b);channel=Channel()
        client=self.intent_client({'action':'update','all_items':True,'category':'办公费'})
        msg=self.chat_message('全都归到办公支出',message_id='intent-replay')
        with patch('app.services.llm.get_client',return_value=client):
            H.handle(channel,msg);H.handle(channel,msg)
        client.complete.assert_called_once()
        self.s.expire_all()
        self.assertEqual(b.items[0].category,'办公费')

    def test_intent_natural_pair_and_unpair_use_existing_match_validation(self):
        self.different_amount_materials();b=self.september_batch();conv=self.conversation(b);channel=Channel()
        client=self.intent_client({'action':'pair','all_options':True})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(channel,self.s,conv,self.chat_message('你列的三组都是对应的，合起来吧'))
        self.assertEqual(len(RV.selected(b)),3)
        self.assertFalse(RV.pending(b))
        client=self.intent_client({'action':'unpair','seq':1})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(channel,self.s,conv,self.chat_message('第一组看错了，拆开重新核对'))
        self.assertEqual(len(b.items),4)
        self.assertTrue(RV.pending(b))

    def test_intent_plural_caption_can_designate_multiple_attached_invoices(self):
        from app.services import substitute as SUB,material_check as MC
        self.document(100);b=self.ready(self.batch());conv=self.conversation(b);channel=Channel()
        docs=[self.document(50,kind=M.KIND_INVOICE) for _ in range(2)]
        msg=self.chat_message('这两份全拿来补这批');msg.has_files=True
        msg.attachments=[SimpleNamespace(filename=d.filename,fetch=lambda:b'fixture') for d in docs]
        client=self.intent_client({'action':'substitute','reference':'attached','plural':True})
        with patch('app.services.llm.get_client',return_value=client),patch.object(ingest,'ingest_bytes',side_effect=[(d,True) for d in docs]):
            outcome=H._on_files(channel,self.s,conv,msg)
        self.assertTrue(outcome.complete)
        self.assertEqual(SUB.invoice_ids(self.s,b),[d.id for d in docs])
        self.assertEqual(MC.for_batch(self.s,b)['invoice_gap_total'],0)

    def test_intent_platform_file_metadata_is_not_treated_as_user_text(self):
        from app.im.feishu.channel import FeishuChannel
        adapter=FeishuChannel.__new__(FeishuChannel)
        adapter._download=Mock(return_value=b'fixture')
        document=self.document(10,kind=M.KIND_INVOICE)
        event=SimpleNamespace(event=SimpleNamespace(sender=None,message=SimpleNamespace(
            message_type='file',content=json.dumps({'file_key':'file-1','file_name':'这一份作为替票.pdf'}),
            message_id='only-metadata',chat_id='void-chat',chat_type='p2p')))
        msg=adapter._to_inbound(event)
        self.assertEqual(msg.text,'')
        conv=S.get_or_create(self.s,'feishu','void-chat','alice')
        with patch('app.services.llm.get_client',side_effect=AssertionError('metadata is not user intent')) as model:
            with patch.object(ingest,'ingest_bytes',return_value=(document,True)):
                H._on_files(Channel(),self.s,conv,msg)
        model.assert_not_called()

    def test_intent_empty_unsupported_message_is_explained_without_model(self):
        conv=S.get_or_create(self.s,'feishu','void-chat','alice');channel=Channel()
        msg=self.chat_message('');msg.raw={'message_type':'merge_forward'}
        with patch('app.services.llm.get_client',side_effect=AssertionError('unsupported type')) as model:
            result=H._on_text(channel,self.s,conv,msg)
        model.assert_not_called()
        self.assertIs(result,H.UNHANDLED)
        self.assertIn('合并转发',str(channel.messages))

    def test_intent_noop_after_datasheet_keeps_file_and_confirmation_stage(self):
        self.document(10);b=self.ready(self.batch());EX.build_datasheet(self.s,b)
        conv=self.conversation(b,state=S.SHEET_REVIEW);previous=b.datasheet_path
        client=self.intent_client({'action':'update','all_items':True,'category':'交通费'})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(Channel(),self.s,conv,self.chat_message('全归交通这一类'))
        self.assertEqual(conv.state,S.SHEET_REVIEW)
        self.assertEqual(b.datasheet_path,previous)
        client=self.intent_client({'action':'confirm'})
        with patch('app.services.llm.get_client',return_value=client):
            H._on_text(Channel(),self.s,conv,self.chat_message('那继续吧'))
        self.assertEqual(b.status,M.B_DONE)

    def test_intent_model_request_releases_database_transaction(self):
        self.document(10);b=self.ready(self.batch());conv=self.conversation(b)
        observed=[]
        def complete(*args,**kwargs):
            observed.append(self.s.in_transaction())
            return json.dumps({'actions':[{'action':'inspect','topic':'materials'}]})
        with patch('app.services.llm.get_client',return_value=SimpleNamespace(complete=complete)):
            H._on_text(Channel(),self.s,conv,self.chat_message('现在还差什么材料'))
        self.assertEqual(observed,[False])

    def test_intent_offline_fallback_still_rejects_stale_snapshot(self):
        self.document(10);b=self.ready(self.batch());b.items[0].category='办公费';self.s.commit()
        conv=self.conversation(b);channel=Channel()
        def fail(*args,**kwargs):
            b.items[0].detail='等待期间改变';self.s.commit()
            raise RuntimeError('offline')
        with patch('app.services.llm.get_client',return_value=SimpleNamespace(complete=fail)):
            H._on_text(channel,self.s,conv,self.chat_message('都是交通费'))
        self.assertEqual(b.items[0].category,'办公费')
        self.assertIn('发生变化',str(channel.messages))

    def test_intent_unavailable_attachment_type_is_explained_without_model(self):
        conv=S.get_or_create(self.s,'feishu','void-chat','alice');channel=Channel()
        msg=self.chat_message('');msg.raw={'message_type':'file'}
        with patch('app.services.llm.get_client',side_effect=AssertionError('empty failed attachment')) as model:
            result=H._on_text(channel,self.s,conv,msg)
        model.assert_not_called()
        self.assertIs(result,H.UNHANDLED)
        self.assertIn('取不出可用的单据',str(channel.messages))

    def test_void_preserves_records_originals_and_restores_materials(self):
        from app.services.batch_lifecycle import void_batch
        a=self.document(10);b=self.document(20,self.now+timedelta(hours=1));c=self.document(30,self.now+timedelta(hours=2))
        original={d.id:(settings.blob_dir/d.rel_path).read_bytes() for d in (a,b,c)}
        batch=self.ready(self.batch())
        RV.decide(self.s,batch,[1],'exclude');self.s.commit()
        other=self.batch()
        c_item=next(i for i in other.items if i.document_id==c.id)
        RV.decide(self.s,other,[c_item.seq],'exclude');self.s.commit()
        conv=self.conversation(batch)
        old_items=[(i.id,i.seq,i.detail,i.evidence.decision) for i in batch.items]
        void_batch(self.s,batch)
        self.assertEqual(batch.status,M.B_VOID)
        self.assertEqual(old_items,[(i.id,i.seq,i.detail,i.evidence.decision) for i in batch.items])
        self.assertIsNone(conv.batch_id);self.assertEqual(conv.state,S.IDLE);self.assertEqual(conv.context,{})
        self.assertEqual([x.batch_id for x in self.s.scalars(select(M.ReviewExclusion))],[other.id])
        for d in (a,b,c):
            self.assertEqual((settings.blob_dir/d.rel_path).read_bytes(),original[d.id])
            self.assertNotEqual(d.status,M.ST_USED)
        later=self.batch()
        self.assertEqual({i.document_id for i in later.items},{a.id,b.id})
        self.assertEqual(self.s.query(M.Batch).count(),3)

    def test_void_accepts_all_unfinished_states_and_is_idempotent(self):
        from app.services.batch_lifecycle import void_batch
        self.document(10)
        for status in M.B_EDITABLE:
            with self.subTest(status=status):
                b=self.batch();b.status=status;self.s.commit()
                ids=[i.id for i in b.items]
                void_batch(self.s,b);void_batch(self.s,b)
                self.assertEqual(b.status,M.B_VOID)
                self.assertEqual([i.id for i in b.items],ids)

    def test_void_rejects_completed_batch_and_keeps_claims(self):
        from app.services.batch_lifecycle import void_batch
        doc=self.document(10);b=self.ready(self.batch());EX.build_ledger(self.s,b)
        claims=[x.key for x in self.s.scalars(select(M.ReimbursementClaim))]
        with self.assertRaisesRegex(ValueError,'已出表'):void_batch(self.s,b)
        self.assertEqual(b.status,M.B_DONE)
        self.assertEqual(doc.status,M.ST_USED)
        self.assertEqual([x.key for x in self.s.scalars(select(M.ReimbursementClaim))],claims)

    def test_voiding_other_draft_does_not_release_completed_payment(self):
        from app.services.batch_lifecycle import void_batch
        doc=self.document(10)
        first=self.ready(self.batch());second=self.ready(self.batch())
        EX.build_ledger(self.s,first);void_batch(self.s,second)
        self.assertEqual(first.status,M.B_DONE);self.assertEqual(second.status,M.B_VOID)
        self.assertEqual(doc.status,M.ST_USED)
        self.assertEqual(len(self.batch().items),0)

    def test_chat_cancel_voids_reviewed_draft_and_keeps_datasheet(self):
        self.document(10);b=self.ready(self.batch());EX.build_datasheet(self.s,b)
        path=Path(b.datasheet_path);before=path.read_bytes()
        conv=self.conversation(b,state=S.SHEET_REVIEW)
        channel=Channel();H.handle(channel,self.chat_message('取消'))
        self.s.expire_all()
        self.assertEqual(b.status,M.B_VOID)
        self.assertEqual(path.read_bytes(),before)
        self.assertEqual(conv.state,S.IDLE);self.assertIsNone(conv.batch_id)
        self.assertTrue(any('已作废' in str(msg) for msg in channel.messages))
        self.assertEqual(len(self.batch().items),1)

    def test_cancel_without_draft_and_after_completion_are_safe(self):
        self.document(10);b=self.ready(self.batch());EX.build_ledger(self.s,b)
        conv=self.conversation(b)
        self.assertIsNone(S.cancel(self.s,conv))
        self.assertEqual(b.status,M.B_DONE);self.assertIsNone(conv.batch_id)
        self.assertIsNone(S.cancel(self.s,conv))
        self.assertEqual(self.s.query(M.Batch).count(),1)

    def test_cancel_command_requires_explicit_intent(self):
        for text in ('取消','取消当前草稿','作废这次整理','算了','重来'):
            self.assertEqual(S.command_for(text,S.CONFIRMING)['cmd'],S.CMD_CANCEL)
        for text in ('不要取消','先别取消','取消第2笔'):
            command=S.command_for(text,S.CONFIRMING)
            self.assertTrue(command is None or command['cmd']!=S.CMD_CANCEL)

    def test_void_api_authentication_and_all_mutation_guards(self):
        doc=self.document(10);b=self.ready(self.batch())
        client=TestClient(app)
        self.assertEqual(client.post(f'/batches/{b.id}/void').status_code,401)
        client.headers['Authorization']='Bearer regression-api-token'
        self.assertEqual(client.post('/batches/99999/void').status_code,404)
        self.assertEqual(client.post(f'/batches/{b.id}/void').json()['status'],M.B_VOID)
        self.assertEqual(client.post(f'/batches/{b.id}/void').status_code,200)
        self.assertEqual(client.patch(f'/batches/{b.id}/items',json=[{'seq':1,'detail':'changed'}]).status_code,409)
        self.assertEqual(client.patch(f'/batches/{b.id}/people',json={'requester':'changed'}).status_code,409)
        self.assertEqual(client.post(f'/batches/{b.id}/propose').status_code,409)
        self.assertEqual(client.post(f'/batches/{b.id}/refresh').status_code,409)
        self.assertEqual(client.post(f'/batches/{b.id}/pair',json={'payment_seq':1,'trip_seq':2}).status_code,409)
        self.assertEqual(client.get(f'/batches/{b.id}').json()['status'],M.B_VOID)
        self.s.expire_all()
        self.assertEqual(b.items[0].detail,'出差交通')
        self.assertEqual(b.requester,'测试')
        for export in (EX.build_datasheet,EX.build_ledger):
            with self.assertRaisesRegex(ValueError,'已作废'):export(self.s,b)
        self.assertEqual(doc.status,M.ST_PARSED)

    def test_admin_void_button_readonly_history_and_guards(self):
        doc=self.document(10);b=self.ready(self.batch());self.conversation(b)
        client=TestClient(app)
        self.assertEqual(client.post(f'/admin/batches/{b.id}/void',follow_redirects=False).status_code,302)
        self.s.refresh(b);self.assertEqual(b.status,M.B_DRAFT)
        client.cookies.set(auth.COOKIE,auth.make_token('admin'))
        self.assertIn(f'action="/admin/batches/{b.id}/void"',client.get('/admin/batches').text)
        self.assertIn('作废草稿',client.get(f'/admin/batches/{b.id}').text)
        response=client.post(f'/admin/batches/{b.id}/void',follow_redirects=False)
        self.assertEqual(response.status_code,302)
        html=client.get(f'/admin/batches/{b.id}').text
        self.assertIn('已作废',html);self.assertIn('出差交通',html)
        for action in ('void','people','items','review','refresh','pair','facts'):
            self.assertNotIn(f'action="/admin/batches/{b.id}/{action}"',html)
        self.assertNotIn(f'action="/admin/batches/{b.id}/void"',client.get('/admin/batches').text)
        self.assertEqual(client.post(f'/admin/batches/{b.id}/people',data={'requester':'changed'}).status_code,409)
        self.assertEqual(client.post(f'/admin/batches/{b.id}/items',data={'detail_1':'changed'}).status_code,409)
        self.assertEqual(client.post(f'/admin/batches/{b.id}/refresh').status_code,409)
        self.assertEqual(client.get(f'/admin/documents/{doc.id}/raw').content,(settings.blob_dir/doc.rel_path).read_bytes())

    def test_stale_session_cannot_edit_or_export_void_batch(self):
        from app.services.batch_lifecycle import void_batch
        self.document(10);b=self.ready(self.batch())
        with DB.SessionLocal() as stale:
            old=stale.get(M.Batch,b.id)
            self.assertEqual(old.status,M.B_DRAFT)
            void_batch(self.s,b)
            with self.assertRaisesRegex(ValueError,'已作废'):RV.decide(stale,old,[1],'include')
            stale.rollback()
            with self.assertRaisesRegex(ValueError,'已作废'):EX.build_ledger(stale,old)
            with self.assertRaisesRegex(ValueError,'已作废'):EX.build_datasheet(stale,old)
        self.s.refresh(b);self.assertEqual(b.status,M.B_VOID)

    def test_void_and_export_concurrency_never_resurrects_batch(self):
        import threading
        from app.services import batch_lifecycle as lifecycle
        for independent_locks in (False,True):
            with self.subTest(independent_locks=independent_locks):
                self.document(10,self.now+timedelta(hours=int(independent_locks)))
                b=self.ready(self.batch());bid=b.id
                barrier=threading.Barrier(2)
                def execute(action):
                    with DB.SessionLocal() as session:
                        batch=session.get(M.Batch,bid);barrier.wait(timeout=5)
                        try:
                            if action=='void':lifecycle.void_batch(session,batch)
                            else:EX.build_ledger(session,batch)
                            return action
                        except ValueError:return None
                lock=lifecycle.LOCK if not independent_locks else threading.RLock()
                with patch('app.services.batch_lifecycle.LOCK',lock):
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        results=list(pool.map(execute,['void','export']))
                self.s.expire_all()
                self.assertEqual(sum(r is not None for r in results),1)
                if b.status==M.B_VOID:
                    self.assertIn('void',results)
                    self.assertFalse(list(self.s.scalars(select(M.ReimbursementClaim).where(M.ReimbursementClaim.batch_id==bid))))
                else:
                    self.assertEqual(b.status,M.B_DONE);self.assertIn('export',results)

    def test_switching_batch_preserves_or_explicitly_voids_old_draft(self):
        self.document(10);b=self.batch();conv=self.conversation(b)
        channel=Channel();organize=self.chat_message('整理 2026-07-01 至 2026-07-31')
        H._on_text(channel,self.s,conv,organize)
        self.assertEqual(conv.context['awaiting'],'switch_batch')
        H._on_text(channel,self.s,conv,self.chat_message('继续当前批次'))
        self.assertEqual(conv.batch_id,b.id);self.assertEqual(b.status,M.B_DRAFT)
        self.assertEqual(conv.context['awaiting'],'review')
        H._on_text(channel,self.s,conv,organize)
        with patch('app.conversation.handlers._organize') as next_batch:
            H._on_text(channel,self.s,conv,self.chat_message('放弃'))
            next_batch.assert_called_once()
        self.assertEqual(b.status,M.B_VOID);self.assertIsNone(conv.batch_id)

    def test_model_response_cannot_update_draft_voided_while_waiting(self):
        from app.services.batch_lifecycle import void_batch
        self.document(10);b=self.batch()
        RV.decide(self.s,b,[1],'include');self.s.commit()
        conv=self.conversation(b)
        def proposal(*args,**kwargs):
            with DB.SessionLocal() as another:
                void_batch(another,another.get(M.Batch,b.id))
            return {1:{'detail':'late response','category':'交通费','needs':[]}}
        with patch('app.services.enrich.propose',side_effect=proposal):
            H._propose(Channel(),self.s,conv,self.chat_message('确认'),b)
        self.s.expire_all()
        self.assertEqual(b.status,M.B_VOID);self.assertIsNone(b.items[0].detail)
        self.assertIsNone(conv.batch_id);self.assertEqual(conv.state,S.IDLE)

    def test_amend_releases_review_transaction_before_export(self):
        self.document(10);b=self.ready(self.batch());conv=self.conversation(b)
        observed=[]
        with patch('app.services.llm.get_client',return_value=SimpleNamespace(complete=lambda *a,**k:'{"proceed":true}')):
            with patch('app.conversation.handlers._confirm',side_effect=lambda *a:observed.append(self.s.in_transaction())):
                H._amend(Channel(),self.s,conv,self.chat_message('继续'),)
        self.assertEqual(observed,[False])

    def test_screenshot_dialogue_24_categories_uses_sources_and_does_not_loop(self):
        for i in range(24):
            d=self.document(10,self.now+timedelta(hours=i));d.merchant='滴滴轻享打车'
        self.s.commit();self.trips(24);self.document(240,kind=M.KIND_INVOICE)
        b=self.batch();conv=self.conversation(b);channel=Channel()
        S.transition(self.s,conv,S.CONFIRMING,awaiting='manual_detail')
        with patch('app.services.llm.get_client',side_effect=RuntimeError('offline')) as model:
            H._on_text(channel,self.s,conv,self.chat_message('都是交通费'))
            self.assertTrue(all(it.category=='交通费' and it.detail for it in b.items))
            self.assertIn('A0 → B0',b.items[0].detail)
            self.assertIn('补全 24 笔费用说明',str(channel.messages))
            self.assertNotIn('24 笔待填',str(channel.messages))
            H._on_text(channel,self.s,conv,self.chat_message('当前材料齐了没？'))
            status=str(channel.messages[-1])
            self.assertIn('缺支付截图 0 笔',status)
            self.assertIn('发票覆盖不足 0 笔',status)
            self.assertIn('费用的说明和类别均已填写',status)
            H._on_text(channel,self.s,conv,self.chat_message('什么明细？'))
            self.assertIn('A0 → B0',str(channel.messages[-1]))
            before=[(it.detail,it.category) for it in b.items]
            b.datasheet_path='previous.xlsx';self.s.commit()
            H._on_text(channel,self.s,conv,self.chat_message('全部都是交通费'))
            self.assertIn('已经是交通费',str(channel.messages[-1]))
            self.assertEqual(before,[(it.detail,it.category) for it in b.items])
            self.assertEqual(b.datasheet_path,'previous.xlsx')
            self.assertEqual(model.call_count,4)  # 四条文字均先尝试统一理解，离线时使用明确指令降级。
        self.assertEqual(conv.state,S.CONFIRMING)
        self.assertEqual(b.status,M.B_DRAFT)
        self.assertTrue(all(word not in it.detail for it in b.items for word in ['通勤','客户拜访','出差']))

    def test_material_questions_report_real_missing_sources_without_mutating_fields(self):
        self.document(10);self.trips(2);b=self.ready(self.batch())
        conv=self.conversation(b);S.transition(self.s,conv,S.CONFIRMING,awaiting='confirm')
        channel=Channel();before=[(it.detail,it.category,it.evidence.decision) for it in b.items]
        with patch('app.services.llm.get_client',side_effect=AssertionError('query must not use model')):
            for text in ['材料齐全了吗？','还缺哪些材料？','这些没有行程单吗？']:
                H._on_text(channel,self.s,conv,self.chat_message(text))
                answer=str(channel.messages[-1])
                self.assertIn('缺支付截图 1 笔',answer)
                self.assertIn('发票覆盖不足 2 笔',answer)
                self.assertIn('费用的说明和类别均已填写',answer)
                self.assertEqual(before,[(it.detail,it.category,it.evidence.decision) for it in b.items])
        self.assertEqual(conv.context['awaiting'],'confirm')
        self.assertFalse(b.datasheet_path)

    def test_material_query_during_review_keeps_review_decisions(self):
        self.document(10);b=self.batch();conv=self.conversation(b);channel=Channel()
        with patch('app.services.llm.get_client',side_effect=AssertionError('no model')):
            H._on_text(channel,self.s,conv,self.chat_message('当前材料齐了没？'))
        self.assertIn('待核对决定 1 笔',str(channel.messages))
        self.assertIn('当前尚未纳入费用',str(channel.messages))
        self.assertNotIn('说明和类别均已填写',str(channel.messages))
        self.assertEqual(conv.context['awaiting'],'review')
        self.assertEqual(b.items[0].evidence.decision,'pending')

    def test_bulk_category_without_known_sources_asks_for_exact_missing_field(self):
        for i in range(24):self.document(10,self.now+timedelta(hours=i))
        b=self.batch();RV.decide(self.s,b,[it.seq for it in b.items],'include');self.s.commit()
        conv=self.conversation(b);S.transition(self.s,conv,S.CONFIRMING,awaiting='manual_detail')
        channel=Channel()
        with patch('app.services.llm.get_client',side_effect=AssertionError('no model')):
            H._on_text(channel,self.s,conv,self.chat_message('都是交通费'))
        text=str(channel.messages)
        self.assertIn('24 笔缺费用说明',text)
        self.assertIn('等 24 笔',text)
        self.assertNotIn('缺费用类别',text)
        self.assertTrue(all(it.category=='交通费' and not it.detail for it in b.items))

    def test_amend_model_receives_routes_invoice_items_and_existing_category(self):
        self.document(10);self.trips(1)
        invoice=self.document(10,kind=M.KIND_INVOICE,parsed={'items':['客运服务']})
        b=self.batch();it=b.items[0];it.category='交通费';self.s.commit()
        conv=self.conversation(b);captured=[]
        def complete(system,user):
            captured.append(json.loads(user))
            return json.dumps({'updates':[{'seq':1,'detail':'客户拜访：A0 → B0'}]})
        with patch('app.services.llm.get_client',return_value=SimpleNamespace(complete=complete)):
            H._amend(Channel(),self.s,conv,self.chat_message('这笔是客户拜访'))
        row=captured[0]['条目'][0]
        self.assertEqual(row['起止地点'],'A0 → B0')
        self.assertEqual(row['发票项目'],'客运服务')
        self.assertEqual(row['已确认类别'],'交通费')
        self.assertTrue(row['行程单']);self.assertTrue(row['支付截图']);self.assertTrue(row['发票'])
        self.assertEqual(it.detail,'客户拜访：A0 → B0')
        self.assertEqual(it.invoice_document_id,invoice.id)

    def test_proposal_fallback_uses_facts_preserves_manual_content_and_excludes_others(self):
        self.document(10);self.trips(3);b=self.batch()
        self.ready(b)
        b.items[0].detail=None;b.items[0].category='差旅费'
        b.items[1].detail='用户填写的说明';b.items[1].category=None
        RV.decide(self.s,b,[3],'defer');self.s.commit()
        old=b.items[2].detail;conv=self.conversation(b);channel=Channel()
        with patch('app.services.enrich.propose',return_value={}):
            H._propose(channel,self.s,conv,self.chat_message('确认'),b)
        self.assertEqual(b.items[0].detail,'A0 → B0')
        self.assertEqual(b.items[0].category,'差旅费')
        self.assertEqual(b.items[1].detail,'用户填写的说明')
        self.assertEqual(b.items[1].category,'交通费')
        self.assertEqual(b.items[2].detail,old)
        self.assertNotIn('出差',b.items[0].detail)
        self.assertIn('回「确认」',str(channel.messages))

    def test_confirm_missing_fields_proposes_from_sources_before_exporting(self):
        self.document(10);self.trips(1);b=self.batch();conv=self.conversation(b)
        with patch('app.services.enrich.propose',return_value={}):
            with patch('app.conversation.handlers._export') as export:
                H._confirm(Channel(),self.s,conv,self.chat_message('确认'))
                export.assert_not_called()
                self.assertEqual(b.items[0].detail,'A0 → B0')
                H._confirm(Channel(),self.s,conv,self.chat_message('确认'))
                export.assert_called_once()

    def test_bulk_category_preserves_user_description_and_nonselected_candidates(self):
        self.document(10);self.trips(2);b=self.batch();self.ready(b)
        b.items[0].detail='用户原有说明'
        RV.decide(self.s,b,[2],'defer');self.s.commit()
        original=(b.items[1].detail,b.items[1].category,b.items[1].evidence.decision)
        conv=self.conversation(b)
        with patch('app.services.llm.get_client',side_effect=AssertionError('no model')):
            H._amend(Channel(),self.s,conv,self.chat_message('全部都是差旅费'))
        self.assertEqual(b.items[0].detail,'用户原有说明')
        self.assertEqual(b.items[0].category,'差旅费')
        self.assertEqual((b.items[1].detail,b.items[1].category,b.items[1].evidence.decision),original)

    def test_generic_model_update_does_not_modify_excluded_candidate(self):
        self.document(10);self.trips(2);b=self.ready(self.batch())
        RV.decide(self.s,b,[2],'exclude');self.s.commit();conv=self.conversation(b)
        before=(b.items[1].detail,b.items[1].category)
        response={'updates':[{'seq':2,'detail':'wrong','category':'办公费'}]}
        with patch('app.services.llm.get_client',return_value=SimpleNamespace(complete=lambda *a,**k:json.dumps(response))):
            H._amend(Channel(),self.s,conv,self.chat_message('修改第2笔'))
        self.assertEqual((b.items[1].detail,b.items[1].category),before)

    def test_ledger_flow_releases_review_transaction_before_export(self):
        self.document(10);b=self.ready(self.batch());EX.build_datasheet(self.s,b)
        conv=self.conversation(b,state=S.SHEET_REVIEW)
        observed=[]
        def build(session,batch):
            observed.append(session.in_transaction())
            raise RuntimeError('stop after observing export boundary')
        with patch('app.services.export.build_ledger',side_effect=build):
            H._make_ledger(Channel(),self.s,conv,self.chat_message('出台账'))
        self.assertEqual(observed,[False])

    def different_amount_materials(self):
        payments=[(datetime(2026,9,4,7,57),152.4),(datetime(2026,9,4,21,50),174.3),
                  (datetime(2026,9,15,8,4),162.3)]
        pays=[self.document(amount,when) for when,amount in payments]
        rows=[{'n':1,'time':'2026-09-04 08:06','amt':113.4,'route':'文冲 → 广州南站'},
              {'n':2,'time':'2026-09-04 21:58','amt':128.3,'route':'广州南站 → 文冲'},
              {'n':3,'time':'2026-09-15 08:12','amt':116.3,'route':'文冲 → 广州南站'}]
        itinerary=self.document(None,kind=M.KIND_ITINERARY,parsed={'rows':rows,'total':358})
        return pays,itinerary

    def september_batch(self):
        return B.create_batch(self.s,datetime(2026,9,1),datetime(2026,9,30,23,59,59))[0]

    def test_reported_three_different_amount_pairs_are_suggested(self):
        self.different_amount_materials();b=self.september_batch()
        self.assertEqual(len(b.items),3)
        self.assertEqual(len(RV.pending(b)),3);self.assertFalse(RV.selected(b))
        self.assertTrue(all(it.evidence.kind=='amount_mismatch' for it in b.items))
        self.assertEqual([it.evidence.facts['time_difference_minutes'] for it in b.items],[9,8,8])
        self.assertEqual([it.evidence.facts['amount_difference'] for it in b.items],[39,46,46])
        self.assertEqual([it.evidence.facts['trip_amount'] for it in b.items],[113.4,128.3,116.3])
        self.assertEqual([float(it.amount) for it in b.items],[152.4,174.3,162.3])
        with self.assertRaisesRegex(ValueError,'核对'):EX.build_datasheet(self.s,b)

    def test_confirmed_different_amount_pairs_keep_payment_and_invoice_totals(self):
        self.different_amount_materials()
        invoice=self.document(358,datetime(2026,9,30),kind=M.KIND_INVOICE)
        b=self.ready(self.september_batch())
        self.assertEqual([float(it.invoice_amount) for it in b.items],[113.4,128.3,116.3])
        summary=EX.category_summary(b)
        self.assertEqual(summary['total'],489);self.assertEqual(summary['inv_ledger'],358)
        self.assertEqual(summary['sub_total'],131)
        EX.build_datasheet(self.s,b)
        wb=load_workbook(b.datasheet_path)
        self.assertIn('支付 152.40 元',wb['材料核对'].cell(2,8).value)
        result=EX.build_ledger(self.s,b)
        self.assertIn('行程 113.40 元',result[2]);self.assertIn('差额 +39.00 元',result[2])
        self.assertTrue(all(it.invoice_document_id==invoice.id for it in b.items))
        self.assertEqual(self.s.get(M.InvoiceBalance,invoice.id,populate_existing=True).used,358)

    def test_exact_amount_pairing_has_priority_over_nearer_different_amount(self):
        self.document(152.4)
        self.document(None,kind=M.KIND_ITINERARY,parsed={'rows':[
            {'n':1,'time':'2026-07-01 09:02','amt':113.4,'route':'nearby'},
            {'n':2,'time':'2026-07-01 09:10','amt':152.4,'route':'exact'}],'total':265.8})
        b=self.batch();pay=next(it for it in b.items if it.document_id)
        self.assertEqual(pay.evidence.kind,'matched');self.assertEqual(pay.evidence.decision,'include')
        self.assertEqual(pay.evidence.facts['route'],'exact')
        self.assertEqual(len(RV.pending(b)),1)

    def test_different_amount_many_to_many_is_not_guessed(self):
        self.document(152.4);self.document(174.3,self.now+timedelta(minutes=2))
        self.document(None,kind=M.KIND_ITINERARY,parsed={'rows':[
            {'n':1,'time':'2026-07-01 09:06','amt':113.4,'route':'A'},
            {'n':2,'time':'2026-07-01 09:08','amt':128.3,'route':'B'}],'total':241.7})
        b=self.batch()
        self.assertEqual(len(b.items),4)
        self.assertTrue(all(it.evidence.kind=='ambiguous' for it in b.items))
        with self.assertRaisesRegex(ValueError,'配对'):RV.decide(self.s,b,[it.seq for it in b.items],'include')

    def test_different_amount_window_and_money_constraints(self):
        row={'time_dt':self.now+timedelta(minutes=15),'amt':113.4}
        self.assertEqual(MT.different_amount_candidates([row],self.now,152.4),[row])
        row['time_dt']=self.now+timedelta(minutes=15,seconds=1)
        self.assertEqual(MT.different_amount_candidates([row],self.now,152.4),[])
        row['time_dt']=datetime(2026,7,2,0,5)
        self.assertEqual(MT.different_amount_candidates([row],datetime(2026,7,1,23,57),152.4),[row])
        row['time_dt']=self.now
        for amount in (None,0,-1,173.41,53.39,float('nan')):
            self.assertEqual(MT.different_amount_candidates([row],self.now,amount),[])

    def test_refresh_existing_six_candidates_suggests_three_without_reapproving(self):
        pays,doc=self.different_amount_materials()
        b=M.Batch(period_start=datetime(2026,9,1),period_end=datetime(2026,9,30,23,59,59),status=M.B_DRAFT)
        for seq,pay in zip((1,4,5),pays):
            b.items.append(M.ExpenseItem(seq=seq,document_id=pay.id,amount=pay.amount,occurred_at=pay.occurred_at,
                detail='原用途',category='交通费',evidence=M.ItemEvidence(kind='payment_only',decision='include',facts={'amount_source':'payment'})))
        for idx,row in enumerate(doc.parsed['rows']):
            b.items.append(M.ExpenseItem(seq=9+idx,occurred_at=datetime.strptime(row['time'],'%Y-%m-%d %H:%M'),
                amount=row['amt'],evidence=M.ItemEvidence(kind='trip_only',decision='pending',
                    itinerary_document_id=doc.id,trip_key=f'trip:{doc.sha256}:{idx}',facts={'amount_source':'itinerary'})))
        self.s.add(b);self.s.commit()
        B.refresh_review(self.s,b)
        self.assertEqual([it.seq for it in RV.pending(b)],[1,4,5])
        self.assertEqual(len(b.items),6);self.assertFalse(RV.selected(b))
        self.assertTrue(all(it.detail=='原用途' for it in b.items if it.document_id))
        self.assertTrue(all(it.evidence.facts.get('linked_to') for it in b.items if not it.document_id))

    def test_refresh_keeps_confirmed_pair_but_reopens_when_amount_changes(self):
        pays,_=self.different_amount_materials();b=self.ready(self.september_batch())
        B.refresh_review(self.s,b);self.assertFalse(RV.pending(b))
        pays[0].amount=153.4;self.s.commit()
        B.refresh_review(self.s,b)
        self.assertEqual([it.seq for it in RV.pending(b)],[1])
        self.assertEqual(b.items[0].evidence.facts['amount_difference'],40)

    def test_unpair_restores_candidates_and_is_respected_on_refresh(self):
        self.different_amount_materials()
        invoice=self.document(358,datetime(2026,9,30),kind=M.KIND_INVOICE)
        b=self.september_batch()
        trip=RV.unpair(self.s,b,1);self.s.commit()
        self.assertEqual(b.items[0].evidence.kind,'payment_only')
        self.assertIsNone(b.items[0].invoice_document_id)
        self.assertEqual(trip.invoice_document_id,invoice.id)
        self.assertEqual(float(trip.invoice_amount),113.4)
        self.assertEqual(float(b.items[0].amount),152.4)
        B.refresh_review(self.s,b)
        self.assertEqual(len(b.items),4)
        self.assertIsNone(b.items[0].evidence.trip_key)
        self.assertEqual(b.items[0].evidence.kind,'payment_only')
        self.assertEqual(trip.evidence.kind,'trip_only')
        self.assertTrue(b.items[0].evidence.facts['rejected_matches'])

    def test_different_amount_review_shows_evidence_and_can_unpair_in_chat(self):
        self.different_amount_materials();b=self.september_batch();conv=self.conversation(b)
        channel=Channel();H._review_notice(channel,self.s,conv,self.chat_message('核对'),b)
        message=str(channel.messages)
        for part in ('支付 152.40','行程 113.40','差额 +39.00','时间相差 9','解除配对'):
            self.assertIn(part,message)
        self.assertTrue(H._review_command(channel,self.s,conv,self.chat_message('解除配对 1')))
        self.assertEqual(len(b.items),4)
        client=TestClient(app);client.cookies.set(auth.COOKIE,auth.make_token('admin'))
        html=client.get(f'/admin/batches/{b.id}').text
        self.assertIn('支付 174.30',html);self.assertIn('不是同一笔，解除配对',html)

    def test_unpair_api_auth_and_void_guard(self):
        self.different_amount_materials();b=self.september_batch()
        client=TestClient(app)
        self.assertEqual(client.post(f'/batches/{b.id}/items/1/unpair').status_code,401)
        client.headers['Authorization']='Bearer regression-api-token'
        self.assertEqual(client.post(f'/batches/{b.id}/items/1/unpair').status_code,200)
        client.post(f'/batches/{b.id}/void')
        self.assertEqual(client.post(f'/batches/{b.id}/items/2/unpair').status_code,409)

    def test_refresh_respects_explicit_manual_confirmation_of_different_amount_pair(self):
        self.different_amount_materials();b=self.ready(self.september_batch())
        trip=RV.unpair(self.s,b,1);self.s.commit()
        RV.pair(self.s,b,1,trip.seq);self.s.commit()
        B.refresh_review(self.s,b)
        self.assertFalse(RV.pending(b))
        self.assertEqual(len(RV.selected(b)),3)
        self.assertEqual(RV.evidence_label(b.items[0].evidence),'金额不同，用户已确认关联')

    def ambiguous_match_materials(self, invoices=False):
        self.document(50);self.document(70,self.now+timedelta(minutes=2))
        self.document(None,kind=M.KIND_ITINERARY,parsed={'rows':[
            {'n':1,'time':'2026-07-01 09:05','amt':40,'route':'A'},
            {'n':2,'time':'2026-07-01 09:07','amt':60,'route':'B'}],'total':100})
        if invoices:
            self.document(40,kind=M.KIND_INVOICE);self.document(60,kind=M.KIND_INVOICE)
        return self.batch()

    def test_candidate_absolute_difference_sixty_in_both_directions(self):
        row={'time_dt':self.now+timedelta(minutes=15),'amt':100}
        for amount in (40,100,160):
            self.assertEqual(MT.different_amount_candidates([row],self.now,amount),[row])
        for amount in (39.99,160.01,-1,float('inf')):
            self.assertEqual(MT.different_amount_candidates([row],self.now,amount),[])
        row['amt']=60
        self.assertEqual(MT.different_amount_candidates([row],self.now,0),[row])
        row['amt']=999940
        self.assertEqual(MT.different_amount_candidates([row],self.now,1000000),[row])
        row['time_dt']=self.now+timedelta(minutes=15,seconds=1)
        self.assertEqual(MT.different_amount_candidates([row],self.now,1000000),[])

    def test_lower_payment_is_a_candidate_and_invoice_coverage_is_capped(self):
        self.document(60)
        self.document(None,kind=M.KIND_ITINERARY,parsed={'rows':[
            {'n':1,'time':'2026-07-01 09:05','amt':100,'route':'A'}],'total':100})
        invoice=self.document(100,kind=M.KIND_INVOICE)
        b=self.batch()
        self.assertEqual(len(b.items),1);self.assertEqual(b.items[0].evidence.kind,'amount_mismatch')
        self.assertEqual(RV.match_options(b)[0]['amount_difference'],-40)
        self.assertFalse(RV.selected(b))
        RV.confirm_matches(self.s,b,[{'payment_seq':1}])
        b.items[0].detail='交通';b.items[0].category='交通费';b.requester=b.handler='测试';self.s.commit()
        self.assertEqual(b.items[0].amount,60);self.assertEqual(b.items[0].invoice_amount,60)
        summary=EX.category_summary(b)
        self.assertEqual(summary['total'],60);self.assertEqual(summary['inv_ledger'],60)
        self.assertEqual(summary['sub_total'],0)
        EX.build_ledger(self.s,b)
        self.assertEqual(self.s.get(M.InvoiceBalance,invoice.id,populate_existing=True).used,60)

    def test_bulk_confirmation_unique_candidates(self):
        self.different_amount_materials();b=self.september_batch()
        options=RV.match_options(b)
        self.assertEqual(len(options),3)
        self.assertEqual(RV.confirm_matches(self.s,b,[{'payment_seq':row['payment_seq']} for row in options]),3)
        self.s.commit()
        self.assertEqual(len(RV.selected(b)),3);self.assertFalse(RV.pending(b))
        self.assertEqual([float(i.amount) for i in RV.selected(b)],[152.4,174.3,162.3])

    def test_all_ambiguous_combinations_are_offered_and_can_be_selected(self):
        b=self.ambiguous_match_materials()
        options=RV.match_options(b)
        self.assertEqual({(o['payment_seq'],o['trip_seq']) for o in options},{(1,3),(1,4),(2,3),(2,4)})
        self.assertTrue(any(o['amount_difference']<0 for o in options))
        self.assertFalse(RV.selected(b))
        RV.confirm_matches(self.s,b,[{'payment_seq':1,'trip_seq':3},{'payment_seq':2,'trip_seq':4}]);self.s.commit()
        self.assertEqual(len(RV.selected(b)),2);self.assertFalse(RV.pending(b))
        self.assertEqual([i.evidence.decision for i in b.items],['include','include','exclude','exclude'])

    def test_bulk_conflicts_and_invalid_choices_leave_everything_pending(self):
        b=self.ambiguous_match_materials()
        for choices in ([{'payment_seq':1,'trip_seq':3},{'payment_seq':2,'trip_seq':3}],
                        [{'payment_seq':1,'trip_seq':3},{'payment_seq':1,'trip_seq':4}],
                        [{'payment_seq':1,'trip_seq':3},{'payment_seq':2,'trip_seq':999}]):
            with self.assertRaises(ValueError):RV.confirm_matches(self.s,b,choices)
            self.assertEqual(len(RV.pending(b)),4);self.assertFalse(RV.selected(b))

    def test_late_bulk_pair_error_rolls_back_earlier_pairs(self):
        b=self.ambiguous_match_materials(invoices=True)
        unrelated=self.document(999,kind=M.KIND_INVOICE)
        b.items[1].invoice_document_id=unrelated.id;b.items[1].invoice_amount=70;self.s.commit()
        with self.assertRaisesRegex(ValueError,'不同发票'):
            RV.confirm_matches(self.s,b,[{'payment_seq':1,'trip_seq':3},{'payment_seq':2,'trip_seq':4}])
        self.assertFalse(RV.selected(b));self.assertEqual(len(RV.pending(b)),4)
        self.assertIsNone(b.items[0].invoice_document_id)
        self.assertEqual(b.items[1].invoice_document_id,unrelated.id)

    def test_bulk_api_exposes_options_requires_auth_and_confirms_atomically(self):
        b=self.ambiguous_match_materials();client=TestClient(app)
        body={'pairs':[{'payment_seq':1,'trip_seq':3},{'payment_seq':2,'trip_seq':4}]}
        self.assertEqual(client.post(f'/batches/{b.id}/matches/confirm',json=body).status_code,401)
        client.headers['Authorization']='Bearer regression-api-token'
        self.assertEqual(len(client.get(f'/batches/{b.id}').json()['match_options']),4)
        bad={'pairs':[{'payment_seq':1,'trip_seq':3},{'payment_seq':2,'trip_seq':3}]}
        self.assertEqual(client.post(f'/batches/{b.id}/matches/confirm',json=bad).status_code,409)
        self.s.expire_all();self.assertFalse(RV.selected(b))
        response=client.post(f'/batches/{b.id}/matches/confirm',json=body)
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json(),{'confirmed':2,'pending':0})
        client.post(f'/batches/{b.id}/void')
        self.assertEqual(client.post(f'/batches/{b.id}/matches/confirm',json=body).status_code,409)

    def test_bulk_admin_checkboxes_confirm_selected_candidates(self):
        self.different_amount_materials();b=self.september_batch()
        client=TestClient(app);client.cookies.set(auth.COOKIE,auth.make_token('admin'))
        html=client.get(f'/admin/batches/{b.id}').text
        self.assertIn('确认所选组合',html);self.assertIn('金额绝对差',html)
        self.assertEqual(html.count('name="combinations"'),3)
        response=client.post(f'/admin/batches/{b.id}/matches/confirm',data={'combinations':['1:linked','2:linked']},follow_redirects=False)
        self.assertEqual(response.status_code,302,response.text)
        self.s.expire_all();self.assertEqual(len(RV.selected(b)),2)
        self.assertEqual([it.seq for it in RV.pending(b)],[3])

    def test_bulk_chat_all_rejects_conflicts_then_explicit_selection_succeeds(self):
        b=self.ambiguous_match_materials();conv=self.conversation(b);channel=Channel()
        H._review_command(channel,self.s,conv,self.chat_message('确认配对 全部'))
        self.assertFalse(RV.selected(b));self.assertIn('组合冲突',str(channel.messages))
        with patch('app.conversation.handlers._propose') as propose:
            H._review_command(channel,self.s,conv,self.chat_message('批量配对 1-3,2-4'))
            propose.assert_called_once()
        self.assertEqual(len(RV.selected(b)),2)

    def test_bulk_chat_unique_candidates_can_be_confirmed_by_payment_numbers(self):
        self.different_amount_materials();b=self.september_batch();conv=self.conversation(b)
        with patch('app.conversation.handlers._propose') as propose:
            H._review_command(Channel(),self.s,conv,self.chat_message('确认配对 1,2,3'))
            propose.assert_called_once()
        self.assertEqual(len(RV.selected(b)),3)

    def test_bulk_confirmation_rejects_candidate_after_source_changes(self):
        b=self.ambiguous_match_materials()
        doc=self.s.get(M.Document,b.items[0].document_id);doc.amount=200;self.s.commit()
        with self.assertRaisesRegex(ValueError,'变化'):
            RV.confirm_matches(self.s,b,[{'payment_seq':1,'trip_seq':3},{'payment_seq':2,'trip_seq':4}])
        self.assertFalse(RV.selected(b))

    def test_bulk_confirmed_ambiguous_choices_survive_refresh(self):
        b=self.ambiguous_match_materials()
        RV.confirm_matches(self.s,b,[{'payment_seq':1,'trip_seq':4},{'payment_seq':2,'trip_seq':3}]);self.s.commit()
        keys=[b.items[0].evidence.trip_key,b.items[1].evidence.trip_key]
        B.refresh_review(self.s,b)
        self.assertEqual(len(RV.selected(b)),2);self.assertFalse(RV.pending(b))
        self.assertEqual([b.items[0].evidence.trip_key,b.items[1].evidence.trip_key],keys)
        self.assertEqual(len(b.items),4)

    def test_invalidated_pair_restores_shadow_trip_to_pending(self):
        pays,_=self.different_amount_materials();b=self.ready(self.september_batch())
        trip=RV.unpair(self.s,b,1);self.s.commit()
        RV.pair(self.s,b,1,trip.seq);self.s.commit()
        pays[0].amount=500;self.s.commit()
        B.refresh_review(self.s,b)
        self.assertEqual(b.items[0].evidence.kind,'payment_only')
        self.assertEqual(b.items[0].evidence.decision,'pending')
        self.assertEqual(trip.evidence.kind,'trip_only')
        self.assertEqual(trip.evidence.decision,'pending')
        self.assertEqual(len(b.items),4)

    def test_bulk_confirmation_requires_refresh_even_if_changed_amount_still_within_limit(self):
        b=self.ambiguous_match_materials()
        doc=self.s.get(M.Document,b.items[0].document_id);doc.amount=51;self.s.commit()
        with self.assertRaisesRegex(ValueError,'变化'):
            RV.confirm_matches(self.s,b,[{'payment_seq':1,'trip_seq':3},{'payment_seq':2,'trip_seq':4}])
        self.assertFalse(RV.selected(b))
        self.assertEqual(MT.trip_match_facts({'amt':100,'time_dt':self.now},self.now,40)['absolute_amount_difference'],60)

    def test_dependency_declarations_check(self):
        from scripts.check_deps import ALIAS, third_party_imports
        requirements=Path('requirements.txt').read_text().lower()
        self.assertEqual([m for m in third_party_imports() if ALIAS.get(m,m).lower() not in requirements],[])


if __name__=='__main__':unittest.main()
