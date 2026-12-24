"""Isolated Trading 212 demo connector and durable submission journal. No live-host support."""
import base64
from decimal import Decimal,InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit,parse_qsl,urlencode
from urllib.request import Request,build_opener,HTTPRedirectHandler

BASE=Path(__file__).resolve().parent
ROOT=Path('/home/tsamuels1990/212-ai-research/runtime/t212-demo')
DEMO_BASE='https://demo.trading212.com/api/v0'
CONFIG=BASE/'.env.demo'

class DemoError(Exception):pass
class UncertainSubmission(DemoError):pass

class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):raise DemoError('Redirect refused')

def config_status(path=CONFIG):
    names=set()
    if path.exists():
        with path.open() as f:
            names={line.split('=',1)[0].strip() for line in f if '=' in line}
    missing=[k for k in ('T212_DEMO_API_KEY','T212_DEMO_AUTH_MODE') if k not in names]
    return {'mode':'demo_only','configured':not missing,'missing':missing,
            'host':DEMO_BASE,'live_orders_enabled':False,'broker_execution_verified':False}

def load_demo_credentials(path=CONFIG):
    # Dedicated practice file only. Never read the existing live-account .env.
    if not path.exists():raise DemoError('Separate demo credentials are not configured')
    allowed={'T212_DEMO_API_KEY','T212_DEMO_API_SECRET','T212_DEMO_AUTH_MODE','T212_DEMO_ACCOUNT_ID','T212_DEMO_WRITES_ENABLED'}
    values={}
    with path.open() as f:
        for line in f:
            key,sep,value=line.partition('=')
            if sep and key.strip() in allowed:values[key.strip()]=value.strip()
    key=values.get('T212_DEMO_API_KEY','');secret=values.get('T212_DEMO_API_SECRET','')
    mode=values.get('T212_DEMO_AUTH_MODE')
    if not key or mode not in ('basic','legacy') or (mode=='basic' and not secret):
        raise DemoError('Incomplete demo authentication configuration')
    if any(c in key+secret for c in '\r\n'):raise DemoError('Invalid credential format')
    return values

def order_body(ticker,quantity,kind='market',stop_price=None,max_quantity=1,time_validity='DAY'):
    if not re.fullmatch(r'[A-Za-z0-9_\.\-]{1,80}',ticker):raise DemoError('Invalid ticker')
    try:q=Decimal(str(quantity))
    except InvalidOperation:raise DemoError('Invalid quantity')
    if not q.is_finite() or q==0 or abs(q)>Decimal(str(max_quantity)):raise DemoError('Demo quantity cap')
    body={'ticker':ticker,'quantity':float(q)}
    if kind=='market':body['extendedHours']=False
    elif kind=='stop':
        try:p=Decimal(str(stop_price))
        except InvalidOperation:raise DemoError('Invalid stop price')
        if not p.is_finite() or p<=0:raise DemoError('Invalid stop price')
        if time_validity not in ('DAY','GOOD_TILL_CANCEL'):raise DemoError('Invalid stop validity')
        body.update(stopPrice=float(p),timeValidity=time_validity)
    else:raise DemoError('Unsupported demo order type')
    return body

def normalise_history_path(path):
    """Accept only same-origin historical-order pagination, never arbitrary URLs."""
    if not isinstance(path,str):raise DemoError('Invalid order-history page path')
    if path.startswith('/api/v0/'):path=path[len('/api/v0'):]
    url=urlsplit(path)
    if url.scheme or url.netloc or url.fragment or url.path!='/equity/history/orders':
        raise DemoError('Unexpected order-history page path')
    pairs=parse_qsl(url.query,keep_blank_values=True)
    keys=[key for key,value in pairs]
    if len(keys)!=len(set(keys)) or not pairs:raise DemoError('Invalid order-history query')
    for key,value in pairs:
        if key=='limit':
            if not re.fullmatch(r'[0-9]{1,2}',value) or not 1<=int(value)<=50:raise DemoError('Invalid history limit')
        elif key=='cursor':
            if not re.fullmatch(r'[0-9]{1,20}',value):raise DemoError('Invalid history cursor')
        elif key=='ticker':
            if not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}',value):raise DemoError('Invalid history ticker')
        else:raise DemoError('Unexpected order-history query parameter')
    return url.path+'?'+urlencode(pairs)


class DemoClient:
    def __init__(self,key,secret='',auth_mode='basic',base_url=DEMO_BASE,
                 writes_enabled=False,expected_account_id=None,transport=None,pace_seconds=7):
        if base_url!=DEMO_BASE:raise DemoError('Only the fixed demo host is supported')
        if auth_mode not in ('basic','legacy') or not key or (auth_mode=='basic' and not secret):
            raise DemoError('Invalid demo credentials')
        if any(c in key+secret for c in '\r\n'):raise DemoError('Invalid authentication format')
        self._base=DEMO_BASE;self._key=key;self._secret=secret;self._mode=auth_mode
        self._write=bool(writes_enabled);self._expected=str(expected_account_id) if expected_account_id else None
        self._verified=None;self._transport=transport;self._pace=pace_seconds;self._last=0.
    def __repr__(self):return '<DemoClient demo.trading212.com; credentials redacted>'
    def request(self,method,path,body=None):
        if self._base!=DEMO_BASE:raise DemoError('Demo origin changed')
        if path.startswith('/equity/history/orders?'):
            if method!='GET':raise DemoError('History pagination is read-only')
            path=normalise_history_path(path)
        elif not re.fullmatch(r'/equity/(account/summary|positions|orders|orders/[0-9]+|orders/market|orders/stop|history/orders|metadata/instruments|metadata/exchanges)(\?limit=[0-9]+)?',path):
            raise DemoError('Unexpected demo API path')
        if method not in ('GET','POST','DELETE'):raise DemoError('Unexpected method')
        if method!='GET' and (not self._write or not self._verified or not self._expected):
            raise DemoError('Demo writes require verified, pinned account and explicit enablement')
        if method=='POST' and path not in ('/equity/orders/market','/equity/orders/stop'):raise DemoError('Unexpected write endpoint')
        if method=='DELETE' and not re.fullmatch('/equity/orders/[0-9]+',path):raise DemoError('Unexpected cancel endpoint')
        if self._transport:return self._transport(method,path,body)
        elapsed=time.monotonic()-self._last
        if elapsed<self._pace:time.sleep(self._pace-elapsed)
        self._last=time.monotonic()
        auth=('Basic '+base64.b64encode((self._key+':'+self._secret).encode()).decode()
              if self._mode=='basic' else self._key)
        data=json.dumps(body).encode() if body is not None else None
        req=Request(self._base+path,data=data,method=method,
                    headers={'Authorization':auth,'Content-Type':'application/json'})
        limit=16*1024*1024 if path=='/equity/metadata/instruments' else 2*1024*1024
        try:
            with build_opener(NoRedirects()).open(req,timeout=15) as response:raw=response.read(limit+1)
        except HTTPError as exc:
            self.last_error={'http_status':exc.code}
            try:
                payload=json.loads(exc.read(16384))
                if isinstance(payload,dict):
                    self.last_error['fields']=list(payload)[:20]
                    for field in ('code','errorCode','message','detail','details','reason','context'):
                        if field in payload:
                            text=json.dumps(payload[field],ensure_ascii=True)
                            for credential in (self._key,self._secret,auth,auth.removeprefix('Basic ')):
                                if credential:text=text.replace(credential,'[REDACTED]')
                            self.last_error[field]=text[:1500]
            except Exception:pass
            raise
        if len(raw)>limit:raise DemoError('Demo response too large')
        return json.loads(raw) if raw else {}
    def verify(self):
        self._verified=None
        value=self.request('GET','/equity/account/summary')
        if not isinstance(value,dict) or not value.get('id') or not re.fullmatch('[A-Z]{3}',value.get('currency','')):
            raise DemoError('Invalid account response')
        if self._expected and str(value['id'])!=self._expected:raise DemoError('Pinned demo account mismatch')
        self._verified=str(value['id']);return value
    def snapshot(self):
        summary=self.verify();positions=self.request('GET','/equity/positions')
        orders=self.request('GET','/equity/orders')
        if not isinstance(positions,list) or not isinstance(orders,list):raise DemoError('Invalid broker snapshot')
        return {'summary':summary,'positions':positions,'pending_orders':orders,'received_at':time.time(),
                'host':DEMO_BASE,'live_orders_enabled':False}

class Journal:
    def __init__(self,path,max_quantity=1):
        cap=Decimal(str(max_quantity))
        if not cap.is_finite() or not 0<cap<=100000:raise DemoError('Invalid journal quantity cap')
        self.max_quantity=float(cap)
        path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(path,timeout=30);self.db.row_factory=sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('CREATE TABLE IF NOT EXISTS intents(id TEXT PRIMARY KEY,account TEXT,method TEXT,path TEXT,body TEXT,state TEXT,broker_id TEXT,broker_status TEXT,updated REAL)')
        self.db.execute('CREATE TABLE IF NOT EXISTS broker_errors(intent TEXT,received REAL,detail TEXT)')
        self.db.commit()
    def close(self):self.db.close()
    def submit(self,client,intent_id,method,path,body):
        if not client._verified or not client._expected or not client._write:
            raise DemoError('Verify and pin a demo account before submitting')
        if not re.fullmatch('[A-Za-z0-9_.:-]{1,120}',intent_id):raise DemoError('Invalid stable intent identifier')
        if method=='POST':
            kind=path.rsplit('/',1)[-1]
            if not isinstance(body,dict) or body!=order_body(body.get('ticker',''),body.get('quantity'),kind,body.get('stopPrice'),max_quantity=self.max_quantity,time_validity=body.get('timeValidity','DAY')):
                raise DemoError('Unvalidated order body')
        elif method!='DELETE' or body is not None or not re.fullmatch('/equity/orders/[0-9]+',path):
            raise DemoError('Unvalidated journal operation')
        encoded=json.dumps(body,sort_keys=True,allow_nan=False)
        self.db.execute('BEGIN IMMEDIATE')
        try:
            prior=self.db.execute('SELECT * FROM intents WHERE id=?',(intent_id,)).fetchone()
            if prior:
                if (prior['account'],prior['method'],prior['path'],prior['body'])!=(client._verified,method,path,encoded):
                    raise DemoError('Intent identifier reused for a different request')
                if prior['state'] in ('SUBMITTING','UNKNOWN'):raise UncertainSubmission('Prior request outcome is uncertain; do not resend')
                self.db.commit();return dict(prior)
            if self.db.execute("SELECT 1 FROM intents WHERE account=? AND state IN ('SUBMITTING','UNKNOWN')",(client._verified,)).fetchone():
                raise UncertainSubmission('Resolve the existing uncertain submission first')
            self.db.execute('INSERT INTO intents VALUES(?,?,?,?,?,?,?,?,?)',
                (intent_id,client._verified,method,path,encoded,'SUBMITTING',None,None,time.time()))
            self.db.commit()
        except Exception:self.db.rollback();raise
        try:
            response=client.request(method,path,body if method=='POST' else None)
            if method=='POST':
                if not isinstance(response,dict) or not isinstance(response.get('id'),int):raise DemoError('Missing broker order identifier')
                broker_id=str(response['id']);state='ACKNOWLEDGED';broker_status=response.get('status','UNKNOWN')
            else:broker_id=path.rsplit('/',1)[1];state='CANCEL_REQUESTED';broker_status='UNCONFIRMED'
            self.db.execute('UPDATE intents SET state=?,broker_id=?,broker_status=?,updated=? WHERE id=?',
                            (state,broker_id,broker_status,time.time(),intent_id));self.db.commit()
            return dict(self.db.execute('SELECT * FROM intents WHERE id=?',(intent_id,)).fetchone())
        except HTTPError as exc:
            self.db.execute('INSERT INTO broker_errors VALUES(?,?,?)',(intent_id,time.time(),json.dumps(getattr(client,'last_error',{'http_status':exc.code}))))
            # A definitive validation/auth rejection differs from an unknown timeout.
            rejected=exc.code in (400,401,403,404,422)
            state='REJECTED' if rejected else 'UNKNOWN'
            self.db.execute('UPDATE intents SET state=?,broker_status=?,updated=? WHERE id=?',
                            (state,'HTTP_'+str(exc.code),time.time(),intent_id));self.db.commit()
            if rejected:raise DemoError('Broker rejected the demo request: HTTP '+str(exc.code)) from None
            raise UncertainSubmission('Broker response does not establish an order outcome') from None
        except Exception:
            # API writes are non-idempotent. Even an error response never triggers automatic replay.
            self.db.execute("UPDATE intents SET state='UNKNOWN',updated=? WHERE id=?",(time.time(),intent_id))
            self.db.commit();raise UncertainSubmission('Submission outcome uncertain; inspect broker before any new request') from None
    def order(self,client,intent_id,ticker,quantity,kind='market',stop_price=None,time_validity='DAY'):
        return self.submit(client,intent_id,'POST','/equity/orders/'+kind,
                           order_body(ticker,quantity,kind,stop_price,max_quantity=self.max_quantity,time_validity=time_validity))
    def cancel(self,client,intent_id,original_intent):
        row=self.db.execute('SELECT * FROM intents WHERE id=?',(original_intent,)).fetchone()
        if not row or row['account']!=client._verified or not row['broker_id'] or row['method']!='POST':
            raise DemoError('Cancel only a broker order owned by this journal and account')
        return self.submit(client,intent_id,'DELETE','/equity/orders/'+row['broker_id'],None)
    def known_orders(self,client):
        return [dict(r) for r in self.db.execute('SELECT * FROM intents WHERE account=?',(client._verified,))]

def probe():
    status=config_status();ROOT.mkdir(parents=True,exist_ok=True)
    if not status['configured']:
        status['status']='waiting_for_separate_demo_credentials'
    else:
        cfg=load_demo_credentials()
        client=DemoClient(cfg['T212_DEMO_API_KEY'],cfg.get('T212_DEMO_API_SECRET',''),cfg['T212_DEMO_AUTH_MODE'])
        snapshot=client.snapshot()
        # This probe never enables writes, even if the credential file contains an enable flag.
        status.update(status='demo_read_only_verified',currency=snapshot['summary']['currency'],
                      account_fingerprint=hashlib.sha256(str(snapshot['summary']['id']).encode()).hexdigest()[:12],
                      position_count=len(snapshot['positions']),pending_order_count=len(snapshot['pending_orders']))
    temp=ROOT/'status.tmp';temp.write_text(json.dumps(status,indent=2)+'\n');temp.replace(ROOT/'status.json')
    print(json.dumps(status));return status

if __name__=='__main__':
    try:probe()
    except Exception as exc:
        print(json.dumps({'status':'demo_probe_failed','error_type':type(exc).__name__,'http_status':getattr(exc,'code',None),
                          'live_orders_enabled':False}));raise SystemExit(1)
