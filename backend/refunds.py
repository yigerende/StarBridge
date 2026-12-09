"""Native StarBridge refund API; the private HUIXU core shares our users and ledger."""
import asyncio
import json
import logging
import os
from pathlib import Path
import secrets
import sys
import httpx
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from cryptography.exceptions import InvalidTag
from . import db, membership, order_timing, refund_messages
from .common import administrator, audit, body, current, member, require, integer, parsedate, now

router=APIRouter(prefix='/api',dependencies=[Depends(member)])
_process=None
_client=None
_token=None
_monitor=None
_stopping=False

async def start():
    global _monitor,_stopping
    _stopping=False
    await launch()
    _monitor=asyncio.create_task(supervise(),name='refund-supervisor')

async def supervise():
    while not _stopping:
        await _process.wait()
        if _stopping:return
        logging.getLogger('starbridge').error('Refund execution module exited; restoring persisted work')
        await close_process()
        await asyncio.sleep(1)
        while not _stopping:
            try:
                await launch()
                break
            except Exception:
                logging.getLogger('starbridge').error('Refund execution module restart will retry')
                await asyncio.sleep(3)

async def launch():
    global _process,_client,_token
    binary=Path(os.getenv('REFUND_CORE_BINARY',str(db.ROOT/'bin'/('refund-core.exe' if os.name=='nt' else 'refund-core'))))
    require(binary.is_file(),'代退模块尚未构建，请先执行 scripts/build_refund.py',503)
    _token=secrets.token_urlsafe(48)
    env={**os.environ,'REFUND_INTERNAL_TOKEN':_token,'REFUND_PYTHON':sys.executable,
         'REFUND_RUNNER':str(db.ROOT/'services/refund-core/integration/runner.py')}
    _process=await asyncio.create_subprocess_exec(str(binary),env=env,stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,stderr=None,
        **({'creationflags':0x08000000} if os.name=='nt' else {}))
    try:
        line=await asyncio.wait_for(_process.stdout.readline(),15)
        port=json.loads(line)['port']
        require(isinstance(port,int) and 0<port<65536,'代退模块启动失败',503)
        _client=httpx.AsyncClient(base_url=f'http://127.0.0.1:{port}',trust_env=False,timeout=70,
            limits=httpx.Limits(max_connections=24,max_keepalive_connections=12),headers={'Authorization':'Bearer '+_token})
        await call('health')
    except BaseException:
        await close_process()
        raise

async def stop():
    global _monitor,_stopping
    _stopping=True
    if _monitor:
        _monitor.cancel()
        await asyncio.gather(_monitor,return_exceptions=True)
        _monitor=None
    await close_process()

def healthy():
    return _monitor is not None and not _monitor.done() and _process is not None and _process.returncode is None and _client is not None

async def close_process():
    global _process,_client
    if _client:
        await _client.aclose();_client=None
    if _process:
        if _process.returncode is None:
            _process.stdin.close()
            try:await asyncio.wait_for(_process.wait(),20)
            except asyncio.TimeoutError:_process.kill();await _process.wait()
        _process=None

async def call(action,actor='',**value):
    require(_client is not None and _process is not None and _process.returncode is None,'代退模块暂不可用，请联系管理员',503)
    try:
        result=await _client.post('/rpc',json={'action':action,'actor':actor,**value})
        data=result.json()
    except (httpx.HTTPError,ValueError):
        require(False,'代退响应暂未确认，请使用原请求标识查询或重试',503)
    require(result.status_code==200,data.get('error','代退操作失败'),result.status_code)
    if action in ('list','detail','monitor','admin_detail'):
        await asyncio.to_thread(refund_messages.project,data)
    return data

def pricing(user):
    cfg=db.one('SELECT accepting,service_fee,enabled FROM refund_settings WHERE id')
    from .service_controls import enabled
    if not enabled('refund'): cfg.update(accepting=False,enabled=False)
    m=membership.membership_for(user['id'])
    fee=membership.fee_for(m,cfg['service_fee'],'refund')
    return {'standard':cfg['service_fee'],'fee':fee,'saved':max(0,cfg['service_fee']-fee),
            'membership':m,'price_source':membership.fee_source(m,'refund'),'membership_eligible':membership.membership_eligible(m,'refund'),'accepting':cfg['accepting'],'executing':cfg['enabled'],'unit':'cent_R'}

@router.get('/refund/quote')
@router.get('/v1/refund/quote')
def quote(request:Request):return pricing(current(request))

@router.post('/refund/orders')
@router.post('/v1/refund/orders')
async def create(request:Request):
    from .rate_limits import enforce
    await asyncio.to_thread(enforce,request,'order','order_per_minute')
    v=await body(request)
    require(isinstance(v,dict) and v.get('authorized') is True,'请确认账号授权及服务说明')
    public=request.url.path.startswith('/api/v1/')
    require(set(v)<= ({'accounts','authorized'} if public else {'accounts','authorized','idempotency_key'}),'请求包含不支持的字段')
    accounts=v.get('accounts')
    require(isinstance(accounts,list) and 1<=len(accounts)<=500,'每批须包含 1～500 个账号')
    require(all(isinstance(a,dict) and {'email','password','totp_secret'}<=set(a)<= {'email','password','totp_secret','email_code_url'} and all(isinstance(x,str) for x in a.values()) for a in accounts),'请填写邮箱、密码和 2FA 密钥，邮箱接码地址为可选项')
    key=request.headers.get('Idempotency-Key') or ('' if public else v.get('idempotency_key',''))
    require(isinstance(key,str) and 8<=len(key)<=128,'请提供 8～128 位 Idempotency-Key')
    user=current(request)
    fee=await asyncio.to_thread(pricing,user)
    return await call('create',user['id'],key=key,accounts=accounts,fee=fee['fee'])

@router.get('/refund/orders')
@router.get('/v1/refund/orders')
async def listing(request:Request,q:str='',status:str='',page:int=Query(1,ge=1,le=100000),page_size:int=Query(50,ge=1,le=500),sort_by:str='',sort_dir:str='desc'):
    require(status in ('','active','queued','processing','verifying','attention','succeeded','failed','banned','cancelled'),'状态无效')
    result=await call('list',current(request)['id'],query=q,status=status,page=page,size=page_size,sort_by=sort_by,sort_dir=sort_dir)
    await asyncio.to_thread(order_timing.refunds,result['items'])
    return result

@router.get('/refund/orders/{id}')
@router.get('/v1/refund/orders/{id}')
async def detail(id:str,request:Request):return await call('detail',current(request)['id'],id=id)

@router.post('/refund/orders/{id}/cancel')
@router.post('/v1/refund/orders/{id}/cancel')
async def cancel(id:str,request:Request):return await call('cancel',current(request)['id'],id=id)

admin=APIRouter(prefix='/api/admin/refund',dependencies=[Depends(administrator)])

@admin.get('/settings')
async def settings(request:Request,summary_only:bool=False):
    data=await call('settings',current(request)['id'])
    data.update(await asyncio.to_thread(db.one,'SELECT accepting,service_fee FROM refund_settings WHERE id'))
    if summary_only:
        data['resource_summary']={kind:{'total':len(data[kind]),'enabled':sum(bool(r.get('enabled')) for r in data[kind])} for kind in ('mothers','proxies')}
        data['mothers']=[]
        data['proxies']=[{k:r.get(k) for k in ('id','name','enabled','target')} for r in data['proxies']]

    return data

@admin.get('/resources/{kind}')
async def resource_list(kind:str,request:Request,page:int=1,page_size:int=10,q:str='',status:str='',target:str='',sort_by:str='name',sort_dir:str='asc'):
    from .listing import page_rows
    require(kind in ('mothers','proxies'),'资源类型无效')
    require(status in ('','enabled','disabled','busy','idle','cooling') and target in ('','mother','child','both'),'资源筛选无效')
    data=await call('settings',current(request)['id'])
    if kind=='mothers':
        from . import refund_mothers
        snapshots={r['id']:r for r in (await asyncio.to_thread(refund_mothers.summary))['items']}
        for row in data[kind]:
            snapshot=snapshots.get(row['id'],{})
            management=snapshot.get('management_json') or {}
            capacity=management.get('capacity') or (row.get('check') or {}).get('seats') or {}
            row.update({k:snapshot.get(k,0) for k in ('handled','completed','settled')})
            row.update(plan_expires_at=management.get('plan',{}).get('expires_at'),member_count=management.get('members',{}).get('count'),
                       standard_remaining=capacity.get('standard',{}).get('remaining'),premium_remaining=capacity.get('premium',{}).get('remaining'),
                       held=capacity.get('premium',{}).get('held'))
    rows=[r for r in data[kind] if (not status or (bool(r.get('enabled'))==(status=='enabled') if status in ('enabled','disabled') else bool(r.get('active_refund')) if status=='busy' else not r.get('active_refund') if status=='idle' else bool(r.get('failure_until') and parsedate(r['failure_until'])>now()))) and (not target or r.get('target','both') in (target,'both'))]
    fields=('name','email','team_id','seat_type','enabled','active_email','plan_expires_at','member_count','handled','completed','settled','token_expires_at','standard_remaining','premium_remaining','held') if kind=='mothers' else ('name','enabled','target','failure_until')
    return page_rows(rows,page=page,page_size=page_size,q=q,sort_by=sort_by,sort_dir=sort_dir,default='name',search=lambda r:' '.join(str(r.get(k,'')) for k in ('name','email','team_id','active_email')),columns={k:(lambda r,k=k:r.get(k)) for k in fields})


@admin.put('/settings')
async def save_settings(request:Request):
    v=await body(request)
    require(isinstance(v,dict) and isinstance(v.get('settings'),dict),'设置格式错误')
    interval='child_proxy_recovery_interval_seconds'
    if interval not in v['settings']:
        v['settings'][interval]=await asyncio.to_thread(db.scalar,'SELECT child_proxy_recovery_interval_seconds FROM refund_settings WHERE id')
    integer(v['settings'][interval],1,300,'恢复测试间隔须为 1～300 秒')
    field='child_proxy_recovery_success_count'
    if field not in v['settings']:
        v['settings'][field]=await asyncio.to_thread(db.scalar,'SELECT child_proxy_recovery_success_count FROM refund_settings WHERE id')
    if v['settings'][field]=='':v['settings'][field]=None
    if v['settings'][field] is not None:integer(v['settings'][field],1,20,'恢复连接测试须为 1～20 次，留空则不测试')
    result=await call('save_settings',current(request)['id'],settings=v['settings'])
    return result

@admin.put('/pricing')
async def save_pricing(request:Request):
    v=await body(request);integer(v.get('service_fee'),0,10000000,'服务费超出范围')
    require(isinstance(v.get('accepting'),bool),'请设置是否开放办理')
    def save():
        with db.transaction() as q:
            q.execute('UPDATE refund_settings SET service_fee=$1,accepting=$2,updated_at=now() WHERE id',v['service_fee'],v['accepting'])
            audit(q,request,'refund.pricing','refund','更新代退服务费和办理开关')
    await asyncio.to_thread(save)
    return {'ok':True}

@admin.get('/orders')
async def monitor(request:Request,q:str='',status:str='',fee_status:str='',focus:str='',sort:str='priority',start:str='',end:str='',page:int=Query(1,ge=1,le=100000),page_size:int=Query(50,ge=1,le=500),sort_by:str='',sort_dir:str='desc'):
    result=await call('monitor',current(request)['id'],query=q,status=status,page=page,size=page_size,
                      fee_status=fee_status,focus=focus,sort=sort,start=start,end=end,sort_by=sort_by,sort_dir=sort_dir)
    await asyncio.to_thread(order_timing.refunds,result['items'])
    from .order_stage import attach
    await asyncio.to_thread(attach,result['items'],'refund')
    return result

@admin.get('/orders/{id}/timeline')
async def timeline(id:str,request:Request):return await call('timeline',current(request)['id'],id=id)

@admin.get('/orders/{id}/credentials')
def order_credentials(id:str,request:Request):
    from .refund_mother_upstream import open_secret
    row=db.one('SELECT email,credentials FROM refunds WHERE id=$1',id)
    require(row,'代退订单不存在',404)
    try:
        value=open_secret(id,row['credentials'])
    except (InvalidTag,ValueError,TypeError,UnicodeError):
        require(False,'账号资料无法读取，请核对原始提交记录',409)
    require(isinstance(value,dict) and isinstance(value.get('email'),str)
            and value['email'].strip().lower()==row['email'].lower()
            and all(isinstance(value.get(k),str) and bool(value[k]) for k in ('password','totp_secret')),
            '账号资料不完整或与订单不符，请核对原始提交记录',409)
    with db.transaction() as q:
        audit(q,request,'refund.order.credentials',id,'查看代退账号密码与 2FA')
    return JSONResponse({k:value[k] for k in ('email','password','totp_secret')},
                        headers={'Cache-Control':'no-store','Pragma':'no-cache'})

@admin.get('/orders/{id}')
async def admin_detail(id:str,request:Request):
    result=dict(await call('admin_detail',current(request)['id'],id=id))
    result['mother']=await asyncio.to_thread(db.one,"""SELECT m.id,m.name,m.email,m.deleted_at,
      e.released AND e.recovery_mode='mother_switch' AS reassigning
      FROM refund_execution e JOIN refund_mothers m ON m.id=e.mother_id WHERE e.refund_id=$1""",id)
    return result

@admin.post('/orders/{id}/resume')
async def resume(id:str,request:Request):
    v=await body(request)
    require(v.get('action') in ('resume','verify_only','confirm_accepted','confirm_rejected','fail_cleaned'),'操作无效')
    require(isinstance(v.get('note'),str) and 5<=len(v['note'])<=1000,'请填写核实依据或操作说明（5～1000 字）')
    return await call('resume',current(request)['id'],id=id,resume=v['action'],note=v['note'])

@admin.post('/mothers/preview')
async def preview(request:Request):
    v=await body(request)
    require(isinstance(v.get('session'),str) and len(v['session'])<=100000,'Session 格式错误')
    return await call('preview',current(request)['id'],session=v['session'])

@admin.post('/{resource}')
@admin.post('/{resource}/check')
async def resource_save(resource:str,request:Request):
    require(resource in ('mothers','proxies'),'资源不存在',404)
    value=await body(request);require(isinstance(value,dict),'资源格式错误')
    kind='mother' if resource=='mothers' else 'proxy'
    action=('probe_' if request.url.path.endswith('/check') else 'save_')+kind
    return await call(action,current(request)['id'],**{kind:value})

@admin.delete('/{resource}/{id}')
async def resource_delete(resource:str,id:str,request:Request):
    require(resource in ('mothers','proxies'),'资源不存在',404)
    return await call('delete_'+('mother' if resource=='mothers' else 'proxy'),current(request)['id'],id=id)
