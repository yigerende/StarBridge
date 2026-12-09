from .listing import order_by, pagination
"""Read-only customer and administrative records; no order execution routes."""
from fastapi import APIRouter, Depends, Query, Request
from . import db
from .common import *
from .membership import membership_for,fee_for,fee_source,membership_eligible
from .product_ids import public_id, public_order
from .product_availability import visible_products
from .runtime import order_workflows, queue_message, worker_mode
from . import payment_trace, order_timing, subscription_messages
from .features import capabilities, project_user
from .email_auth import security_config, mail_ready
from .branding import public_site
from . import regions, service_controls

public_router=APIRouter(prefix='/api')
router=APIRouter(prefix='/api',dependencies=[Depends(member)])
admin_router=APIRouter(prefix='/api/admin',dependencies=[Depends(administrator)])
ORDER_FIELDS='o.id,o.product_id,o.product_name,o.email,o.country,o.seats,o.status,o.fee,o.source,o.workflow,o.keep_renewal,o.renewal,o.activation,o.created_at,o.updated_at,o.price_snapshot'
ANN="SELECT id,title,body,tone FROM announcements WHERE published AND (starts_at IS NULL OR starts_at<=now()) AND (ends_at IS NULL OR ends_at>now())"


def _order_history(id, technical=False, message="", status=""):
    events=db.all('SELECT id,stage,message,created_at FROM order_events WHERE order_id=$1 ORDER BY id',id)
    subscription_messages.project_events(events, message, status)
    labels={'admin_closed':'管理员关闭订单','network_retry':'等待网络重试','checkout_reused':'复用原结账链接','payment_review':'付款结果待核实','queued':'排队受理','processing':'开始办理','network_check':'检查代理出口',
            'network_verified':'记录代理出口','checkout_retry':'等待初始化重试','checkout':'生成结账链接','checkout_done':'结账链接已生成',
            'awaiting_payment':'等待用户付款','payment':'开始付款','confirming':'提交付款确认',
            'checking':'核实原交易付款结果','approving':'商户批准','failed':'办理失败','payment_succeeded':'付款成功',
            'activation':'核实订阅生效','activation_confirmed':'订阅生效','activation_pending':'等待订阅生效',
            'post_payment_review':'付款后核实待处理',
            'renewal_pending':'等待续费处理','renewal_disabled':'续费已关闭','renewal_kept':'保留续费'}
    trace=[{'id':'business:'+str(e['id']),'source':'business','phase':'network' if e['stage'].startswith('network_') else 'business',
            'state':'failed' if e['stage']=='failed' else 'review' if e['stage'].endswith('_review') else 'recorded',
            'code':e['stage'],'label':labels.get(e['stage'],e['stage']),
            'description':e['message'],'created_at':e['created_at']} for e in events]
    if technical:
        trace += payment_trace.details(id)
        trace.sort(key=lambda e: e['created_at'])
    return {'events':events,'trace':trace if technical else []}


def _progress_stage(id):
    phase = db.scalar("SELECT phase FROM payment_trace_events WHERE order_id=$1 AND phase NOT IN ('network','funds','complete') ORDER BY id DESC LIMIT 1", id)
    if phase in ('card_prepare','confirming','submitted','checking','result','verification'): return 'payment'
    if phase in ('activation','session_refresh'): return 'activation'
    if phase == 'renewal': return 'renewal'
    return 'preparation'


def _billing_details(snapshot):
    if not snapshot:
        return {'state':'not_selected'}
    result={k:snapshot.get(k,'') for k in ('country','city','line1','postal_code','first_name','last_name','email','email_source','profile_id')}
    result.update(state='selected',region=snapshot.get('state') or snapshot.get('region',''))
    result['state_code']=result['region']
    if not result['country']:
        result.update(country='US',country_source='legacy_us_billing')
    return result


def _saved_checkout_links(id, run, checkout):
    """Project the retained URL for admins; this is not a per-round archive."""
    if not run or not run.get('checkout_url_enc'):
        return []
    generated_at = db.scalar("SELECT created_at FROM order_events WHERE order_id=$1 AND stage='checkout_done' ORDER BY id DESC LIMIT 1", id)
    return [{'source': 'current_snapshot', 'round': None, 'generated_at': generated_at,
             'available': bool(checkout.get('ready') and checkout.get('url')),
             'url': checkout.get('url', '')}]


@public_router.get('/public')
def public():
    from .registration_gateway import enabled as registration_enabled
    cfg=config('payment')
    flow=cfg.get('subscription_flow') or ''
    connected=cfg.get('enabled') is True and flow in ('gener_direct_pay','cslive_go_direct_pay','cslive_full_go')
    flags=capabilities()
    products=visible_products(db.all('SELECT * FROM products WHERE enabled ORDER BY sort'),flow) if any(flags[k] for k in ('subscribe','links','membership')) else []
    return {'registration_enabled':registration_enabled() and service_controls.enabled('registration'),'site':public_site(),'features':flags,'security':dict(security_config(),password_reset_available=mail_ready()),'products':products,'announcements':db.all(ANN+' AND login_visible ORDER BY sort,created_at DESC'),'checkout_connected':connected and flags['links'] and service_controls.enabled('subscription'),'payment_connected':connected and flags['subscribe'] and service_controls.enabled('subscription'),'subscription_flow':flow if connected and (flags['subscribe'] or flags['links']) else '','countries':regions.enabled(flow),'default_country':regions.default_country(flow),'tiers':config('tiers') if flags['membership'] else {}}


@router.get('/overview')
def overview(request:Request):
    from .dashboard import shared_overview as dashboard
    return dashboard(current(request))


@router.get('/announcements')
def announcements(page:int=1,page_size:int=10,q:str='',sort_by:str='created_at',sort_dir:str='desc'):
    return announcement_page(page,page_size,q,sort_by,sort_dir)


@router.post('/announcements/query')
async def announcement_query(request:Request):
    v=await body(request)
    return announcement_page(v.get('page',1),v.get('page_size',10),v.get('q',''),v.get('sort_by','created_at'),v.get('sort_dir','desc'),v.get('seen',{}),v.get('unread',False))


def announcement_page(page,page_size,q,sort_by,sort_dir,seen=None,unread=False):
    pagination(page,page_size)
    seen=seen or {}
    require(isinstance(q,str) and len(q)<=200 and type(unread) is bool,'公告筛选无效')
    require(isinstance(seen,dict) and len(seen)<=10000 and all(isinstance(k,str) and len(k)<=80 and isinstance(v,str) and len(v)<=64 for k,v in seen.items()),'公告已读标记无效')
    version="md5(jsonb_build_array(title,body,starts_at,ends_at)::text)"
    active=" FROM announcements WHERE published AND (starts_at IS NULL OR starts_at<=now()) AND (ends_at IS NULL OR ends_at>now())"
    where=active+" AND ($1='' OR title ILIKE '%'||$1||'%' OR body ILIKE '%'||$1||'%') AND (NOT $2::boolean OR coalesce($3::jsonb->>id,'')<>"+version+")"
    ordering=order_by(sort_by,sort_dir,{k:k for k in ('title','created_at','sort')},'created_at')
    with db.transaction() as tx:
        tx.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        index=tx.all('SELECT id,'+version+' AS version'+active)
        total=tx.scalar('SELECT count(*)'+where,q,unread,seen)
        items=tx.all('SELECT id,title,body,tone,starts_at,ends_at,created_at,'+version+' AS version'+where+' ORDER BY '+ordering+' LIMIT $4 OFFSET $5',q,unread,seen,page_size,(page-1)*page_size)
    return {'items':items,'index':index,'total':total,'page':page,'page_size':page_size}


def _attention_where(attention):
    if attention=='followup':
        return " AND o.status='succeeded' AND o.workflow='subscription' AND (o.activation='review' OR o.renewal='review')"
    if attention=='pending':
        return " AND (o.status IN ('queued','processing') OR o.status='succeeded' AND o.workflow='subscription' AND (o.activation='pending' OR o.renewal IN ('pending','retrying')))"
    return ''


@router.get('/orders')
@router.get('/v1/orders')
def orders(request:Request,q:str='',status:str='',workflow:str='',attention:str='',page:int=Query(1,ge=1,le=100000),page_size:int=Query(50,ge=1,le=500),sort_by:str='created_at',sort_dir:str='desc',product:str='',payment:str='',renewal:str=''):
    require(status in ('','draft','queued','processing','awaiting_payment','succeeded','failed','cancelled','review','attention'),'订单状态无效')
    require(workflow in ('','link','subscription') and len(q)<=200 and len(product)<=150,'订单筛选参数无效')
    require(attention in ('','pending','followup'),'订单筛选无效')
    require(renewal in ('','not_started','pending','kept','disabled','review','retrying','not_applicable'),'续费筛选无效')
    require(payment in ('','not_started','preparing','quoted','submitting','checking','action_required','review','succeeded','failed','cancelled','link'),'付款筛选无效')
    payment_expr="CASE WHEN o.workflow='link' THEN 'link' WHEN o.status='succeeded' THEN 'succeeded' WHEN o.status='failed' THEN 'failed' WHEN o.status='cancelled' THEN 'cancelled' WHEN o.status='review' THEN 'review' WHEN o.status='processing' AND EXISTS(SELECT 1 FROM subscription_recoveries x WHERE x.order_id=o.id AND x.stage='payment' AND x.state IN ('armed','queued','running')) THEN 'checking' ELSE 'preparing' END"
    renewal_expr="CASE WHEN o.workflow='subscription' THEN coalesce(nullif(o.renewal,''),'not_started') ELSE 'not_applicable' END"
    where=" FROM orders o WHERE user_id=$1 AND o.deleted_at IS NULL AND ($2='' OR email ILIKE '%'||$2||'%' OR id ILIKE '%'||$2||'%') AND ($3='' OR status=$3 OR ($3='attention' AND (o.status='review' OR o.activation='review' OR o.renewal='review'))) AND ($4='' OR workflow=$4)"
    where+=_attention_where(attention)+" AND ($5='' OR o.product_name=$5) AND ($6='' OR "+payment_expr+"=$6) AND ($7='' OR "+renewal_expr+"=$7)"
    args=(current(request)['id'],q,status,workflow,product,payment,renewal)
    ordering=order_by(sort_by,sort_dir,{**{k:'o.'+k for k in ('id','email','product_name','country','fee','status','renewal','created_at','updated_at')},'payment':payment_expr},'created_at','o.id')
    rows=db.all('SELECT '+ORDER_FIELDS+where+' ORDER BY '+ordering+' LIMIT $8 OFFSET $9',*args,page_size,(page-1)*page_size)
    order_timing.subscriptions(rows)
    _attach_list_payments(rows)
    for r in rows:public_order(r,request)
    total=db.scalar('SELECT count(*)'+where,*args)
    products=[r['product_name'] for r in db.all('SELECT DISTINCT product_name FROM orders WHERE user_id=$1 AND deleted_at IS NULL ORDER BY product_name',args[0])]
    return {'items':rows,'page':page,'page_size':page_size,'total':total,'has_more':page*page_size<total,'products':products}


@router.get('/orders/{id}')
@router.get('/v1/orders/{id}')
def order_detail(id:str,request:Request):
    row=db.one('SELECT '+ORDER_FIELDS+' FROM orders o WHERE id=$1 AND user_id=$2 AND o.deleted_at IS NULL',id,current(request)['id'])
    require(row,'订单不存在',404)
    row['progress_stage'] = _progress_stage(id)
    if row['status']=='queued':row['queue_message']=queue_message(row.get('workflow'))
    message=subscription_messages.messages([row]).get(id, '')
    payment={};checkout={}
    if row.get('workflow') in ('subscription','link'):
        sr=db.one('SELECT payment_last4,payment_amount,payment_currency,paid_at,checkout_session_id,checkout_url_enc FROM subscription_runs WHERE order_id=$1',id)
        if sr:
            if sr.get('checkout_session_id'):
                checkout={'checkout_session_id':sr['checkout_session_id']}
            if sr.get('checkout_url_enc'):
                try:checkout['url']=decrypt(sr['checkout_url_enc']);checkout['ready']=True
                except Exception:pass
            # Build payment object for all subscription states
            if row['workflow']=='subscription':
                fee_state='released'
                if row['status']=='succeeded':fee_state='charged'
                elif row['status'] in ('queued','processing','review'):fee_state='held'
                payment={'state':_payment_state(row),'last4':sr.get('payment_last4') or '','amount':sr.get('payment_amount'),'currency':sr.get('payment_currency') or '','fee_state':fee_state,'charged_amount':sr.get('payment_amount') if sr.get('payment_last4') else None,'charged_currency':sr.get('payment_currency') or '','message':message or _payment_message(row),'enabled':False}
    public_order(row,request)
    return {'order':row,**_order_history(id,message=message,status=row["status"]),'checkout':checkout,'payment':payment}


def _payment_state(row):
    s=row['status']
    if s=='succeeded' and row.get('activation') in ('active','review','pending'):return 'succeeded'
    if s=='processing':
        if db.scalar("SELECT 1 FROM subscription_recoveries WHERE order_id=$1 AND stage='payment' AND state IN ('armed','queued','running')",row['id']):
            return 'checking'
        return 'preparing'
    if s=='failed':return 'failed'
    if s=='cancelled':return 'cancelled'
    if s=='review':return 'review'
    if s=='queued':return 'preparing'
    return 'preparing'


def _payment_message(row):
    s=row['status']
    if s=='succeeded':return '付款成功，服务费已结算。'
    if s=='processing':
        if _payment_state(row)=='checking':return '正在持续核实原交易，尚未确认付款结果；请勿重复付款。'
        return '正在办理中，请稍候。'
    if s=='failed':return '办理未完成，服务费已解冻。'
    if s=='cancelled':return '订单已关闭，冻结服务费已释放。'
    if s=='queued':return '已排队，等待处理。'
    if s=='review':return '付款结果尚未确认，已暂停办理。请联系客服协助处理，不要重复提交订单或付款。'
    return ''


def _attach_list_payments(rows):
    guidance=subscription_messages.messages(rows)
    ids=[r['id'] for r in rows if r.get('workflow')=='subscription']
    saved={r['order_id']:r for r in db.all('SELECT order_id,payment_last4,payment_amount,payment_currency FROM subscription_runs WHERE order_id=ANY($1)',ids)} if ids else {}
    checking={r['order_id'] for r in db.all("SELECT order_id FROM subscription_recoveries WHERE order_id=ANY($1) AND stage='payment' AND state IN ('armed','queued','running')",ids)} if ids else set()
    for row in rows:
        if row.get('workflow')!='subscription':row['payment']={};continue
        state='checking' if row['id'] in checking and row['status']=='processing' else {'succeeded':'succeeded','failed':'failed','cancelled':'cancelled','review':'review'}.get(row['status'],'preparing')
        fee_state='charged' if row['status']=='succeeded' else 'held' if row['status'] in ('queued','processing','review') else 'released'
        sr=saved.get(row['id'],{})
        message='正在持续核实原交易，尚未确认付款结果；请勿重复付款。' if state=='checking' else '正在办理中，请稍候。' if row['status']=='processing' else _payment_message(row)
        row['payment']={'state':state,'last4':sr.get('payment_last4') or '','amount':sr.get('payment_amount'),'currency':sr.get('payment_currency') or '','fee_state':fee_state,'message':guidance.get(row['id']) or message}


def _order_list_payment(row):
    if row.get('workflow') not in ('subscription','link'):
        return {}
    if row['workflow']=='subscription':
        fee_state='released'
        if row['status']=='succeeded':fee_state='charged'
        elif row['status'] in ('queued','processing','review'):fee_state='held'
        sr=db.one('SELECT payment_last4,payment_amount,payment_currency FROM subscription_runs WHERE order_id=$1',row['id'])
        return {'state':_payment_state(row),'last4':(sr or {}).get('payment_last4') or '','amount':(sr or {}).get('payment_amount'),'currency':(sr or {}).get('payment_currency') or '','fee_state':fee_state,'message':_payment_message(row)}
    return {}


@router.get('/v1/catalog')
def catalog(request:Request):
    cfg=config('payment')
    m=membership_for(current(request)['id']);products=visible_products(db.all('SELECT id,name,description,fee,features,tag FROM products WHERE enabled ORDER BY sort'),cfg.get('subscription_flow'))
    for p in products:
        p['member_fee']=fee_for(m,p['fee'],p['id']);p['price_source']=fee_source(m,p['id']);p['membership_eligible']=membership_eligible(m,p['id']);p['id']=public_id(p['id'])
    countries=regions.enabled(cfg.get('subscription_flow'))
    flags=capabilities(current(request))
    return {'items':products,'membership':m if flags['membership'] else None,'unit':'cent_R','countries':countries,'payment_connected':service_controls.enabled('subscription') and flags['subscribe'] and cfg.get('enabled') is True and cfg.get('subscription_flow') in ('gener_direct_pay','cslive_go_direct_pay','cslive_full_go')}


@admin_router.get('/overview')
def admin_overview(request:Request, start:str='', end:str='', days:int=1, include_admin:bool=False, focus:str='all'):
    from .dashboard import shared_overview as dashboard
    return dashboard(current(request),admin=True,start=start,end=end,days=days,include_admin=include_admin,focus=focus)


@admin_router.get('/orders')
def admin_orders(q:str='',status:str='',attention:str='',include_admin:bool=True,page:int=Query(1,ge=1,le=100000),page_size:int=Query(50,ge=1,le=500),sort_by:str='created_at',sort_dir:str='desc'):
    require(len(q)<=200 and status in ('','draft','queued','processing','awaiting_payment','succeeded','failed','cancelled','review'),'订单筛选参数无效')
    where=" FROM orders o JOIN users u ON u.id=o.user_id WHERE o.deleted_at IS NULL AND ($1='' OR o.email ILIKE '%'||$1||'%' OR o.id ILIKE '%'||$1||'%' OR u.email ILIKE '%'||$1||'%' OR u.name ILIKE '%'||$1||'%' OR o.product_name ILIKE '%'||$1||'%') AND ($2='' OR o.status=$2)"
    require(attention in ('','pending','followup'),'订单筛选无效')
    where+=_attention_where(attention)
    if not include_admin:where+=" AND u.role<>'admin'"
    ordering=order_by(sort_by,sort_dir,{**{k:'o.'+k for k in ('id','email','product_name','fee','status','source','created_at','updated_at')},'owner':'u.email'},'created_at','o.id')
    rows=db.all('SELECT '+ORDER_FIELDS+',o.user_id,o.note,u.email AS owner'+where+' ORDER BY '+ordering+' LIMIT $3 OFFSET $4',q,status,page_size,(page-1)*page_size)
    order_timing.subscriptions(rows)
    _attach_list_payments(rows)
    from .order_stage import attach
    attach(rows,'subscription')
    # Aggregate the same filtered set as the list, before pagination. Payment
    # success alone does not mean activation and renewal follow-up are complete.
    followup="o.status='succeeded' AND o.workflow='subscription' AND (o.activation='review' OR o.renewal='review')"
    settling="o.status='succeeded' AND o.workflow='subscription' AND (o.activation='pending' OR o.renewal IN ('pending','retrying'))"
    counts=db.one(f"""SELECT count(*) AS total,
        count(*) FILTER(WHERE o.status='queued') AS queued,
        count(*) FILTER(WHERE o.status='processing' OR (({settling}) AND NOT ({followup}))) AS running,
        count(*) FILTER(WHERE o.status='review') AS review,
        count(*) FILTER(WHERE {followup}) AS followup,
        count(*) FILTER(WHERE (o.status='succeeded' AND NOT ({followup}) AND NOT ({settling}))
            OR (o.workflow='link' AND o.status='awaiting_payment')) AS completed,
        count(*) FILTER(WHERE o.status IN ('failed','cancelled')) AS closed
        """+where,q,status)
    total=counts.pop('total')
    return {'items':rows,'total':total,'summary':counts,'page':page,'page_size':page_size,'has_more':page*page_size<total}


@admin_router.get('/orders/{id}/checkout-diagnostics')
def checkout_diagnostic_detail(id: str):
    from fastapi.responses import JSONResponse
    from .checkout_evidence import read
    require(db.one('SELECT id FROM orders WHERE id=$1 AND deleted_at IS NULL', id), '订单不存在', 404)
    return JSONResponse({'rounds': read(id)}, headers={'Cache-Control': 'no-store'})


@admin_router.get('/orders/{id}')
def admin_detail(id:str):
    row=db.one('SELECT '+ORDER_FIELDS+',o.user_id,o.note,u.email AS owner FROM orders o JOIN users u ON u.id=o.user_id WHERE o.id=$1 AND o.deleted_at IS NULL',id)
    require(row,'订单不存在',404)
    row['progress_stage'] = _progress_stage(id)
    if row['status']=='queued':row['queue_message']=queue_message(row.get('workflow'))
    message=subscription_messages.messages([row]).get(id, '')
    payment={};checkout={};billing={'state':'not_selected'};checkout_links=[]
    if row.get('workflow') in ('subscription','link'):
        sr=db.one('SELECT payment_last4,payment_amount,payment_currency,paid_at,checkout_session_id,checkout_url_enc,billing_snapshot FROM subscription_runs WHERE order_id=$1',id)
        if sr:
            if sr.get('checkout_session_id'):
                checkout={'checkout_session_id':sr['checkout_session_id']}
            if sr.get('checkout_url_enc'):
                try:checkout['url']=decrypt(sr['checkout_url_enc']);checkout['ready']=True
                except Exception:pass
            if row['workflow']=='subscription':
                fee_state='released'
                if row['status']=='succeeded':fee_state='charged'
                elif row['status'] in ('queued','processing','review'):fee_state='held'
                payment={'state':_payment_state(row),'last4':sr.get('payment_last4') or '','amount':sr.get('payment_amount'),'currency':sr.get('payment_currency') or '','fee_state':fee_state,'charged_amount':sr.get('payment_amount') if sr.get('payment_last4') else None,'charged_currency':sr.get('payment_currency') or '','message':message or _payment_message(row),'enabled':False}
            if sr.get('billing_snapshot'):
                billing=_billing_details(sr['billing_snapshot'])
            checkout_links=_saved_checkout_links(id,sr,checkout)
    closures=db.all('SELECT c.reason,c.prior_status,c.prior_payment_state,c.payment_submitted,c.created_at,u.email AS actor FROM order_closures c JOIN users u ON u.id=c.actor_id WHERE c.order_id=$1 ORDER BY c.created_at',id)
    if closures and payment:payment['error_code']='admin_closed'
    from .country_pool import order_metadata
    return {'proxy':order_metadata(id),'closures':closures,'order':row,**_order_history(id,technical=True,message=message,status=row["status"]),'checkout':checkout,'checkout_links':checkout_links,'payment':payment,'billing':billing,'ledger':db.all('SELECT kind,amount,balance_after,frozen_after,description,created_at FROM ledger WHERE order_id=$1 ORDER BY id',id)}


@admin_router.patch('/orders/{id}')
async def note(id:str,request:Request):
    v=await body(request);require(0<=length(v.get('note'))<=1000,'备注内容过长')
    with db.transaction() as q:
        require(q.execute('UPDATE orders SET note=$2,updated_at=now() WHERE id=$1 AND deleted_at IS NULL',id,v['note'])==1,'订单不存在',404)
        audit(q,request,'order.note',id,'更新内部备注')
    return {'ok':True}
