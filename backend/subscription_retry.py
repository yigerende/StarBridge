"""Durable retries before payment submission; never replay an uncertain charge."""
import json
import re

from . import db, payment_trace as trace
from .common import config, decrypt, encrypt
from .checkout_errors import CheckoutError

NETWORK_ERRORS = {'timeout', 'proxy_connect', 'dns', 'connection', 'network_error'}


def can_start(order_id):
    from .service_controls import enabled
    if not enabled('subscription'): return False
    row = db.one('SELECT o.status,o.deleted_at,s.paid_at,s.payment_submit_started_at FROM orders o '
                 'JOIN subscription_runs s ON s.order_id=o.id WHERE o.id=$1', order_id)
    if not row or row['deleted_at'] is not None or row['status'] != 'processing' or row['paid_at']:
        return False
    if row['payment_submit_started_at']:
        handle_failure(order_id, RuntimeError('payment_result_unconfirmed'))
        return False
    return True


def load_checkout(job, flow):
    if not job.get('network_retry_count') or not job.get('checkout_checkpoint_enc'):
        return None
    checkpoint = json.loads(decrypt(job['checkout_checkpoint_enc']))
    result = checkpoint.get('result') or {}
    if (checkpoint.get('flow') != flow or not result.get('ok')
            or not result.get('hostedUrl') or not result.get('checkoutSessionId')):
        raise RuntimeError('checkout_checkpoint_mismatch')
    return checkpoint


def save_checkout(order_id, flow, result, context=None):
    checkpoint = {'flow': flow, 'result': result, 'request_context': context}
    db.execute('UPDATE subscription_runs SET checkout_url_enc=$2,checkout_session_id=$3,'
               'checkout_checkpoint_enc=$4 WHERE order_id=$1',
               order_id, encrypt(result['hostedUrl']), result['checkoutSessionId'],
               encrypt(json.dumps(checkpoint)))
    from .manual_proxies import succeeded
    succeeded(order_id)


def mark_payment_submission(order_id, recovery_context=None):
    """Persist the fence before the first potentially chargeable request."""
    with db.transaction() as q:
        order = q.one('SELECT status,deleted_at FROM orders WHERE id=$1 FOR UPDATE', order_id)
        if not order or order['deleted_at'] is not None or order['status'] != 'processing':
            raise RuntimeError('payment_result_unconfirmed')
        changed = q.execute('UPDATE subscription_runs SET payment_submit_started_at=now() '
                            'WHERE order_id=$1 AND payment_submit_started_at IS NULL AND paid_at IS NULL', order_id)
        if not changed:
            raise RuntimeError('payment_result_unconfirmed')
        if recovery_context is not None:
            from . import subscription_recovery
            subscription_recovery.arm(q, order_id, recovery_context)


def _restart_country_pool_attempt(q, order_id):
    """Called only while the unpaid, unsubmitted order/run rows are locked.

    Retire the failed IPRoyal binding now; the next normal queue claim obtains
    a fresh supplier session. Keep its session-id tombstone so it cannot be
    assigned again. Clearing checkout state also discards its HTTP context.
    """
    q.execute('SELECT pg_advisory_xact_lock(1886003)')
    removed=q.one("DELETE FROM order_proxy_sessions WHERE order_id=$1 AND source_mode='country_pool' RETURNING order_id",order_id)
    if not removed:
        return False
    q.execute("UPDATE subscription_runs SET checkout_checkpoint_enc='',checkout_url_enc='',checkout_session_id='' WHERE order_id=$1",order_id)
    return True


def _restart_checkout_attempt(q, order_id):
    """Discard pre-payment HTTP context and release only this attempt's proxy.

    A checkout rejection does not establish a network failure. Dynamic manual
    proxies get a new sticky session without cooling the supplier resource.
    National inventory keeps its normal per-entry cooldown on release.
    """
    from . import manual_proxies, national_proxies
    refreshed = manual_proxies.restart(q, order_id)
    if not refreshed:
        refreshed = _restart_country_pool_attempt(q, order_id)
    if not refreshed:
        refreshed = national_proxies.restart_order(q, order_id)
    q.execute("UPDATE subscription_runs SET checkout_checkpoint_enc='',checkout_url_enc='',checkout_session_id='' WHERE order_id=$1", order_id)
    return refreshed


def handle_failure(order_id, exc):
    """True means retained/requeued: the caller must not release funds or fail it."""
    code = trace.error_code(exc)
    if re.fullmatch(r'(?:提链失败:\s*)?network_error', str(exc).strip()):
        code = 'network_error'
    with db.transaction() as q:
        row = q.one('SELECT o.status,o.deleted_at,s.paid_at,s.payment_submit_started_at,s.network_retry_count,'
                    's.checkout_checkpoint_enc,s.checkout_restart_count FROM orders o JOIN subscription_runs s ON s.order_id=o.id '
                    'WHERE o.id=$1 FOR UPDATE OF o,s', order_id)
        if not row:
            return False
        if row['deleted_at'] is not None or row['paid_at'] or row['status'] != 'processing':
            return True
        from . import manual_proxies
        manual_network = manual_proxies.network_failure(exc)
        manual_failed = manual_network and manual_proxies.failed(q, order_id)
        if row['payment_submit_started_at'] and code != 'payment_declined':
            from . import subscription_recovery
            if subscription_recovery.queue_payment(q, order_id):
                return True
            q.execute("UPDATE orders SET status='review',updated_at=now() WHERE id=$1", order_id)
            q.execute("INSERT INTO order_events(order_id,stage,message) VALUES($1,'payment_review',"
                      "'付款请求已提交，结果尚未确认；已保留原交易，请勿再次付款。')", order_id)
            trace.record('result', 'review', 'payment_result_unconfirmed', order_id=order_id, q=q)
            return True
        if code == 'pool_capacity' and not row['payment_submit_started_at']:
            delay = config('scheduler', q)['retry_delay_seconds']
            q.execute("UPDATE subscription_runs SET network_retry_at=now()+$2*interval '1 second',updated_at=now() WHERE order_id=$1", order_id, delay)
            q.execute("UPDATE orders SET status='queued',updated_at=now() WHERE id=$1", order_id)
            q.execute("INSERT INTO order_events(order_id,stage,message) VALUES($1,'queued','暂无空闲代理，等待资源后继续。')", order_id)
            return True
        cfg = config('payment', q)
        # Only the typed checkout adapter's HTTP 400 is eligible. A payment
        # exception or a string containing "400" must never enter this path.
        if isinstance(exc, CheckoutError) and exc.code == 'http_400' and not row['payment_submit_started_at']:
            limit = cfg.get('checkout_restart_limit', 2)
            if row['checkout_restart_count'] >= limit:
                manual_proxies.release(q, order_id)
                return False
            delay = cfg.get('checkout_restart_delay_seconds', 10)
            count = row['checkout_restart_count'] + 1
            fresh_proxy = _restart_checkout_attempt(q, order_id)
            q.execute('UPDATE subscription_runs SET checkout_restart_count=$2,'
                      "network_retry_at=now()+$3*interval '1 second',updated_at=now() WHERE order_id=$1",
                      order_id, count, delay)
            q.execute("UPDATE orders SET status='queued',updated_at=now() WHERE id=$1", order_id)
            q.execute("INSERT INTO order_events(order_id,stage,message) VALUES($1,'checkout_retry',$2)", order_id,
                      f'提链返回 HTTP 400，{delay} 秒后重新建立会话、分配代理并提链（第 {count}/{limit} 次重试）。')
            trace.record('queue', 'waiting', 'checkout_restart_scheduled', order_id=order_id,
                         diagnostics={'retry_number': count, 'retry_limit': limit, 'retry_delay_seconds': delay,
                                      'checkout_reused': False, 'proxy_refresh_pending': fresh_proxy}, q=q)
            return True
        limit = cfg.get('network_restart_limit', 2)
        initialization_retry = (isinstance(exc, CheckoutError) and exc.code == 'device_id_missing'
                                and not row['checkout_checkpoint_enc'])
        if (code not in NETWORK_ERRORS and not initialization_retry) or row['network_retry_count'] >= limit:
            manual_proxies.release(q, order_id)
            return False
        # The interval is the existing admin scheduler setting, not a blocking sleep.
        delay = config('scheduler', q)['retry_delay_seconds']
        count = row['network_retry_count'] + 1
        fresh_proxy = not initialization_retry and (manual_proxies.restart(q,order_id) if manual_failed else _restart_country_pool_attempt(q,order_id))
        q.execute('UPDATE subscription_runs SET network_retry_count=$2,'
                  "network_retry_at=now()+$3*interval '1 second',updated_at=now() WHERE order_id=$1",
                  order_id, count, delay)
        q.execute("UPDATE orders SET status='queued',updated_at=now() WHERE id=$1", order_id)
        resume = '复用已生成的结账链接，从付款阶段重试' if row['checkout_checkpoint_enc'] else '重新生成结账链接'
        if fresh_proxy:
            resume = '重新分配代理，从生成结账链接开始重试'
        message = f'网络请求失败，{delay} 秒后{resume}（第 {count}/{limit} 次重试）。'
        if initialization_retry:
            message = f'未获取到设备标识，{delay} 秒后使用本单原代理会话重试初始化（第 {count}/{limit} 次重试）。'
        q.execute("INSERT INTO order_events(order_id,stage,message) VALUES($1,$2,$3)", order_id,
                  'checkout_retry' if initialization_retry else 'network_retry', message)
        trace.record('queue', 'waiting', 'checkout_retry_scheduled' if initialization_retry else 'network_retry_scheduled', order_id=order_id,
                     diagnostics={'network_reason': '' if initialization_retry else code if code in NETWORK_ERRORS - {'network_error'} else 'connection',
                                  'retry_number': count, 'retry_limit': limit, 'retry_delay_seconds': delay,
                                  'checkout_reused': bool(row['checkout_checkpoint_enc']) and not fresh_proxy,
                                  'proxy_refresh_pending': fresh_proxy}, q=q)
        return True
