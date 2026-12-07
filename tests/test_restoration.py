"""Isolated regression checks: never opens the factory's database.
Run: .venv/bin/python -m unittest discover -s tests -v
"""
import os
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import database
import app as erp
from fastapi.testclient import TestClient


class RestorationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, 'factory_erp.db')
        self.path_patch = patch.object(database, 'get_db_path', return_value=self.db)
        self.path_patch.start()
        self.ctx = TestClient(erp.app)
        self.client = self.ctx.__enter__()
        self.post('/parties', {'party_code':'TEST', 'party_name':'Test customer'})

    def tearDown(self):
        self.ctx.__exit__(None, None, None)
        self.path_patch.stop()
        self.tmp.cleanup()

    def post(self, path, data):
        r = self.client.post(path, json=data)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def product(self, stock=0):
        return self.post('/products', {'product_name':'Test medicine','fixed_net_trade_price':10,'current_stock':stock})['product_id']

    def invoice(self, pid, qty, received=0, **extra):
        return self.post('/invoices',dict(party_code='TEST',amount_received=received,items=[{'product_id':pid,'quantity':qty}],**extra))

    def scalar(self, sql, args=()):
        with sqlite3.connect(self.db) as c:
            return c.execute(sql,args).fetchone()[0]

    def balance(self):
        return self.client.get('/ledger/TEST/balance').json()['balance']

    def test_offline_assets_and_lifespan(self):
        self.assertEqual(self.client.get('/').status_code,200)
        for path in ['/static/vendor/tailwind.js','/static/vendor/tailwind.css']:
            r=self.client.get(path);self.assertEqual(r.status_code,200);self.assertGreater(len(r.content),10000)
        page=self.client.get('/').text
        self.assertEqual(page.count('src="/static/vendor/tailwind.js"'),1)
        backups=list(Path(self.tmp.name,'backups').glob('biosis_backup_*.db'))
        self.assertEqual(len(backups),1)

    def test_invoice_fefo_void_preserves_later_payment(self):
        pid=self.product()
        early=self.post(f'/products/{pid}/batches', {'lot_number':'EARLY','quantity':5,'qc_status':'Approved','expiry_date':'2035-01-01'})
        late=self.post(f'/products/{pid}/batches', {'lot_number':'LATE','quantity':10,'qc_status':'Approved','expiry_date':'2036-01-01'})
        inv=self.invoice(pid,8,received=20)
        self.post('/payments',{'party_code':'TEST','amount':7,'payment_mode':'Cash','description':'Later standalone receipt'})
        debit=self.scalar('SELECT entry_id FROM customer_ledger WHERE ref_sr_no=? AND debit>0',(inv['sr_no'],))
        self.assertEqual(self.client.delete(f'/ledger/entry/{debit}').status_code,400)
        r=self.client.delete(f"/invoices/{inv['sr_no']}");self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()['balance'],-7)
        for lot,qty in [(early,5),(late,10)]:
            self.assertEqual(self.scalar('SELECT quantity_remaining FROM product_batches WHERE batch_id=?',(lot['batch_id'],)),qty)
        for table in ['invoice_items','batch_allocations','invoices']:
            self.assertEqual(self.scalar(f'SELECT COUNT(*) FROM {table} WHERE sr_no=?',(inv['sr_no'],)),0)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM customer_ledger'),1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM audit_log WHERE action='INVOICE_VOID'"),1)

    def test_failed_invoice_void_rolls_back_everything(self):
        pid=self.product(40)
        inv=self.invoice(pid,3,received=5)
        with patch.object(erp, '_audit', side_effect=RuntimeError('Injected audit failure')):
            r=self.client.delete(f"/invoices/{inv['sr_no']}")
        self.assertEqual(r.status_code,500)
        self.assertEqual(self.scalar('SELECT current_stock FROM products WHERE product_id=?',(pid,)),37)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM invoices'),1)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM invoice_items'),1)
        self.assertEqual(self.balance(),25)

    def test_linked_return_guard_and_legacy_stock(self):
        pid=self.product(50);inv=self.invoice(pid,10)
        ret=self.post('/returns',{'party_code':'TEST','ref_sr_no':inv['sr_no'],'items':[{'product_id':pid,'quantity':2}]})
        r=self.client.delete(f"/invoices/{inv['sr_no']}");self.assertEqual(r.status_code,400,r.text)
        self.assertIn('Goods Return',r.json()['detail'])
        self.assertEqual(self.balance(),80)
        retrow=self.scalar("SELECT entry_id FROM customer_ledger WHERE description LIKE '[Goods Return #%' LIMIT 1")
        self.assertEqual(self.client.delete(f'/ledger/entry/{retrow}').status_code,400)
        self.assertEqual(self.client.delete(f"/returns/{ret['return_id']}").status_code,200)
        self.assertEqual(self.client.delete(f"/invoices/{inv['sr_no']}").status_code,200)
        self.assertEqual(self.scalar('SELECT current_stock FROM products WHERE product_id=?',(pid,)),50)
        self.assertEqual(self.balance(),0)

    def test_sold_return_lot_is_atomic(self):
        pid=self.product()
        self.post(f'/products/{pid}/batches',{'quantity':5,'qc_status':'Approved','lot_number':'ORIGINAL'})
        inv=self.invoice(pid,5)
        ret=self.post('/returns',{'party_code':'TEST','ref_sr_no':inv['sr_no'],'items':[{'product_id':pid,'quantity':3}]})
        sold=self.invoice(pid,1)
        before=self.balance()
        r=self.client.delete(f"/returns/{ret['return_id']}");self.assertEqual(r.status_code,400,r.text)
        self.assertEqual(self.balance(),before)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM goods_returns'),1)
        self.client.delete(f"/invoices/{sold['sr_no']}").raise_for_status()
        self.client.delete(f"/returns/{ret['return_id']}").raise_for_status()
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM goods_return_items'),0)

    def test_estimate_challan_and_manual_deletion_flags(self):
        pid=self.product(50)
        estimate=self.invoice(pid,2,document_type='Estimate')
        self.post('/ledger/TEST/adjust',{'amount':50,'direction':'credit','txn_type':'Advance','description':'Before invoice','date':'2026-01-01'})
        dc=self.post('/challans',{'party_code':'TEST','items':[{'description':'Cartons','cartons':2,'qty_per_carton':10}]})
        inv=self.invoice(pid,2)
        ret=self.post('/returns',{'party_code':'TEST','ref_sr_no':inv['sr_no'],'items':[{'product_id':pid,'quantity':1}]})
        entries=self.client.get('/ledger/TEST').json()['entries']
        for typ in ['Estimate','Invoice','Goods Return','Delivery Challan','Advance/Payment']:
            self.assertTrue(next(e for e in entries if e['doc_type']==typ)['deletable'],typ)
        adj=next(e for e in entries if e['doc_ref'].startswith('Adj #'))
        self.client.delete(f"/ledger/entry/{adj['entry_id']}").raise_for_status()
        self.client.delete(f"/challans/{dc['challan_id']}").raise_for_status()
        self.client.delete(f"/invoices/{estimate['sr_no']}").raise_for_status()
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM challan_items'),0)
        self.assertEqual(self.scalar('SELECT current_stock FROM products WHERE product_id=?',(pid,)),49)
        with sqlite3.connect(self.db) as c:self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(),[])

    def test_backup_retention_idempotence_and_wal(self):
        writer=sqlite3.connect(self.db);writer.execute('PRAGMA journal_mode=WAL')
        writer.execute("INSERT INTO audit_log(action) VALUES('WAL_BACKUP_TEST')");writer.commit()
        future=date.today()+timedelta(days=1)
        target=database.create_daily_backup(today=future)
        with sqlite3.connect(target) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM audit_log WHERE action='WAL_BACKUP_TEST'").fetchone()[0],1)
            self.assertEqual(c.execute('PRAGMA integrity_check').fetchone()[0],'ok')
        old_bytes=Path(target).read_bytes()
        database.create_daily_backup(today=future)
        self.assertEqual(old_bytes,Path(target).read_bytes())
        for i in range(2,20):database.create_daily_backup(today=date.today()+timedelta(days=i))
        self.assertEqual(len(list(Path(self.tmp.name,'backups').glob('biosis_backup_*.db'))),15)
        writer.close()


if __name__=='__main__':unittest.main()
