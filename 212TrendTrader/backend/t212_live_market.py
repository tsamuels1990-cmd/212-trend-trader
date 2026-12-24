"""One-shot demo fill/protection/recovery test; no strategy or live trading."""
from datetime import datetime,timezone,timedelta
import fcntl
import hashlib
import json
import os
from pathlib import Path
import time
from urllib.error import HTTPError,URLError
import t212_live_execution as d

ROOT=d.ROOT/'market-hours-test'
TERMINAL={'DONE','DONE_WITH_RECONCILIATION_GAP','FAILED_CLEAN','NEEDS_REVIEW','EXPIRED'}

def stamp():return datetime.now(timezone.utc).isoformat()
def atomic(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_suffix('.tmp');temp.write_text(json.dumps(value,indent=2)+'\n');temp.replace(path)
def parsed(value):
    dt=datetime.fromisoformat(value.replace('Z','+00:00'))
    if dt.tzinfo is None:raise d.LiveError('Timezone missing from market schedule')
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
    for name,path in [('live-instruments.json','/equity/metadata/instruments'),('live-exchanges.json','/equity/metadata/exchanges')]:
        file=d.ROOT/name;cached=json.loads(file.read_text()) if file.exists() else None
        if not cached or cached.get('host')!=d.LIVE_BASE or not 0<=now-cached.get('received_at',0)<=600:
            cached={'host':d.LIVE_BASE,'received_at':time.time(),'data':client.request('GET',path)}
            atomic(file,cached)
        values.append(cached['data'])
    return values

def schedule_for(instruments,exchanges,plan):
    item=next((r for r in instruments if r.get('ticker')==plan['ticker']),None)
    if not item or item.get('isin')!=plan['isin'] or item.get('currencyCode')!='USD':
        raise d.LiveError('Test instrument identity mismatch')
    for exchange in exchanges:
        for schedule in exchange.get('workingSchedules',[]):
            if schedule['id']==item['workingScheduleId']:return schedule['timeEvents']
    raise d.LiveError('No broker working schedule')

class Runner:
    def __init__(self,root,plan,client,pid=None):
        self.root=Path(root);self.plan=plan;self.c=client;self.pid=pid or os.getpid()
        self.j=d.Journal(self.root/'journal.sqlite')
        file=self.root/'state.json'
        self.state=json.loads(file.read_text()) if file.exists() else {'phase':'READY','live_orders_enabled':True}
    def close(self):self.j.close()
    def save(self,phase=None,**changes):
        if phase:self.state['phase']=phase
        self.state.update(changes,updated_at=stamp(),live_orders_enabled=True)
        atomic(self.root/'state.json',self.state)
    def position(self):
        rows=self.c.request('GET','/equity/positions')
        if any(ticker(r)!=self.plan['ticker'] for r in rows):raise d.LiveError('Unexpected holding in isolated test account')
        if len(rows)>1:raise d.LiveError('Unexpected multiple positions')
        return rows[0] if rows else None
    def pending(self):return self.c.request('GET','/equity/orders')
    def history(self):
        response=self.c.request('GET','/equity/history/orders?limit=50')
        if not isinstance(response,dict) or not isinstance(response.get('items'),list):raise d.LiveError('Invalid order-history response')
        return response['items']
    def historical(self,rows,identity):
        return [r for r in rows if order_id(r.get('order') or r)==str(identity)]
    def submit_order(self,kind,quantity,order_type='market',stop_price=None):
        try:
            return self.j.order(self.c,'fill-v1-'+kind,self.plan['ticker'],quantity,order_type,stop_price,time_validity='GOOD_TILL_CANCEL' if order_type=='stop' else 'DAY')
        except d.LiveError:
            row=self.own_order(kind)
            if row and row['state']=='REJECTED':return dict(row)
            raise
    def own_order(self,kind):return self.j.db.execute('SELECT * FROM intents WHERE id=?',('fill-v1-'+kind,)).fetchone()
    def cancel_and_confirm(self,kind):
        row=self.own_order(kind)
        if not row or not row['broker_id']:raise d.LiveError('No acknowledged owned order to cancel')
        identity=row['broker_id']
        if any(order_id(v)==identity for v in self.pending()):
            self.j.cancel(self.c,'fill-v1-cancel-'+kind,'fill-v1-'+kind)
        for _ in range(4):
            pending=self.pending();history=self.history()
            matches=self.historical(history,identity)
            states={(r.get('order') or r).get('status') for r in matches}
            if not any(order_id(v)==identity for v in pending) and 'CANCELLED' in states:return True
            if 'FILLED' in states:return False
        raise d.LiveError('Cancellation was not confirmed; do not send a competing sell')
    def ensure_buy_and_protection(self):
        existing=self.own_order('buy')
        if not existing:
            before=self.c.snapshot()
            if before['positions'] or before['pending_orders']:raise d.LiveError('Practice account is not empty')
            if before['summary']['currency']!='GBP' or before['summary'].get('cash',{}).get('availableToTrade',0)<10:
                raise d.LiveError('Unexpected currency or insufficient virtual test balance')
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
