"""Durable account selection. A switch changes entries; owned positions keep being managed."""
from pathlib import Path
from contextlib import contextmanager
import copy
import fcntl
import hashlib
import json
import math
import os
import tempfile
import time

BASE=Path(__file__).resolve().parent
ROOT=Path('/home/tsamuels1990/212-ai-research/runtime/account-control')
PRACTICE=ROOT.parent/'t212-demo/portfolio-practice'
LIVE=ROOT.parent/'t212-live/portfolio-live'
MODES={'practice','live','paused'}

class ControlError(ValueError):pass

def read(path,default=None):
    try:return json.loads(Path(path).read_text())
    except FileNotFoundError:return copy.deepcopy(default)

def atomic(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    fd,name=tempfile.mkstemp(prefix=path.name+'.',dir=path.parent)
    try:
        with os.fdopen(fd,'w') as f:
            json.dump(value,f,allow_nan=False,indent=2);f.write('\n');f.flush();os.fsync(f.fileno())
        os.replace(name,path)
    finally:
        if os.path.exists(name):os.unlink(name)

@contextmanager
def locked(name='control.lock',nonblocking=False):
    ROOT.mkdir(parents=True,exist_ok=True,mode=0o700)
    with (ROOT/name).open('a') as f:
        fcntl.flock(f,fcntl.LOCK_EX|(fcntl.LOCK_NB if nonblocking else 0))
        yield

def state():
    return read(ROOT/'control.json',{'requested_mode':'practice','active_mode':'practice','revision':0,'updated_at':0,'activation_error':None})

def entries_allowed(mode):
    s=state()
    return s['requested_mode']==s['active_mode']==mode

def source_hashes():
    manifest=read(ROOT/'release.json',{})
    hashes=manifest.get('source_hashes',{})
    if not hashes:raise ControlError('Account switch release has not been validated')
    for name,wanted in hashes.items():
        path=BASE/name
        if path.parent!=BASE or hashlib.sha256(path.read_bytes()).hexdigest()!=wanted:
            raise ControlError('Account switch source changed; validation required')
    return manifest

def validate_live_config(cfg):
    release=source_hashes()
    if cfg.get('host')!='https://live.trading212.com/api/v0' or not cfg.get('account_id'):
        raise ControlError('Live account is not pinned')
    seed=cfg.get('initial_capital_gbp')
    if not isinstance(seed,(float,int)) or not math.isfinite(seed) or not 0<seed<=100:
        raise ControlError('Live starting capital must be within the authorised £100')
    if not release.get('live_tests_passed'):raise ControlError('Live execution validation is incomplete')

def budget_account(account,cfg):
    """Reinvest seed and trading returns, without granting access to later deposits."""
    value=copy.deepcopy(account)
    if str(value.get('id'))!=str(cfg['account_id']) or value.get('currency')!='GBP':
        raise ControlError('Unexpected live account or currency')
    investments=value.get('investments',{})
    numbers=[value.get('totalValue'),value.get('cash',{}).get('availableToTrade'),investments.get('realizedProfitLoss'),investments.get('unrealizedProfitLoss'),investments.get('currentValue')]
    if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) for v in numbers):
        raise ControlError('Invalid live account balances')
    funding=cfg.get('authorised_funding_gbp',cfg['initial_capital_gbp'])
    if isinstance(funding,bool) or not isinstance(funding,(int,float)) or not math.isfinite(funding) or funding<=0:raise ControlError('Invalid authorised funding')
    budget=max(0.,funding+investments['realizedProfitLoss']-cfg['initial_realized_profit_gbp']+investments['unrealizedProfitLoss'])
    value['totalValue']=min(value['totalValue'],budget)
    value['cash']['availableToTrade']=max(0.,min(value['cash']['availableToTrade'],budget-investments['currentValue']))
    return value

def readiness():
    try:
        cfg=read(LIVE/'config.json',{})
        validate_live_config(cfg)
        cached=read(LIVE/'account-cache.json',{})
        if not 0<=time.time()-cached.get('received_at',0)<=120:
            raise ControlError('Refresh the live account check before switching')
        if cached.get('error'):raise ControlError(cached.get('error_detail') or 'Live account check failed')
        snap=cached['snapshot'];budget_account(snap['summary'],cfg)
        if not cfg.get('ever_activated'):
            if snap['positions'] or snap['pending_orders']:raise ControlError('Initial live account must have no existing holdings or orders')
            if budget_account(snap['summary'],cfg)['totalValue']<5:
                raise ControlError('At least £5 of authorised live capital is required')
        return {'ready':True,'reason':None,'initial_capital_gbp':cfg['initial_capital_gbp']}
    except (ControlError,KeyError,TypeError,OSError,ValueError) as exc:
        reason=str(exc) if isinstance(exc,ControlError) else 'Live setup is incomplete'
        return {'ready':False,'reason':reason}

def request_mode(mode,revision,confirm_live=False):
    if mode not in MODES:raise ControlError('Unknown trading mode')
    with locked():
        s=state()
        if revision!=s['revision']:raise ControlError('Trading mode changed; refresh and try again')
        if mode=='live':
            if not confirm_live:raise ControlError('Confirm real-money AI trading to select live')
            check=readiness()
            if not check['ready']:raise ControlError(check['reason'])
        s.update(requested_mode=mode,revision=s['revision']+1,updated_at=time.time(),activation_error=None)
        atomic(ROOT/'control.json',s)
        with (ROOT/'audit.jsonl').open('a') as f:
            f.write(json.dumps({'event':'mode_requested','mode':mode,'revision':s['revision'],'at':time.time(),'live_consent':bool(mode=='live' and confirm_live)})+'\n')
        return s

def acknowledge():
    with locked():
        s=state();mode=s['requested_mode']
        if mode=='live':
            check=readiness()
            if not check['ready']:
                s.update(active_mode='paused',activation_error=check['reason']);atomic(ROOT/'control.json',s);return s
            cfg=read(LIVE/'config.json')
            cfg.update(enabled=True,ever_activated=True);atomic(LIVE/'config.json',cfg)
        s.update(active_mode=mode,activation_error=None,acknowledged_at=time.time())
        atomic(ROOT/'control.json',s);return s

def account_view(mode):
    if mode not in ('practice','live'):raise ControlError('Unknown account')
    root=PRACTICE if mode=='practice' else LIVE
    cache=read(root/'account-cache.json',{})
    result={'mode':mode,'received_at':cache.get('received_at'),'error':cache.get('error'),
            'worker':read(root/'status.json',{}),'positions':[],'error_detail':cache.get('error_detail'),
            'stale':not 0<=time.time()-cache.get('received_at',0)<=900}
    snap=cache.get('snapshot')
    if snap:
        summary=snap['summary'];inv=summary.get('investments',{})
        result['summary']={'currency':summary.get('currency'),'total_value':summary.get('totalValue'),
            'cash':summary.get('cash',{}).get('availableToTrade'),'invested':inv.get('currentValue'),
            'unrealized_profit':inv.get('unrealizedProfitLoss'),'realized_profit':inv.get('realizedProfitLoss')}
        for p in snap['positions']:
            instrument=p.get('instrument') or {};wallet=p.get('walletImpact') or {}
            result['positions'].append({'ticker':p.get('ticker') or instrument.get('ticker'),
                'name':instrument.get('name'),'quantity':p.get('quantity'),'price':p.get('currentPrice'),
                'value':wallet.get('currentValue'),'profit':wallet.get('unrealizedProfitLoss')})
        result['pending_orders']=len(snap['pending_orders']) if isinstance(snap.get('pending_orders'),list) else None
        result['account_fingerprint']=hashlib.sha256(str(summary['id']).encode()).hexdigest()[:12]
    ledger=read(root/'ledger.json',{'active':[],'completed':[]})
    result['active_cycles']=len(ledger['active']);result['completed_cycles']=len(ledger['completed'])
    if mode=='practice':
        evaluation=read(root/'evaluation-current.json',{})
        result['evaluation']=read(evaluation.get('status_path',root/'missing.json'),{})
    else:
        cfg=read(root/'config.json',{})
        result['initial_capital_gbp']=cfg.get('initial_capital_gbp')
        result['ever_activated']=cfg.get('ever_activated',False)
        result['authorised_funding_gbp']=cfg.get('authorised_funding_gbp',cfg.get('initial_capital_gbp'))
        if snap:
            managed=budget_account(snap['summary'],cfg)
            result['ai_equity_budget_gbp']=managed['totalValue']
            result['ai_available_cash_gbp']=managed['cash']['availableToTrade']
    return result


def set_funding(amount,revision):
    if isinstance(amount,bool) or not isinstance(amount,(float,int)) or not math.isfinite(amount) or not 0<amount<=1000000:
        raise ControlError('Enter a positive funding amount, up to £1,000,000')
    amount=round(amount,2)
    if amount<.01:raise ControlError('Approved funding must be at least £0.01')
    with locked():
        s=state()
        if revision!=s['revision']:raise ControlError('Settings changed; refresh and try again')
        cfg=read(LIVE/'config.json',{});validate_live_config(cfg)
        cache=read(LIVE/'account-cache.json',{})
        if cache.get('error') or not 0<=time.time()-cache.get('received_at',0)<=120:
            raise ControlError('Refresh live account data before changing the budget')
        account=cache['snapshot']['summary'];budget_account(account,cfg)
        previous=cfg.get('authorised_funding_gbp',cfg['initial_capital_gbp'])
        if amount>previous:
            inv=account['investments']
            trading_return=inv['realizedProfitLoss']-cfg['initial_realized_profit_gbp']+inv['unrealizedProfitLoss']
            if amount+trading_return>account['totalValue']+.005:
                raise ControlError('Add the extra funds to Trading 212 and refresh before increasing the budget')
        cfg['authorised_funding_gbp']=amount
        cfg['funding_revision']=cfg.get('funding_revision',0)+1
        cfg['funding_updated_at']=time.time();atomic(LIVE/'config.json',cfg)
        s.update(revision=s['revision']+1,updated_at=time.time());atomic(ROOT/'control.json',s)
        with (ROOT/'audit.jsonl').open('a') as f:
            f.write(json.dumps({'event':'funding_authorised','previous_gbp':previous,'funding_gbp':amount,'at':time.time(),'revision':s['revision']})+'\n')
        return dict(s,authorised_funding_gbp=amount)
