"""Small autonomous strategy trial on the fixed Trading 212 demo host only."""
from datetime import datetime,timezone
from decimal import Decimal,ROUND_DOWN
import fcntl
import gzip
import hashlib
import json
import math
from pathlib import Path
import time
from urllib.request import Request,urlopen
from urllib.parse import quote
import ai_adaptive_policy as adaptive
from urllib.error import HTTPError,URLError
import ai_event_context as events
import t212_demo_execution as d
import t212_demo_market_test as m

ROOT=d.ROOT/'ai-practice'
FINAL={'DONE','NO_FILL','NEEDS_REVIEW'}
TUNING_PATH=ROOT/'adaptive-policy.json'
TUNING=json.loads(TUNING_PATH.read_text())['selected_policy'] if TUNING_PATH.exists() else dict(adaptive.DEFAULT)
POLICY={'version':'practice-v2-adaptive','max_positions':1,'max_quantity':100000.,
        'stop_min':.02,'stop_max':.08,'max_new_entries_per_session':1,'stop_cooldown_sessions':5,
        'entry_delay_seconds':300,'entry_window_seconds':3600,'adaptive':TUNING}



def digest(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()
def fingerprint(account):return hashlib.sha256(str(account).encode()).hexdigest()[:12]
def finite_positive(value):return isinstance(value,(int,float)) and math.isfinite(value) and value>0


def trading_events(instruments,exchanges,ticker,isin):
    return m.schedule_for(instruments,exchanges,{'ticker':ticker,'isin':isin})


def session_open(events,now):
    if not m.regular_window(events,now,min_remaining=300):return None
    starts=[m.parsed(v['date']) for v in events if v['type']=='OPEN' and m.parsed(v['date'])<=now]
    return max(starts) if starts else None


def candidate(record,instruments,exchanges,history,now,cooldowns):
    # Only immutable, timely pre-open selections for the immediately preceding session.
    if not record.get('timely') or record['signal_day']!=history['latest_day']:return None
    if record.get('model_sha256') is None or not 0<=now-record.get('asof',now+1)<=7200:return None
    catalogue={v['ticker']:v for v in instruments};days=[r['day'] for r in history['data']['SPY']['rows']]
    for row in sorted(record['rows'],key=lambda v:(-v['score'],v['symbol'])):
        if not finite_positive(row['score']):continue
        stopped=cooldowns.get(row['symbol'])
        if stopped and sum(day>stopped for day in days)<POLICY['stop_cooldown_sessions']:continue
        item=catalogue.get(row['ticker'])
        if not item or item.get('currencyCode')!='USD' or not item.get('isin'):continue
        try:opening=session_open(trading_events(instruments,exchanges,row['ticker'],item['isin']),now)
        except d.DemoError:continue
        if opening is None or not POLICY['entry_delay_seconds']<=now-opening<=POLICY['entry_window_seconds']:continue
        if not record['asof']<opening:continue
        day=datetime.fromtimestamp(opening,m.timezone.utc).astimezone(__import__('zoneinfo').ZoneInfo('America/New_York')).date().isoformat()
        if record['signal_day']>=day:continue
        path=events.AI/'runtime/broad-research/cache'/(hashlib.sha256(row['ticker'].encode()).hexdigest()+'.json.gz')
        if not path.exists():continue
        stock=json.loads(gzip.decompress(path.read_bytes()));identity=stock.get('identity',{})
        if identity.get('symbol','').upper()!=row['symbol'].upper() or identity.get('currency')!='USD':continue
        if stock['rows'][-1]['day']!=record['signal_day']:continue
        # Cross-check broker identity against its separate instrument catalogue.
        local=next((v for v in json.loads((events.BASE/'trading212_instruments.json').read_text()) if v['ticker']==row['ticker']),None)
        if not local or local.get('isin')!=item['isin']:continue
        price=stock['rows'][-1]['c']
        if not finite_positive(price):continue
        q=.001
        stop=row.get('stop')
        if not finite_positive(stop):continue
        return dict(ticker=row['ticker'],symbol=row['symbol'],isin=item['isin'],quantity=q,
                    max_reference_notional_usd=price*q*1.02,
                    stop_fraction=min(POLICY['stop_max'],max(POLICY['stop_min'],stop)),
                    reference_close=price,signal_day=record['signal_day'],entry_session=day,
                    exit_policy='adaptive_trailing_and_signal',entry_expires_at=opening+POLICY['entry_window_seconds'],host=d.DEMO_BASE,live_orders_enabled=False)
    return None


class Runner(m.Runner):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        amount=self.plan['quantity']
        if not finite_positive(amount) or amount>POLICY['max_quantity']:raise d.DemoError('Invalid planned share quantity')
        self.j.max_quantity=amount

    def check_owned(self):
        known={v['broker_id'] for v in self.j.known_orders(self.c) if v['broker_id']}
        if any(m.order_id(v) not in known for v in self.pending()):raise d.DemoError('Unexpected order in isolated practice account')
        pos=self.position()
        if pos and (not finite_positive(pos['quantity']) or pos['quantity']>self.plan['quantity']+1e-8):raise d.DemoError('Unexpected practice holding quantity')
        return pos

    def exit_and_reconcile(self):
        position=self.check_owned()
        protective=self.own_order('protective')
        if protective and any(m.order_id(v)==protective['broker_id'] for v in self.pending()):
            cancelled=self.cancel_and_confirm('protective')
            position=self.position()
            if not cancelled and position:raise d.DemoError('Protective fill and remaining position require review')
        if position:
            # Do not compete with another pending order, including an earlier market exit.
            prior=self.own_order('sell')
            if self.pending() and not prior:raise d.DemoError('Pending order blocks exit')
            amount=abs(float(json.loads(prior['body'])['quantity'])) if prior else float(position['quantity'])
            sell=self.submit_order('sell',-amount)
            if sell['state']=='REJECTED':
                remaining=self.position()
                if remaining and not self.pending():
                    price=remaining.get('currentPrice') or remaining.get('averagePricePaid') or remaining.get('averagePrice')
                    if finite_positive(price):
                        restored=self.submit_order('restored-protective',-float(remaining['quantity']),'stop',round(price*(1-self.plan['stop_fraction']),2))
                        self.save(restored_protective_order_id=restored.get('broker_id'))
                raise d.DemoError('Exit rejected; inspect restored practice protection')
            self.save('EXITING',sell_order_id=sell['broker_id'])
        for _ in range(3):
            if not self.position() and not self.pending():break
        else:
            self.save('EXITING');return self.state
        history=self.history();buy=self.own_order('buy');sell=self.own_order('sell');stop=self.own_order('protective')
        selected=[]
        for order in (buy,sell,stop):
            if order and order['broker_id']:selected.extend(self.historical(history,order['broker_id']))
        filled=lambda order:bool(order and any((v.get('order') or v).get('status')=='FILLED' for v in self.historical(history,order['broker_id'])))
        if filled(buy) and not (filled(sell) or filled(stop)):raise d.DemoError('Broker exit history not reconciled')
        after=self.c.snapshot();before=self.state.get('before_summary',{})
        cash_delta=after['summary'].get('cash',{}).get('availableToTrade',0)-before.get('cash',{}).get('availableToTrade',0)
        pnl_delta=after['summary'].get('investments',{}).get('realizedProfitLoss',0)-before.get('investments',{}).get('realizedProfitLoss',0)
        fees=0.;seen=set()
        for row in selected:
            fill=row.get('fill') or {}
            if not fill:continue
            identity=fill.get('id')
            if identity is None:raise d.DemoError('Missing settlement fill identity')
            if identity in seen:continue
            seen.add(identity)
            for fee in (fill.get('walletImpact') or {}).get('taxes',[]):
                value=fee.get('quantity')
                if fee.get('currency')!='GBP' or not isinstance(value,(int,float)) or not math.isfinite(value):
                    raise d.DemoError('Unverified settlement fee')
                fees+=value
        expected_cash_delta=pnl_delta+fees
        result={'completed_at':m.stamp(),'ticker':self.plan['ticker'],'symbol':self.plan['symbol'],
                'entry_session':self.plan['entry_session'],'exit_session':datetime.now(timezone.utc).date().isoformat(),
                'exit_reason':self.state.get('exit_reason','STOP' if filled(stop) else 'CLEANUP'),
                'filled_buy':filled(buy),'filled_exit':filled(sell) or filled(stop),'broker_history':selected,
                'cash_delta_gbp':cash_delta,'realized_pnl_delta_gbp':pnl_delta,'settlement_fees_gbp':fees,'expected_cash_delta_gbp':expected_cash_delta,'cash_reconciled_within_5p':abs(cash_delta-expected_cash_delta)<=.05,
                'practice_account_clean':not after['positions'] and not after['pending_orders'] and abs(after['summary'].get('cash',{}).get('reservedForOrders',0))<.005,
                'host':d.DEMO_BASE,'live_orders_enabled':False}
        m.atomic(self.root/'result.json',result)
        if not result['practice_account_clean'] or before and not result['cash_reconciled_within_5p']:raise d.DemoError('Practice cash or inventory reconciliation requires review')
        self.save('DONE' if filled(buy) else 'NO_FILL',result_file='result.json')
        return self.state

    def step(self,market_open,history,allow_entry=True,review=None,drawdown=0.):
        phase=self.state['phase']
        if phase=='NEEDS_REVIEW':
            # Reconcile a confirmed exit without replaying a broker write.
            sell=self.own_order('sell')
            if sell and sell['state']=='ACKNOWLEDGED' and not self.check_owned() and not self.pending():
                matches=self.historical(self.history(),sell['broker_id'])
                if any((v.get('order') or v).get('status')=='FILLED' for v in matches):
                    return self.exit_and_reconcile()
        if phase=='NEEDS_REVIEW' and self.state.get('exit_reason')=='SIGNAL_WEAKENED':
            # Resume only a proven cancelled protection order; never replay an uncertain write.
            stop=self.own_order('protective')
            cancel=self.own_order('cancel-protective')
            if stop and cancel and cancel['state']=='CANCEL_REQUESTED':
                pending=self.pending()
                matches=self.historical(self.history(),stop['broker_id'])
                states={(v.get('order') or v).get('status') for v in matches}
                position=self.check_owned()
                if not pending and states=={'CANCELLED'} and position and abs(float(position['quantity'])-self.plan['quantity'])<1e-8:
                    self.save('EXITING',recovery_reason='broker_confirmed_protective_cancellation')
                    phase='EXITING'
        if phase in FINAL:return self.state
        if phase in ('READY','BUYING','BUY_ACKNOWLEDGED','ATTACHING_STOP'):
            if not self.own_order('buy'):
                now=time.time();expires=self.plan.get('entry_expires_at',now+1)
                if not allow_entry or now>expires:
                    self.save('EXITING',exit_reason='ENTRY_EXPIRED_OR_DISABLED')
                    return self.exit_and_reconcile()
            if not market_open:return self.state
            return self.ensure_buy_and_protection()
        if phase=='EXITING':
            if market_open:return self.exit_and_reconcile()
            return self.state
        if phase!='PROTECTED':raise d.DemoError('Unknown practice lifecycle phase')
        position=self.check_owned()
        if not position:
            self.save('EXITING',exit_reason='STOP')
            return self.exit_and_reconcile()
        protective=self.own_order('protective')
        pending=self.pending()
        match=next((v for v in pending if protective and m.order_id(v)==protective['broker_id']),None)
        if not match:
            # A disappeared stop is never silently treated as protection.
            if not market_open:raise d.DemoError('Practice protection missing outside regular session')
            hist=self.history();states={(v.get('order') or v).get('status') for v in self.historical(hist,protective['broker_id'])} if protective else set()
            if not states or states & {'NEW','PARTIALLY_FILLED'}:raise d.DemoError('Protection outcome uncertain')
            self.save('EXITING',exit_reason='MISSING_PROTECTION')
            return self.exit_and_reconcile()
        if m.ticker(match)!=self.plan['ticker'] or abs(float(match.get('quantity',0))+self.plan['quantity'])>1e-8:raise d.DemoError('Broker protective order no longer matches position')
        if match.get('type')!='STOP' or not finite_positive(match.get('stopPrice')) or abs(match['stopPrice']-self.state['stop_price'])>.005:raise d.DemoError('Broker stop type or trigger changed')
        if abs(float(position['quantity'])-self.plan['quantity'])>1e-8:raise d.DemoError('Partial or changed position requires review')
        review=review or {}
        weak=self.state.get('weak_signal_count',0)
        session=review.get('session')
        if session and session!=self.state.get('last_review_session'):
            days=[r['day'] for r in history['data']['SPY']['rows']]
            last=self.state.get('last_review_session')
            if review.get('weak') is None:
                self.save(exit_signal_status='unavailable',exit_signal_session=session)
            else:
                consecutive=last in days and session in days and days.index(session)-days.index(last)==1
                weak=(weak+1 if consecutive else 1) if review['weak'] else 0
                self.save(last_review_session=session,weak_signal_count=weak,exit_signal_status='fresh',exit_signal_session=session)
        price=position.get('currentPrice')
        entry=position.get('averagePricePaid') or position.get('averagePrice') or self.state['reference_price']
        atr=review.get('atr_fraction') or self.plan.get('atr_fraction') or self.plan['stop_fraction']/2
        decision=adaptive.exit_decision(price,entry,self.state.get('high_water_price',entry),self.plan['stop_fraction'],atr,
                                      weak,review.get('news_avoid',False),drawdown,TUNING,previous_stop=self.state.get('software_stop_price'))
        self.save(last_position_quantity=position['quantity'],last_price=price,broker_held_stop_verified=True,
                  high_water_price=decision['high_water_price'],software_stop_price=decision['software_stop_price'],
                  trailing_active=decision['trailing_active'],last_exit_review=review,fixed_holding_period=False,
                  exit_signal_status='fresh' if review.get('weak') is not None else 'unavailable',exit_signal_session=review.get('session'))
        if market_open and decision['exit_reason']:
            self.save('EXITING',exit_reason=decision['exit_reason'])
            return self.exit_and_reconcile()
        return self.state


def public_quote(symbol,currency,max_age=1200):
    now=time.time();url='https://query1.finance.yahoo.com/v8/finance/chart/'+quote(symbol,safe='')+'?interval=1m&range=1d'
    with urlopen(Request(url,headers={'User-Agent':'Mozilla/5.0 212TrendTrader/1.0'}),timeout=15) as response:
        raw=response.read(2*1024*1024+1)
    if len(raw)>2*1024*1024:raise d.DemoError('Quote response too large')
    chart=(json.loads(raw).get('chart',{}).get('result') or [None])[0]
    if not chart:raise d.DemoError('No quote available')
    meta=chart['meta'];price=meta.get('regularMarketPrice');stamp=meta.get('regularMarketTime')
    if meta.get('symbol','').upper()!=symbol.upper() or meta.get('currency')!=currency or not finite_positive(price):raise d.DemoError('Quote identity mismatch')
    if not finite_positive(stamp) or not -30<=now-stamp<=max_age:raise d.DemoError('Quote is stale')
    return {'symbol':symbol,'price':price,'quote_at':stamp,'received_at':now,'source':'Yahoo chart metadata','currency':currency}


def size_plan(plan,record,account,drawdown,sizing_policy=None):
    market=public_quote(plan['symbol'],'USD');fx=public_quote('GBPUSD=X','USD')
    if not .5<fx['price']<3.:raise d.DemoError('FX reference outside validation range')
    if abs(market['price']/plan['reference_close']-1)>.2:raise d.DemoError('Large price discontinuity requires review')
    decision=next((r for r in record.get('decisions',[]) if r['symbol']==plan['symbol']),None)
    row=next(r for r in record['rows'] if r['symbol']==plan['symbol'])
    sized=adaptive.allocation(account['totalValue'],account.get('cash',{}).get('availableToTrade',0),market['price'],fx['price'],
                              plan['stop_fraction'],row['score'],[r['score'] for r in record['rows']],decision,drawdown,
                              TUNING if sizing_policy is None else sizing_policy)
    if not sized:return None
    path=events.AI/'runtime/broad-research/cache'/(hashlib.sha256(plan['ticker'].encode()).hexdigest()+'.json.gz')
    stock=json.loads(gzip.decompress(path.read_bytes()));atr=adaptive.atr_fraction(stock['rows'])
    plan.update(quantity=sized['quantity'],max_reference_notional_usd=sized['quantity']*market['price']*1.02,
                sizing=sized,price_quote=market,fx_quote=fx,atr_fraction=atr,policy_version=POLICY['version'])
    return plan


def held_signal_review(plan,history,selection):
    """Assess a held stock now, even when absent from the entry shortlist.

    Current assessments never backdate entries or change frozen signal records.
    """
    import ai_strategy_lab as lab
    import numpy as np
    import pickle
    output=Path(selection['baseline_directory'])
    pointer=json.loads((output.parent/'current-experiment.json').read_text())
    if pointer['directory']!=str(output) or pointer['model_sha256']!=selection['baseline_model']:
        raise ValueError('Held assessment model pointer mismatch')
    if digest(Path(lab.__file__))!=pointer['code_sha256']:
        raise ValueError('Held assessment source mismatch')
    cache=events.AI/'runtime/broad-research/cache'/(hashlib.sha256(plan['ticker'].encode()).hexdigest()+'.json.gz')
    stock=json.loads(gzip.decompress(cache.read_bytes()))
    if stock['rows'][-1]['day']!=history['latest_day']:
        raise ValueError('Held assessment requires current stock history')
    data=lab.load_data([{'ticker':plan['ticker'],'symbol':plan['symbol']}])
    if data['fresh']!=1 or data['days'][-1]!=history['latest_day'] or not np.isfinite(data['x'][0,-1]).all():
        raise ValueError('Held assessment features unavailable')
    raw=(output/'frozen-model.pkl').read_bytes()
    if hashlib.sha256(raw).hexdigest()!=selection['baseline_model']:
        raise ValueError('Held assessment model checksum mismatch')
    model=pickle.loads(raw);x=data['x'][0,-1];kind=pointer['config']['kind']
    if kind=='cash':score=0.
    elif kind=='momentum':score=float(x[3]-x[1])
    elif kind=='reversal':score=float(-x[1])
    else:score=float(model.predict(x.reshape(1,-1))[0])
    if not math.isfinite(score):raise ValueError('Nonfinite held assessment')
    eligible=bool(lab.entry_eligibility(data,pointer['config'])[0,-1])
    return {'weak':score<=0 or not eligible,'model_score':score,'holding_eligible':eligible,
            'signal_source':'current_held_stock_frozen_model','assessed_at':m.stamp()}


def review_position(plan,history):
    result={'session':history['latest_day'],'weak':None,'news_avoid':False,'atr_fraction':plan.get('atr_fraction')}
    path=events.AI/'runtime/broad-research/cache'/(hashlib.sha256(plan['ticker'].encode()).hexdigest()+'.json.gz')
    if path.exists():
        stock=json.loads(gzip.decompress(path.read_bytes()))
        if stock['rows'][-1]['day']==history['latest_day']:
            try:result['atr_fraction']=adaptive.atr_fraction(stock['rows'])
            except ValueError:pass
    selection=json.loads((events.AI/'runtime/llm-selection/experiment.json').read_text())
    source=Path(selection['baseline_directory'])/'forward'/('signals-'+history['latest_day']+'.json')
    if source.exists():
        raw=json.loads(source.read_text())
        if raw['model_sha256']==selection['baseline_model'] and raw.get('signal_day')==history['latest_day'] and m.parsed(raw['issued_at'])<=time.time():
            row=next((r for r in raw['rows'] if r['symbol']==plan['symbol']),None)
            if row:result['weak']=row['score']<=0;result['model_score']=row['score']
            else:
                market=history['data']['SPY']['rows']
                if len(market)>=200 and market[-1]['c']<sum(v['c'] for v in market[-200:])/200:result['weak']=True;result['market_risk_off']=True
    if result['weak'] is None:
        try:
            result.update(held_signal_review(plan,history,selection))
        except (OSError,ValueError,KeyError) as exc:
            result['signal_unavailable_reason']=type(exc).__name__
    result['signal_status']='fresh' if result['weak'] is not None else 'unavailable'
    import ai_news_selection as selection_module
    import ai_news_interpreter as interpreter
    config=interpreter.settings()
    analyses=selection_module.load_analyses(interpreter.ROOT/'interpretations.sqlite',time.time(),config.get('OPENAI_NEWS_MODEL',''),interpreter.PROMPT_VERSION)
    news=selection_module.adjust({'symbol':plan['symbol'],'score':0.},analyses)
    result['news_avoid']=news['action']=='avoid';result['news_evidence']=news['evidence']
    return result


def arm():
    ROOT.mkdir(parents=True,exist_ok=True)
    path=ROOT/'config.json'
    if path.exists():
        existing=json.loads(path.read_text())
        if existing.get('enabled') or existing.get('policy',{}).get('version')!='practice-v1' or (ROOT/'active.json').exists():
            raise d.DemoError('Only a paused empty V1 setup can be explicitly migrated')
    if not TUNING_PATH.exists():raise d.DemoError('Adaptive comparison report required before arming')
    report=json.loads(TUNING_PATH.read_text())
    for name in ('ai_adaptive_policy.py','ai_adaptive_review.py'):
        if report.get('source_hashes',{}).get(name)!=digest(events.BASE/name):raise d.DemoError('Adaptive comparison does not match source')
    proof=json.loads((d.ROOT/'market-hours-test/result.json').read_text())
    if not proof.get('buy_and_exit_fills_verified') or not proof.get('practice_account_clean'):raise d.DemoError('Completed clean practice fill test required')
    selection=events.AI/'runtime/llm-selection/experiment.json'
    config={'enabled':True,'host':d.DEMO_BASE,'account_id':str(proof['after_summary']['id']),
            'account_fingerprint':fingerprint(proof['after_summary']['id']),'currency':'GBP','policy':POLICY,
            'selection_experiment_sha256':digest(selection),'created_at':m.stamp(),
            'adaptive_policy_sha256':digest(TUNING_PATH),
            'source_hashes':{name:digest(events.BASE/name) for name in ('t212_ai_practice.py','t212_demo_execution.py','t212_demo_market_test.py','ai_adaptive_policy.py')},
            'live_orders_enabled':False}
    m.atomic(path,config);print('Practice-only strategy execution armed.')


def run():
    ROOT.mkdir(parents=True,exist_ok=True)
    with (ROOT/'worker.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return {'status':'another_worker_running'}
        cfg=json.loads((ROOT/'config.json').read_text());status={'updated_at':m.stamp(),'host':d.DEMO_BASE,'live_orders_enabled':False,'practice_execution_enabled':cfg['enabled']}
        if cfg.get('host')!=d.DEMO_BASE or cfg.get('policy')!=POLICY:raise d.DemoError('Practice policy changed')
        for name,value in cfg['source_hashes'].items():
            if digest(events.BASE/name)!=value:raise d.DemoError('Practice source changed; review required')
        if digest(TUNING_PATH)!=cfg['adaptive_policy_sha256']:raise d.DemoError('Adaptive policy changed')
        if digest(events.AI/'runtime/llm-selection/experiment.json')!=cfg['selection_experiment_sha256']:raise d.DemoError('Selection experiment changed')
        active_path=ROOT/'active.json';active=json.loads(active_path.read_text()) if active_path.exists() else None
        if not cfg['enabled'] and not active:
            status['status']='entries_disabled';m.atomic(ROOT/'status.json',status);return status
        credentials=d.load_demo_credentials()
        client=d.DemoClient(credentials['T212_DEMO_API_KEY'],credentials.get('T212_DEMO_API_SECRET',''),credentials['T212_DEMO_AUTH_MODE'],writes_enabled=True,expected_account_id=cfg['account_id'])
        account=client.verify()
        if account['currency']!=cfg['currency'] or fingerprint(account['id'])!=cfg['account_fingerprint']:raise d.DemoError('Practice account mismatch')
        history=json.loads((events.AI/'runtime/daily/history.json').read_text())
        instruments,exchanges=m.metadata(client,time.time())
        ledger_path=ROOT/'ledger.json';ledger=json.loads(ledger_path.read_text()) if ledger_path.exists() else {'used_sessions':[],'cooldowns':{},'cycles':[]}
        total=account.get('totalValue')
        if not finite_positive(total):raise d.DemoError('Invalid practice account equity')
        ledger['peak_equity_gbp']=max(ledger.get('peak_equity_gbp',total),total)
        drawdown=max(0.,1-total/ledger['peak_equity_gbp']);m.atomic(ledger_path,ledger)
        if not active:
            if not cfg['enabled']:return dict(status,status='entries_disabled')
            forward=events.AI/'runtime/llm-selection/forward';files=sorted(forward.glob('signals-*.json'))
            if not files:
                status['status']='waiting_for_first_frozen_selection';m.atomic(ROOT/'status.json',status);return status
            record_path=files[-1];record=json.loads(record_path.read_text())
            experiment=json.loads((events.AI/'runtime/llm-selection/experiment.json').read_text())
            if record['model_sha256']!=experiment['baseline_model']:raise d.DemoError('Frozen selection model mismatch')
            selected=candidate(record,instruments,exchanges,history,time.time(),ledger['cooldowns'])
            if not selected:
                status['status']='no_eligible_selection_or_entry_window';m.atomic(ROOT/'status.json',status);return status
            if selected['entry_session'] in ledger['used_sessions']:
                status['status']='session_entry_limit_reached';m.atomic(ROOT/'status.json',status);return status
            snapshot=client.snapshot()
            if snapshot['positions'] or snapshot['pending_orders']:raise d.DemoError('Unexpected broker inventory before strategy entry')
            selected=size_plan(selected,record,account,drawdown)
            if selected is None:
                status['status']='no_allocation_after_risk_checks';m.atomic(ROOT/'status.json',status);return status
            identity=hashlib.sha256((selected['entry_session']+selected['ticker']+digest(record_path)).encode()).hexdigest()[:20]
            cycle=ROOT/'cycles'/identity;cycle.mkdir(parents=True,exist_ok=True)
            selected['selection_file']=str(record_path);selected['selection_sha256']=digest(record_path)
            selected['selection_record']=record
            m.atomic(cycle/'plan.json',selected)
            # Persist active work before any order: journal recovery uses the same cycle.
            active={'cycle':identity};m.atomic(active_path,active)
            ledger['used_sessions'].append(selected['entry_session']);m.atomic(ledger_path,ledger)
        cycle=ROOT/'cycles'/active['cycle'];plan=json.loads((cycle/'plan.json').read_text())
        market=bool(session_open(trading_events(instruments,exchanges,plan['ticker'],plan['isin']),time.time()))
        runner=Runner(cycle,plan,client)
        try:
            state=runner.step(market,history,allow_entry=cfg['enabled'],review=review_position(plan,history),drawdown=drawdown)
        except Exception as exc:
            transient=not isinstance(exc,d.UncertainSubmission) and (isinstance(exc,TimeoutError) or isinstance(exc,URLError) and not isinstance(exc,HTTPError) or isinstance(exc,HTTPError) and exc.code in (408,429,500,502,503,504))
            runner.save(None if transient else 'NEEDS_REVIEW',error_type=type(exc).__name__,recoverable_read_failure=transient)
            state=runner.state
        finally:runner.close()
        status.update(status=state['phase'],cycle=active['cycle'],ticker=plan['ticker'],quantity=plan['quantity'],sizing=plan.get('sizing'),fixed_holding_period=False)
        if state['phase'] in ('DONE','NO_FILL'):
            result=json.loads((cycle/'result.json').read_text())
            if active['cycle'] not in ledger['cycles']:ledger['cycles'].append(active['cycle'])
            if result['exit_reason'].startswith('STOP'):ledger['cooldowns'][plan['symbol']]=result['exit_session']
            if plan['entry_session'] not in ledger['used_sessions']:ledger['used_sessions'].append(plan['entry_session'])
            m.atomic(ledger_path,ledger);active_path.unlink()
        m.atomic(ROOT/'status.json',status);print(json.dumps(status),flush=True);return status

if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser();parser.add_argument('--arm',action='store_true');args=parser.parse_args()
    try:
        if args.arm:arm()
        else:run()
    except Exception as exc:
        ROOT.mkdir(parents=True,exist_ok=True)
        status={'status':'worker_error','updated_at':m.stamp(),'error_type':type(exc).__name__,'http_status':getattr(exc,'code',None),'live_orders_enabled':False}
        m.atomic(ROOT/'status.json',status);print(json.dumps(status));raise SystemExit(1)
