"""One scheduler coordinates both accounts. Never abandon an owned position on a switch."""
import json
import time
from contextlib import nullcontext
from urllib.error import HTTPError
import t212_account_control as c

def refresh_account(mode):
    # Live setup and reads share a live-only lock, independent of practice management.
    with c.locked('live-account.lock',nonblocking=True) if mode=='live' else nullcontext():
        return _refresh_account(mode)

def _refresh_account(mode):
    if mode=='practice':
        import t212_demo_execution as d
        root=c.PRACTICE;credentials=d.load_demo_credentials();cfg=c.read(root/'config.json',{})
        client=d.DemoClient(credentials['T212_DEMO_API_KEY'],credentials.get('T212_DEMO_API_SECRET',''),credentials['T212_DEMO_AUTH_MODE'],expected_account_id=cfg.get('account_id'))
    elif mode=='live':
        import t212_live_execution as d
        root=c.LIVE;credentials=d.load_live_credentials();cfg=c.read(root/'config.json',{})
        client=d.LiveClient(credentials['T212_LIVE_API_KEY'],credentials.get('T212_LIVE_API_SECRET',''),credentials['T212_LIVE_AUTH_MODE'],expected_account_id=cfg.get('account_id'))
    else:raise c.ControlError('Unknown account')
    try:
        summary=client.verify();positions=client.request('GET','/equity/positions')
        if not isinstance(positions,list):raise c.ControlError('Invalid broker positions')
        try:orders=client.request('GET','/equity/orders')
        except HTTPError as exc:
            if exc.code!=403:raise
            snapshot={'summary':summary,'positions':positions,'pending_orders':None}
            c.atomic(root/'account-cache.json',{'snapshot':snapshot,'received_at':time.time(),'error':'order_read_permission_denied',
                'error_detail':'Trading 212 API key needs permission to read orders before live AI trading can be enabled.'})
            return
        if not isinstance(orders,list):raise c.ControlError('Invalid broker orders')
        snapshot={'summary':summary,'positions':positions,'pending_orders':orders}
        c.atomic(root/'account-cache.json',{'snapshot':snapshot,'received_at':time.time(),'error':None})
    except Exception as exc:
        cache=c.read(root/'account-cache.json',{})
        cache.update(error=type(exc).__name__,last_attempt=time.time());c.atomic(root/'account-cache.json',cache)
        raise

def run():
    with c.locked('account-worker.lock',nonblocking=True):
        c.source_hashes()
        # Obtain fresh live identity before acknowledging a requested activation.
        if (c.LIVE/'config.json').exists():
            try:refresh_account('live')
            except Exception:pass
        c.acknowledge()
        results={}
        import t212_controlled_practice as practice
        import t212_live_portfolio as live
        # Live holdings are serviced first once the user has armed that account.
        for mode,module,root in [('live',live,c.LIVE),('practice',practice,c.PRACTICE)]:
            try:
                cfg=c.read(root/'config.json',{})
                if mode=='practice' or cfg.get('ever_activated'):
                    with c.locked('live-account.lock',nonblocking=True) if mode=='live' else nullcontext():
                        results[mode]=module.run()
            except BlockingIOError:
                results[mode]={'status':'waiting_for_account_access'}
            except Exception as exc:
                c.atomic(root/'status.json',{'status':'worker_error','error_type':type(exc).__name__,'updated_at':time.time(),'mode':mode})
                results[mode]={'status':'worker_error','error_type':type(exc).__name__}
            try:refresh_account(mode)
            except Exception as exc:results[mode+'_read_error']=type(exc).__name__
        c.atomic(c.ROOT/'worker-status.json',{'updated_at':time.time(),'results':results})
        return results

if __name__=='__main__':
    try:print(json.dumps(run()))
    except BlockingIOError:print(json.dumps({'status':'busy'}))
