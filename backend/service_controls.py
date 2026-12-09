"""Durable admission switches, terminal order fences and idempotent release."""
import threading
from fastapi import APIRouter, Depends, Request
from . import db
from .common import administrator, body, audit, require, BusinessError

BUSINESSES = {'registration':'注册','subscription':'订阅','refund':'代退'}
MESSAGE = '业务已关闭，订单已结束，未结算的冻结服务费已释放。'
router = APIRouter(prefix='/api/admin/service-controls', dependencies=[Depends(administrator)])
_switch_lock = threading.RLock()


def enabled(business, q=db):
    return q.scalar('SELECT enabled FROM service_controls WHERE business=$1', business) is True


def admission(business, q):
    row = q.one('SELECT enabled FROM service_controls WHERE business=$1 FOR SHARE', business)
    require(row and row['enabled'], BUSINESSES[business]+'业务已关闭，暂不接受提交', 503)


def check_order(order_id, business='subscription'):
    if not enabled(business) or db.scalar('SELECT EXISTS(SELECT 1 FROM service_stops WHERE business=$1 AND order_id=$2)', business, order_id):
        raise BusinessError('业务已关闭，本次执行已停止',503)


def check_request(request):
    if request.method not in ('POST','PUT','PATCH'): return
    path=request.url.path.rstrip('/')
    business=None
    if path.startswith('/registration/'):
        if ('registration-orders' in path and path.endswith('registration-orders')) or any(path.endswith('/'+part) for part in ('start','resume','retry','run','runs','tasks')):
            business='registration'
    elif path.startswith('/api/admin/'):
        if '/refund/orders/' in path and path.endswith('/resume'): business='refund'
        elif '/orders/' in path and path.endswith(('/retry','/resume','/verify','/payment','/pay')): business='subscription'
    elif path in ('/api/refund/orders','/api/v1/refund/orders'): business='refund'
    elif path in ('/api/orders','/api/v1/orders','/api/cslive-go/orders','/api/cslive-full/orders','/api/renewals','/api/v1/renewals') or path.endswith('/session/inspect'):
        business='subscription'
    if business: require(enabled(business),BUSINESSES[business]+'业务已关闭，暂不接受提交',503)


def _mark(q,business,order_id):
    q.execute('INSERT INTO service_stops(business,order_id) VALUES($1,$2) ON CONFLICT DO NOTHING',business,order_id)


def _release(q,row,business):
    """Only actual unsettled freezes can be returned, including zero-fee orders."""
    field='refund_order_id' if business=='refund' else 'order_id'
    entries=q.all('SELECT kind FROM ledger WHERE '+field+'=$1',row['id'])
    kinds={e['kind'] for e in entries}
    if 'freeze' not in kinds or 'charge' in kinds or 'unfreeze' in kinds: return 0
    fee=row['fee']
    user=q.one('UPDATE users SET frozen=frozen-$2,updated_at=now() WHERE id=$1 AND frozen>=$2 RETURNING balance,frozen',row['user_id'],fee)
    require(user,'冻结余额与账本不一致，请检查原订单',409)
    prefix='refund:unfreeze:' if business=='refund' else 'unfreeze:'
    q.execute('INSERT INTO ledger(user_id,'+field+",kind,amount,balance_after,frozen_after,reference,description,business,available_change,frozen_change) VALUES($1,$2,'unfreeze',0,$3,$4,$5,$6,$7,$8,-$8)",row['user_id'],row['id'],user['balance'],user['frozen'],prefix+row['id'],MESSAGE,business,fee)
    return fee


def _stop_simple(business):
    table='refunds' if business=='refund' else 'orders'
    states=('queued','processing','verifying','attention') if business=='refund' else ('draft','queued','processing','awaiting_payment','review')
    count=total=0
    rows=db.all('SELECT id,user_id FROM '+table+' WHERE status=ANY($1) ORDER BY user_id,id',list(states))
    for identity in rows:
        with db.transaction() as q:
            if business=='refund': q.execute('SELECT id FROM users WHERE id=$1 FOR UPDATE',identity['user_id'])
            row=q.one('SELECT * FROM '+table+' WHERE id=$1 FOR UPDATE',identity['id'])
            if row['status'] not in states: continue
            if business=='subscription': q.execute('SELECT id FROM users WHERE id=$1 FOR UPDATE',identity['user_id'])
            _mark(q,business,row['id'])
            total+=_release(q,row,business)
            if business=='refund':
                q.execute("UPDATE refunds SET status='cancelled',fee_status='released',message=$2,updated_at=now() WHERE id=$1",row['id'],MESSAGE)
                q.execute("UPDATE refund_execution SET released=true,recovery_mode='',next_attempt_at=NULL,lease_token='',lease_until=NULL,completed_at=COALESCE(completed_at,now()),updated_at=now() WHERE refund_id=$1",row['id'])
                q.execute("UPDATE refund_resource_tasks SET lease_token='',lease_until=NULL WHERE refund_id=$1",row['id'])
                q.execute('INSERT INTO refund_events(refund_id,message) VALUES($1,$2)',row['id'],MESSAGE)
            else:
                q.execute("UPDATE orders SET status='cancelled',updated_at=now() WHERE id=$1",row['id'])
                q.execute("UPDATE subscription_recoveries SET state='completed',context_enc='',updated_at=now() WHERE order_id=$1",row['id'])
                q.execute("INSERT INTO order_events(order_id,stage,message) VALUES($1,'cancelled',$2)",row['id'],MESSAGE)
            count+=1
    return count,total


def _stop_registration():
    if not db.scalar("SELECT to_regclass('platform_orders') IS NOT NULL"): return 0,0
    count=total=0
    rows=db.all("SELECT id FROM platform_orders WHERE status IN ('queued','running','review') ORDER BY id")
    for identity in rows:
        with db.transaction() as q:
            order=q.one('SELECT * FROM platform_orders WHERE id=$1 FOR UPDATE',identity['id'])
            if order['status'] not in ('queued','running','review'): continue
            _mark(q,'registration',order['id'])
            q.execute('UPDATE platform_orders SET cancel_requested=true WHERE id=$1',order['id'])
            items=q.all("SELECT * FROM platform_items WHERE order_id=$1 AND status NOT IN ('delivered','failed','cancelled') ORDER BY id FOR UPDATE",order['id'])
            for item in items:
                prior=q.scalar("SELECT EXISTS(SELECT 1 FROM platform_ledger WHERE user_id=$1 AND reference=ANY($2))",order['user_id'],['release:'+item['id'],'charge:'+item['id']])
                if prior: continue
                posted=q.scalar("SELECT registration_post_ledger($1,$2,'release',$3::numeric,-$3::numeric,$4)",order['user_id'],'release:'+item['id'],order['unit_price'],MESSAGE)
                if posted:
                    q.execute('UPDATE platform_orders SET released=released+$2 WHERE id=$1',order['id'],order['unit_price'])
                    total+=int(order['unit_price']*100)
                q.execute("UPDATE platform_items SET status='cancelled',message=$2,updated_at=now() WHERE id=$1",item['id'],MESSAGE)
                q.execute('INSERT INTO platform_run_cleanup(run_id,item_id) SELECT run_id,item_id FROM platform_attempts WHERE item_id=$1 UNION SELECT run_id,id FROM platform_items WHERE id=$1 AND run_id IS NOT NULL ON CONFLICT DO NOTHING',item['id'])
            q.execute("UPDATE platform_orders SET status=CASE WHEN delivered>0 THEN 'partial' ELSE 'cancelled' END,updated_at=now() WHERE id=$1",order['id'])
            count+=1
    return count,total


def finish_stop(business):
    with _switch_lock:
        if enabled(business): return {'ended':0,'released':0}
        count,total=(_stop_registration() if business=='registration' else _stop_simple(business))
        if business=='subscription':
            # Paid orders retain their result. Only further automatic work stops.
            with db.transaction() as q:
                q.execute("INSERT INTO service_stops(business,order_id) SELECT 'subscription',order_id FROM subscription_recoveries WHERE state<>'completed' ON CONFLICT DO NOTHING")
                q.execute("UPDATE orders o SET renewal=CASE WHEN renewal IN ('pending','retrying') THEN 'review' ELSE renewal END,activation=CASE WHEN activation='pending' THEN 'review' ELSE activation END WHERE status='succeeded' AND EXISTS(SELECT 1 FROM service_stops s WHERE s.business='subscription' AND s.order_id=o.id)")
                q.execute("UPDATE subscription_recoveries SET state='completed',context_enc='',updated_at=now() WHERE state<>'completed'")
                q.execute("INSERT INTO service_stops(business,order_id) SELECT 'subscription',id FROM renewal_tasks WHERE status IN ('queued','processing','checking','review') ON CONFLICT DO NOTHING")
                q.execute("UPDATE renewal_tasks SET status='review',message='订阅业务已关闭，任务已停止。',next_at='infinity'::timestamptz,lease_token=NULL,lease_until=NULL,updated_at=now() WHERE status IN ('queued','processing','checking')")
        db.execute('UPDATE service_controls SET stopping=false WHERE business=$1 AND NOT enabled',business)
        return {'ended':count,'released':total}


def recover_stops():
    for row in db.all('SELECT business FROM service_controls WHERE stopping AND NOT enabled'):
        finish_stop(row['business'])


@router.get('')
def overview():
    result=db.all('SELECT business,enabled,stopping,updated_at FROM service_controls ORDER BY business')
    for row in result:
        row['label']=BUSINESSES[row['business']]
        if row['business']=='registration':
            row['active']=db.scalar("SELECT count(*) FROM platform_orders WHERE status IN ('queued','running','review')") if db.scalar("SELECT to_regclass('platform_orders') IS NOT NULL") else 0
        elif row['business']=='subscription':
            row['active']=db.scalar("SELECT count(*) FROM orders WHERE status IN ('draft','queued','processing','awaiting_payment','review')")
        else:
            row['active']=db.scalar("SELECT count(*) FROM refunds WHERE status IN ('queued','processing','verifying','attention')")
    return {'items':result}


@router.put('/{business}')
async def update(business:str,request:Request):
    from starlette.concurrency import run_in_threadpool
    require(business in BUSINESSES,'业务不存在',404)
    value=await body(request)
    require(set(value)=={'enabled'} and type(value['enabled']) is bool,'开关参数无效')
    def apply():
        with _switch_lock:
            with db.transaction() as q:
                row=q.one('SELECT * FROM service_controls WHERE business=$1 FOR UPDATE',business)
                require(not(value['enabled'] and row['stopping']),'正在结束订单，请等待处理完成',409)
                q.execute('UPDATE service_controls SET enabled=$2,stopping=NOT $2,last_closed_at=CASE WHEN $2 THEN last_closed_at ELSE clock_timestamp() END,updated_at=now() WHERE business=$1',business,value['enabled'])
                audit(q,request,'service.switch',business,value)
            result={'ended':0,'released':0} if value['enabled'] else finish_stop(business)
            return {'business':business,'enabled':value['enabled'],**result}
    return await run_in_threadpool(apply)
