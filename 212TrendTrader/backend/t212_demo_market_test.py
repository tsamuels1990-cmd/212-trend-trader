"""One-shot demo fill/protection/recovery test; no strategy or live trading."""
from datetime import datetime,timezone,timedelta
import fcntl
import hashlib
import json
import os
from pathlib import Path
import time
from urllib.error import HTTPError,URLError
import t212_demo_execution as d

ROOT=d.ROOT/'market-hours-test'
TERMINAL={'DONE','DONE_WITH_RECONCILIATION_GAP','FAILED_CLEAN','NEEDS_REVIEW','EXPIRED'}

def stamp():return datetime.now(timezone.utc).isoformat()
def atomic(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_suffix('.tmp');temp.write_text(json.dumps(value,indent=2)+'\n');temp.replace(path)
def parsed(value):
    dt=datetime.fromisoformat(value.replace('Z','+00:00'))
    if dt.tzinfo is None:raise d.DemoError('Timezone missing from market schedule')
    return dt.timestamp()

def regular_window(events,now,min_remaining=900):
    ordered=sorted((parsed(r['date']),r['type']) for r in events)
    past=[r for r in ordered if r[0]<=now]
    future=[r for r in ordered if r[0]>now]
    # Extended-hours events end the regular session; never treat them as OPEN.
    if not past or past[-1][1]!='OPEN' or now-past[-1][0]>8*3600:return False
    return bool(future and future[0][0]-now>=min_remaining)

def ticker(position):return position.get('ticker') or position.get('instrument',{}).get('ticker')

def order_id(row):return str(row.get('id',''))

def metadata(client,now):
    values=[]
    for name,path in [('demo-instruments.json','/equity/metadata/instruments'),('demo-exchanges.json','/equity/metadata/exchanges')]:
        file=d.ROOT/name;cached=json.loads(file.read_text()) if file.exists() else None
        if not cached or cached.get('host')!=d.DEMO_BASE or not 0<=now-cached.get('received_at',0)<=600:
            cached={'host':d.DEMO_BASE,'received_at':time.time(),'data':client.request('GET',path)}
            atomic(file,cached)
        values.append(cached['data'])
    return values

def schedule_for(instruments,exchanges,plan):
    item=next((r for r in instruments if r.get('ticker')==plan['ticker']),None)
    if not item or item.get('isin')!=plan['isin'] or item.get('currencyCode')!='USD':
        raise d.DemoError('Test instrument identity mismatch')
    for exchange in exchanges:
        for schedule in exchange.get('workingSchedules',[]):
            if schedule['id']==item['workingScheduleId']:return schedule['timeEvents']
    raise d.DemoError('No broker working schedule')

def make_plan():
    ROOT.mkdir(parents=True,exist_ok=True,mode=0o700);os.chmod(ROOT,0o700)
    proof=json.loads((d.ROOT/'gtc-stop-result.json').read_text())
    if not proof.get('pending_order_test_passed') or not proof.get('practice_account_clean') or proof.get('time_validity')!='GOOD_TILL_CANCEL':
        raise d.DemoError('Verified GTC submission/cancellation is required before a fill test')
    account=json.loads((d.ROOT/'status.json').read_text())
    instruments=json.loads((d.ROOT/'demo-instruments.json').read_text())['data']
    exchanges=json.loads((d.ROOT/'demo-exchanges.json').read_text())['data']
    plan={'version':1,'ticker':'AAPL_US_EQ','isin':'US0378331005','quantity':.01,
          'max_reference_notional_usd':10.,'account_fingerprint':account['account_fingerprint'],
          'host':d.DEMO_BASE,'live_orders_enabled':False,'stop_fraction':.02,'created_at':stamp()}
    now=time.time();events=schedule_for(instruments,exchanges,plan)
    openings=sorted(parsed(r['date']) for r in events if r['type']=='OPEN' and parsed(r['date'])>now)
    if not openings:raise d.DemoError('No future broker regular opening in metadata')
    start=openings[0]+1800
    plan['runner_sha256']=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    plan['client_sha256']=hashlib.sha256(Path(d.__file__).read_bytes()).hexdigest()
    plan.update(not_before=datetime.fromtimestamp(start,timezone.utc).isoformat(),
                expires_at=datetime.fromtimestamp(start+3600,timezone.utc).isoformat(),
                stop_submission_proof_sha256=hashlib.sha256((d.ROOT/'gtc-stop-result.json').read_bytes()).hexdigest())
    path=ROOT/'plan.json'
    if path.exists():raise d.DemoError('Existing one-shot plan must not be silently replaced')
    atomic(path,plan);atomic(ROOT/'state.json',{'phase':'READY','updated_at':stamp(),'live_orders_enabled':False})
    print(json.dumps(plan),flush=True);return plan

class Runner:
    def __init__(self,root,plan,client,pid=None):
        self.root=Path(root);self.plan=plan;self.c=client;self.pid=pid or os.getpid()
        self.j=d.Journal(self.root/'journal.sqlite')
        file=self.root/'state.json'
        self.state=json.loads(file.read_text()) if file.exists() else {'phase':'READY','live_orders_enabled':False}
    def close(self):self.j.close()
    def save(self,phase=None,**changes):
        if phase:self.state['phase']=phase
        self.state.update(changes,updated_at=stamp(),live_orders_enabled=False)
        atomic(self.root/'state.json',self.state)
    def position(self):
        rows=self.c.request('GET','/equity/positions')
        if any(ticker(r)!=self.plan['ticker'] for r in rows):raise d.DemoError('Unexpected holding in isolated test account')
        if len(rows)>1:raise d.DemoError('Unexpected multiple positions')
        return rows[0] if rows else None
    def pending(self):return self.c.request('GET','/equity/orders')
    def history(self):
        response=self.c.request('GET','/equity/history/orders?limit=50')
        if not isinstance(response,dict) or not isinstance(response.get('items'),list):raise d.DemoError('Invalid order-history response')
        return response['items']
    def historical(self,rows,identity):
        return [r for r in rows if order_id(r.get('order') or r)==str(identity)]
    def submit_order(self,kind,quantity,order_type='market',stop_price=None):
        try:
            return self.j.order(self.c,'fill-v1-'+kind,self.plan['ticker'],quantity,order_type,stop_price,time_validity='GOOD_TILL_CANCEL' if order_type=='stop' else 'DAY')
        except d.DemoError:
            row=self.own_order(kind)
            if row and row['state']=='REJECTED':return dict(row)
            raise
    def own_order(self,kind):return self.j.db.execute('SELECT * FROM intents WHERE id=?',('fill-v1-'+kind,)).fetchone()
    def cancel_and_confirm(self,kind):
        row=self.own_order(kind)
        if not row or not row['broker_id']:raise d.DemoError('No acknowledged owned order to cancel')
        identity=row['broker_id']
        if any(order_id(v)==identity for v in self.pending()):
            self.j.cancel(self.c,'fill-v1-cancel-'+kind,'fill-v1-'+kind)
        for _ in range(4):
            pending=self.pending();history=self.history()
            matches=self.historical(history,identity)
            states={(r.get('order') or r).get('status') for r in matches}
            if not any(order_id(v)==identity for v in pending) and 'CANCELLED' in states:return True
            if 'FILLED' in states:return False
        raise d.DemoError('Cancellation was not confirmed; do not send a competing sell')
    def ensure_buy_and_protection(self):
        existing=self.own_order('buy')
        if not existing:
            before=self.c.snapshot()
            if before['positions'] or before['pending_orders']:raise d.DemoError('Practice account is not empty')
            if before['summary']['currency']!='GBP' or before['summary'].get('cash',{}).get('availableToTrade',0)<10:
                raise d.DemoError('Unexpected currency or insufficient virtual test balance')
            self.save('BUYING',before_summary=before['summary'],first_process_pid=self.pid)
        result=self.submit_order('buy',self.plan['quantity'])
        if result['state']=='REJECTED':
            self.save('EXITING',buy_rejected=True);return self.exit_and_reconcile()
        self.save('BUY_ACKNOWLEDGED',buy_order_id=result['broker_id'])
        position=None
        for _ in range(5):
            position=self.position()
            if position and abs(float(position['quantity'])-self.plan['quantity'])<1e-8:break
        else:
            self.cancel_and_confirm('buy')
            self.save('EXITING',partial_fill=True)
            return self.exit_and_reconcile()
        price=float(position.get('currentPrice') or position.get('averagePricePaid') or position.get('averagePrice') or 0)
        if price<=0 or price*self.plan['quantity']>self.plan['max_reference_notional_usd']:
            self.save('EXITING',price_guard_failed=True);return self.exit_and_reconcile()
        prior_stop=self.own_order('protective')
        stop_price=json.loads(prior_stop['body'])['stopPrice'] if prior_stop else round(price*(1-self.plan['stop_fraction']),2)
        self.save('ATTACHING_STOP',quantity=float(position['quantity']),reference_price=price,stop_price=stop_price)
        stop=self.submit_order('protective',-self.plan['quantity'],'stop',stop_price)
        if stop['state']=='REJECTED':
            self.save('EXITING',protective_stop_rejected=True);return self.exit_and_reconcile()
        if not any(order_id(r)==stop['broker_id'] for r in self.pending()):
            self.save('EXITING',stop_not_pending=True)
            # No second sell is sent without inspecting history/position first.
            return self.exit_and_reconcile()
        self.save('PROTECTED',protective_order_id=stop['broker_id'],protected_process_pid=self.pid,
                  protected_at=stamp(),broker_held_stop_verified=True)
        return self.state
    def resume_protected(self):
        if self.pid==self.state['protected_process_pid']:return self.state
        position=self.position();identity=self.state['protective_order_id']
        if position and self.state['phase']=='PROTECTED':
            if not any(order_id(r)==str(identity) for r in self.pending()):
                raise d.DemoError('Expected broker-held protection is missing')
            # Controlled read-failure injection; never a failed or repeated write.
            try:raise TimeoutError('controlled read-only outage simulation')
            except TimeoutError:self.save(read_failure_simulated=True)
            if not any(order_id(r)==str(identity) for r in self.pending()):
                raise d.DemoError('Protection changed after controlled read failure')
            self.save('CANCELLING_STOP',server_process_restart_verified=True,resumed_process_pid=self.pid)
        if position:
            cancelled=self.cancel_and_confirm('protective')
            if not cancelled and self.position():
                raise d.DemoError('Stop filled or cancellation ambiguous while holding remains')
        self.save('EXITING',server_process_restart_verified=True,resumed_process_pid=self.pid)
        return self.exit_and_reconcile()
    def exit_and_reconcile(self):
        position=self.position()
        if position:
            quantity=float(position['quantity'])
            if quantity<=0 or quantity>self.plan['quantity']+1e-8:raise d.DemoError('Unexpected test holding quantity')
            # Never compete with an active protective stop or an unresolved order.
            pending=self.pending()
            protective=self.own_order('protective')
            if protective and any(order_id(r)==protective['broker_id'] for r in pending):
                if not self.cancel_and_confirm('protective'):raise d.DemoError('Stop may have filled; recheck instead of selling')
                position=self.position()
                if not position:return self.exit_and_reconcile()
                quantity=float(position['quantity'])
            prior_sell=self.own_order('sell')
            if prior_sell:quantity=abs(float(json.loads(prior_sell['body'])['quantity']))
            result=self.submit_order('sell',-quantity)
            if result['state']=='REJECTED':
                pos=self.position()
                if pos and not self.pending():
                    price=float(pos.get('currentPrice') or pos.get('averagePricePaid') or pos.get('averagePrice') or 0)
                    if price>0:
                        restored=self.submit_order('restored-protective',-float(pos['quantity']),'stop',round(price*.98,2))
                        self.save(restored_protective_order_id=restored.get('broker_id'))
                raise d.DemoError('Cleanup sell rejected; review restored protection and broker state')
            self.save('EXITING',sell_order_id=result['broker_id'])
        for _ in range(5):
            remaining=self.position();pending=self.pending()
            if not remaining and not pending:break
        else:raise d.DemoError('Test position or pending order remains; manual review required')
        after=self.c.snapshot();history=self.history()
        buy=self.own_order('buy');sell=self.own_order('sell');stop=self.own_order('protective')
        buy_rows=self.historical(history,buy['broker_id']) if buy and buy['broker_id'] else []
        sell_rows=self.historical(history,sell['broker_id']) if sell and sell['broker_id'] else []
        stop_rows=self.historical(history,stop['broker_id']) if stop and stop['broker_id'] else []
        filled=lambda rows:any((r.get('order') or r).get('status')=='FILLED' for r in rows)
        executed=filled(buy_rows) and (filled(sell_rows) or filled(stop_rows))
        before=self.state.get('before_summary',{})
        cash_delta=after['summary'].get('cash',{}).get('availableToTrade',0)-before.get('cash',{}).get('availableToTrade',0)
        pnl_delta=after['summary'].get('investments',{}).get('realizedProfitLoss',0)-before.get('investments',{}).get('realizedProfitLoss',0)
        cash_reconciled=abs(cash_delta-pnl_delta)<=.05
        result={'completed_at':stamp(),'host':d.DEMO_BASE,'live_orders_enabled':False,
                'practice_account_clean':not after['positions'] and not after['pending_orders'] and after['summary'].get('cash',{}).get('reservedForOrders',0)==0,
                'buy_and_exit_fills_verified':executed,'protective_stop_submitted':bool(stop and stop['broker_id']),
                'stop_trigger_fill_observed':filled(stop_rows),'server_process_restart_verified':self.state.get('server_process_restart_verified',False),
                'controlled_read_failure_test':self.state.get('read_failure_simulated',False),
                'cash_delta_gbp':cash_delta,'realized_pnl_delta_gbp':pnl_delta,'cash_reconciliation_within_5p':cash_reconciled,
                'before_summary':before,'after_summary':after['summary'],'broker_history':buy_rows+sell_rows+stop_rows,
                'limitations':['Demo execution is not live liquidity','Controlled read failure is not an actual network disconnection',
                               'A pending protective stop does not prove a future trigger fill','No strategy is connected or promoted']}
        atomic(self.root/'result.json',result)
        done=executed and result['practice_account_clean'] and self.state.get('broker_held_stop_verified',False) and self.state.get('server_process_restart_verified',False)
        phase='DONE' if done and cash_reconciled else ('DONE_WITH_RECONCILIATION_GAP' if done else 'FAILED_CLEAN')
        self.save(phase,result_file='result.json')
        return self.state
    def run(self):
        phase=self.state['phase']
        if phase in TERMINAL:return self.state
        if phase in ('READY','BUYING','BUY_ACKNOWLEDGED','ATTACHING_STOP'):return self.ensure_buy_and_protection()
        if phase in ('PROTECTED','CANCELLING_STOP'):return self.resume_protected()
        if phase=='EXITING':return self.exit_and_reconcile()
        raise d.DemoError('Unknown persisted test phase')

def run_if_due():
    path=ROOT/'plan.json'
    if not path.exists():return {'status':'no_plan'}
    plan=json.loads(path.read_text());now=time.time()
    if plan.get('runner_sha256')!=hashlib.sha256(Path(__file__).read_bytes()).hexdigest() or plan.get('client_sha256')!=hashlib.sha256(Path(d.__file__).read_bytes()).hexdigest():
        raise d.DemoError('Frozen one-shot test source changed; explicit review required')
    state=json.loads((ROOT/'state.json').read_text())
    if state['phase'] in TERMINAL:return state
    active=state['phase']!='READY'
    if not active and now<parsed(plan['not_before']):return {'status':'waiting_for_regular_session','not_before':plan['not_before'],'live_orders_enabled':False}
    if not active and now>parsed(plan['expires_at']):
        state.update(phase='EXPIRED',updated_at=stamp(),live_orders_enabled=False);atomic(ROOT/'state.json',state);return state
    with (ROOT/'run.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return {'status':'another_test_process_is_running'}
        cfg=d.load_demo_credentials()
        client=d.DemoClient(cfg['T212_DEMO_API_KEY'],cfg.get('T212_DEMO_API_SECRET',''),cfg['T212_DEMO_AUTH_MODE'])
        account=client.verify()
        if hashlib.sha256(str(account['id']).encode()).hexdigest()[:12]!=plan['account_fingerprint']:
            raise d.DemoError('Practice account changed from the verified plan')
        instruments,exchanges=metadata(client,now)
        if not regular_window(schedule_for(instruments,exchanges,plan),now):
            return {'status':'broker_regular_session_not_open','live_orders_enabled':False}
        if plan['ticker']!='AAPL_US_EQ' or plan['quantity']!=.01 or plan.get('host')!=d.DEMO_BASE or plan.get('stop_fraction')!=.02 or plan.get('max_reference_notional_usd')!=10.:
            raise d.DemoError('Unexpected test plan')
        # Verified same-client account is pinned before enabling this single demo test.
        client._expected=str(account['id']);client._write=True
        runner=Runner(ROOT,plan,client)
        try:
            result=runner.run();print(json.dumps({'phase':result['phase'],'live_orders_enabled':False}),flush=True);return result
        except Exception as exc:
            transient_read=not isinstance(exc,d.UncertainSubmission) and (isinstance(exc,TimeoutError) or isinstance(exc,URLError) and not isinstance(exc,HTTPError) or isinstance(exc,HTTPError) and exc.code in (408,429,500,502,503,504))
            runner.save(None if transient_read else 'NEEDS_REVIEW',error_type=type(exc).__name__,recoverable_read_failure=transient_read)
            print(json.dumps({'phase':runner.state['phase'],'error_type':type(exc).__name__,'live_orders_enabled':False}),flush=True)
            return runner.state
        finally:runner.close()

if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser();parser.add_argument('--plan',action='store_true');args=parser.parse_args()
    try:
        if args.plan:make_plan()
        else:print(json.dumps(run_if_due()),flush=True)
    except Exception as exc:
        ROOT.mkdir(parents=True,exist_ok=True)
        failure={'updated_at':stamp(),'error_type':type(exc).__name__,'http_status':getattr(exc,'code',None),'live_orders_enabled':False}
        atomic(ROOT/'scheduler-error.json',failure);print(json.dumps(failure),flush=True);raise SystemExit(1)
