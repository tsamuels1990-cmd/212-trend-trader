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
import t212_live_execution as d
import t212_live_market as m

ROOT=d.ROOT/'ai-live'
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
        except d.LiveError:continue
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
                    exit_policy='adaptive_trailing_and_signal',entry_expires_at=opening+POLICY['entry_window_seconds'],host=d.LIVE_BASE,live_orders_enabled=True)
    return None


class Runner(m.Runner):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        amount=self.plan['quantity']
        if not finite_positive(amount) or amount>POLICY['max_quantity']:raise d.LiveError('Invalid planned share quantity')
        self.j.max_quantity=amount

    def check_owned(self):
        known={v['broker_id'] for v in self.j.known_orders(self.c) if v['broker_id']}
        if any(m.order_id(v) not in known for v in self.pending()):raise d.LiveError('Unexpected order in isolated practice account')
        pos=self.position()
        if pos and (not finite_positive(pos['quantity']) or pos['quantity']>self.plan['quantity']+1e-8):raise d.LiveError('Unexpected practice holding quantity')
        return pos

    def exit_and_reconcile(self):
        position=self.check_owned()
        protective=self.own_order('protective')
        if protective and any(m.order_id(v)==protective['broker_id'] for v in self.pending()):
            cancelled=self.cancel_and_confirm('protective')
            position=self.position()
            if not cancelled and position:raise d.LiveError('Protective fill and remaining position require review')
        if position:
            # Do not compete with another pending order, including an earlier market exit.
            prior=self.own_order('sell')
            if self.pending() and not prior:raise d.LiveError('Pending order blocks exit')
            amount=abs(float(json.loads(prior['body'])['quantity'])) if prior else float(position['quantity'])
            sell=self.submit_order('sell',-amount)
            if sell['state']=='REJECTED':
                remaining=self.position()
                if remaining and not self.pending():
                    price=remaining.get('currentPrice') or remaining.get('averagePricePaid') or remaining.get('averagePrice')
                    if finite_positive(price):
                        restored=self.submit_order('restored-protective',-float(remaining['quantity']),'stop',round(price*(1-self.plan['stop_fraction']),2))
                        self.save(restored_protective_order_id=restored.get('broker_id'))
                raise d.LiveError('Exit rejected; inspect restored practice protection')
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
        if filled(buy) and not (filled(sell) or filled(stop)):raise d.LiveError('Broker exit history not reconciled')
        after=self.c.snapshot();before=self.state.get('before_summary',{})
        cash_delta=after['summary'].get('cash',{}).get('availableToTrade',0)-before.get('cash',{}).get('availableToTrade',0)
        pnl_delta=after['summary'].get('investments',{}).get('realizedProfitLoss',0)-before.get('investments',{}).get('realizedProfitLoss',0)
        fees=0.;seen=set()
        for row in selected:
            fill=row.get('fill') or {}
            if not fill:continue
            identity=fill.get('id')
            if identity is None:raise d.LiveError('Missing settlement fill identity')
            if identity in seen:continue
            seen.add(identity)
            for fee in (fill.get('walletImpact') or {}).get('taxes',[]):
                value=fee.get('quantity')
                if fee.get('currency')!='GBP' or not isinstance(value,(int,float)) or not math.isfinite(value):
                    raise d.LiveError('Unverified settlement fee')
                fees+=value
        expected_cash_delta=pnl_delta+fees
        result={'completed_at':m.stamp(),'ticker':self.plan['ticker'],'symbol':self.plan['symbol'],
                'entry_session':self.plan['entry_session'],'exit_session':datetime.now(timezone.utc).date().isoformat(),
                'exit_reason':self.state.get('exit_reason','STOP' if filled(stop) else 'CLEANUP'),
                'filled_buy':filled(buy),'filled_exit':filled(sell) or filled(stop),'broker_history':selected,
                'cash_delta_gbp':cash_delta,'realized_pnl_delta_gbp':pnl_delta,'settlement_fees_gbp':fees,'expected_cash_delta_gbp':expected_cash_delta,'cash_reconciled_within_5p':abs(cash_delta-expected_cash_delta)<=.05,
                'practice_account_clean':not after['positions'] and not after['pending_orders'] and abs(after['summary'].get('cash',{}).get('reservedForOrders',0))<.005,
                'host':d.LIVE_BASE,'live_orders_enabled':True}
        m.atomic(self.root/'result.json',result)
        if not result['practice_account_clean'] or before and not result['cash_reconciled_within_5p']:raise d.LiveError('Practice cash or inventory reconciliation requires review')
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
        if phase!='PROTECTED':raise d.LiveError('Unknown practice lifecycle phase')
        position=self.check_owned()
        if not position:
            self.save('EXITING',exit_reason='STOP')
            return self.exit_and_reconcile()
        protective=self.own_order('protective')
        pending=self.pending()
        match=next((v for v in pending if protective and m.order_id(v)==protective['broker_id']),None)
        if not match:
            # A disappeared stop is never silently treated as protection.
            if not market_open:raise d.LiveError('Practice protection missing outside regular session')
            hist=self.history();states={(v.get('order') or v).get('status') for v in self.historical(hist,protective['broker_id'])} if protective else set()
            if not states or states & {'NEW','PARTIALLY_FILLED'}:raise d.LiveError('Protection outcome uncertain')
            self.save('EXITING',exit_reason='MISSING_PROTECTION')
            return self.exit_and_reconcile()
        if m.ticker(match)!=self.plan['ticker'] or abs(float(match.get('quantity',0))+self.plan['quantity'])>1e-8:raise d.LiveError('Broker protective order no longer matches position')
        if match.get('type')!='STOP' or not finite_positive(match.get('stopPrice')) or abs(match['stopPrice']-self.state['stop_price'])>.005:raise d.LiveError('Broker stop type or trigger changed')
        if abs(float(position['quantity'])-self.plan['quantity'])>1e-8:raise d.LiveError('Partial or changed position requires review')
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
    if len(raw)>2*1024*1024:raise d.LiveError('Quote response too large')
    chart=(json.loads(raw).get('chart',{}).get('result') or [None])[0]
    if not chart:raise d.LiveError('No quote available')
    meta=chart['meta'];price=meta.get('regularMarketPrice');stamp=meta.get('regularMarketTime')
    if meta.get('symbol','').upper()!=symbol.upper() or meta.get('currency')!=currency or not finite_positive(price):raise d.LiveError('Quote identity mismatch')
    if not finite_positive(stamp) or not -30<=now-stamp<=max_age:raise d.LiveError('Quote is stale')
    return {'symbol':symbol,'price':price,'quote_at':stamp,'received_at':now,'source':'Yahoo chart metadata','currency':currency}


def size_plan(plan,record,account,drawdown,sizing_policy=None):
    market=public_quote(plan['symbol'],'USD');fx=public_quote('GBPUSD=X','USD')
    if not .5<fx['price']<3.:raise d.LiveError('FX reference outside validation range')
    if abs(market['price']/plan['reference_close']-1)>.2:raise d.LiveError('Large price discontinuity requires review')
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
