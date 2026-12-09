import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
import httpx
from psycopg2 import Error as DatabaseError
import test_registration_account as fixture
from backend import db,service_controls as controls,service_execution,payment_trace
from backend.common import digest,BusinessError
from backend.seed import DEFAULTS
from backend.main import app

class ServiceControlsTests(unittest.TestCase):
    tearDown=fixture.RegistrationAccountTests.tearDown
    def setUp(self):
        db.close()
        fixture.RegistrationAccountTests.setUp(self)
        for key,value in DEFAULTS.items():
            db.execute('INSERT INTO settings(key,value) VALUES($1,$2) ON CONFLICT DO NOTHING',key,value)
        db.execute("UPDATE users SET balance=100000,frozen=300 WHERE id='u'")
        db.execute("INSERT INTO users(id,email,name,password_hash,invite_code,role) VALUES('admin','admin@fixture.test','Admin','x','admin-code','admin')")
        for user in ('u','admin'):
            db.execute("INSERT INTO sessions(hash,user_id,expires_at) VALUES($1,$2,now()+interval '1 hour')",digest('controls-session-'+user),user)
        db.execute("INSERT INTO products(id,name,description,fee,enabled) VALUES('test-plan','Fixture','Synthetic fixture',100,true) ON CONFLICT DO NOTHING")

    def order(self,business,id,status='processing',fee=100):
        with db.transaction() as q:
            if business=='refund':
                q.execute("INSERT INTO refunds(id,user_id,email,status,credentials,fee) VALUES($1,'u',$2,$3,$4,$5)",id,id+'@fixture.invalid',status,b'not-a-secret',fee)
                field='refund_order_id'
            else:
                q.execute("INSERT INTO orders(id,user_id,product_id,product_name,email,status,fee,idempotency_key,request_hash,workflow) VALUES($1,'u','test-plan','Fixture',$2,$3,$4,$1,$1,'subscription')",id,id+'@fixture.invalid',status,fee)
                field='order_id'
            q.execute("UPDATE users SET frozen=frozen+$1 WHERE id='u'",fee)
            q.execute("INSERT INTO ledger(user_id,kind,amount,balance_after,frozen_after,description,reference,"+field+") SELECT id,'freeze',0,balance,frozen,'fixture hold',$1,$2 FROM users WHERE id='u'",'fixture:'+id,id)
        return id

    def close(self,business):
        db.execute('UPDATE service_controls SET enabled=false,stopping=true WHERE business=$1',business)
        return controls.finish_stop(business)

    def test_pending_running_review_stopped_release_once_and_no_revival(self):
        for business,states in [('refund',['queued','processing','attention']),('subscription',['queued','processing','awaiting_payment','review'])]:
            ids=[self.order(business,business+'-'+state,state) for state in states]
            result=self.close(business)
            self.assertEqual(result,{'ended':len(ids),'released':100*len(ids)})
            self.assertEqual(controls.finish_stop(business),{'ended':0,'released':0})
            table='refunds' if business=='refund' else 'orders'
            self.assertEqual(db.scalar('SELECT count(*) FROM '+table+" WHERE status='cancelled'"),len(ids))
            db.execute('UPDATE service_controls SET enabled=true WHERE business=$1',business)
            db.execute('UPDATE '+table+" SET status='processing' WHERE id=$1",ids[0])
            if business=='subscription':
                db.execute("UPDATE orders SET status='awaiting_payment' WHERE id=$1",ids[0])
            self.assertEqual(db.scalar('SELECT status FROM '+table+' WHERE id=$1',ids[0]),'cancelled')
            with self.assertRaises(BusinessError):controls.check_order(ids[0],business)
        self.assertEqual(db.one("SELECT balance,frozen FROM users WHERE id='u'"),{'balance':100000,'frozen':300})

    def test_registration_partial_delivery_only_releases_remaining_items(self):
        with db.transaction() as q:
            q.execute("INSERT INTO platform_orders(id,user_id,quantity,need_oauth,unit_price,status,source,request_key,request_hash,template,attempt_limit,timeout_minutes) VALUES('reg','p',2,false,2,'running','web','reg','reg','{}',1,10)")
            for id in ('one','two'):q.execute("INSERT INTO platform_items(id,order_id,position,status) VALUES($1,'reg',$2,'running')",id,1 if id=='one' else 2)
            q.scalar("SELECT registration_post_ledger('p','reserve:reg','reserve',-4,4,'freeze')")
            q.execute("INSERT INTO platform_accounts(id,user_id,order_id,item_id,asset_id,email,need_oauth,credentials) VALUES('a','p','reg','one','asset','delivery@fixture.invalid',false,'encrypted-fixture')")
            q.scalar("SELECT registration_post_ledger('p','charge:one','charge',0,-2,'delivered')")
            q.execute("UPDATE platform_items SET status='delivered' WHERE id='one'")
            q.execute("UPDATE platform_orders SET delivered=1,charged=2 WHERE id='reg'")
        self.assertEqual(self.close('registration'),{'ended':1,'released':200})
        self.assertEqual(db.one("SELECT status,delivered,charged,released FROM platform_orders WHERE id='reg'"),{'status':'partial','delivered':1,'charged':2,'released':2})
        self.assertEqual(db.scalar("SELECT status FROM platform_items WHERE id='two'"),'cancelled')
        self.assertEqual(db.one("SELECT balance,frozen FROM users WHERE id='u'"),{'balance':99800,'frozen':300})
        self.assertEqual(controls.finish_stop('registration')['released'],0)

    def test_http_permissions_and_all_three_admission_paths(self):
        async def scenario():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://testserver') as c:
                self.assertEqual((await c.get('/api/admin/service-controls')).status_code,401)
                c.cookies.set('xupay_session','controls-session-u')
                self.assertEqual((await c.put('/api/admin/service-controls/refund',json={'enabled':False})).status_code,403)
                c.cookies.set('xupay_session','controls-session-admin')
                for service in ('registration','subscription','refund'):
                    response=await c.put('/api/admin/service-controls/'+service,json={'enabled':False})
                    self.assertEqual(response.status_code,200,response.text)
                for path in ('/api/orders','/api/v1/orders','/api/cslive-go/orders','/api/cslive-full/orders','/api/refund/orders','/api/v1/refund/orders','/registration/open/v1/registration-orders','/registration/api/v1/tasks','/api/renewals'):
                    self.assertEqual((await c.post(path,json={})).status_code,503,path)
        asyncio.run(scenario())

    def test_concurrent_shutdown_and_late_charge_rollback(self):
        oid=self.order('subscription','late')
        db.execute("UPDATE service_controls SET enabled=false,stopping=true WHERE business='subscription'")
        with self.assertRaises(DatabaseError):
            db.execute("INSERT INTO ledger(user_id,order_id,kind,amount,balance_after,frozen_after,description,reference) VALUES('u',$1,'charge',-100,99900,300,'before marker','before-marker')",oid)
        with ThreadPoolExecutor(max_workers=12) as executor:
            results=list(executor.map(lambda _:controls.finish_stop('subscription'),range(24)))
        self.assertEqual(sum(x['released'] for x in results),100)
        with self.assertRaises(DatabaseError):
            with db.transaction() as q:
                q.execute("UPDATE users SET balance=balance-100 WHERE id='u'")
                q.execute("INSERT INTO ledger(user_id,order_id,kind,amount,balance_after,frozen_after,description,reference) VALUES('u',$1,'charge',-100,99900,300,'fixture late','late-result')",oid)
        self.assertEqual(db.one("SELECT balance,frozen FROM users WHERE id='u'"),{'balance':100000,'frozen':300})
        with self.assertRaises(DatabaseError):self.order('subscription','denied','queued')

    def test_inflight_subprocess_stops_after_close(self):
        oid=self.order('subscription','process')
        with payment_trace.scope(oid):
            process=service_execution.popen([sys.executable,'-c','import time;time.sleep(30)'],stdout=subprocess.PIPE,stderr=subprocess.PIPE,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        try:
            self.close('subscription')
            process.wait(timeout=5)
            self.assertIsNotNone(process.returncode)
        finally:
            if process.poll() is None:process.kill()
            process.communicate()
