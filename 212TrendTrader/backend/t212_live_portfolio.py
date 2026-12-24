"""Multi-position demo runner with shared capital and risk limits."""
from pathlib import Path
import copy
import fcntl
import gzip
import hashlib
import json
import math
import sqlite3
import statistics
import time
import t212_live_strategy as a
import t212_live_execution as d
import t212_live_market as m
import t212_account_control as control

ROOT=d.ROOT/'portfolio-live'
LIMITS={'max_positions':10,'max_weight':.35,'max_gross_weight':.90,
        'max_planned_stop_risk':.01,'cash_buffer':.10,'max_correlation':.75,
        'minimum_overlap':30,'max_entries_per_session':10}


def correlation(left,right):
    def returns(rows):
        return {v['day']:v['c']/u['c']-1 for u,v in zip(rows,rows[1:])
                if a.finite_positive(u.get('c')) and a.finite_positive(v.get('c'))}
    x,y=returns(left[-61:]),returns(right[-61:]);days=sorted(x.keys()&y.keys())
    if len(days)<LIMITS['minimum_overlap']:return None
    try:return statistics.correlation([x[k] for k in days],[y[k] for k in days])
    except statistics.StatisticsError:return None


def cached_rows(ticker):
    path=a.events.AI/'runtime/broad-research/cache'/(hashlib.sha256(ticker.encode()).hexdigest()+'.json.gz')
    return json.loads(gzip.decompress(path.read_bytes()))['rows']


def portfolio_sizing_policy():
    """Let model evidence use the portfolio risk budget, without trial multipliers."""
    policy=dict(a.TUNING)
    policy.update(base_risk_fraction=LIMITS['max_planned_stop_risk'],
                  maturity_multiplier=1.,max_weight=LIMITS['max_weight'],
                  cash_buffer=LIMITS['cash_buffer'])
    return policy


def allocate(plan,record,account,exposures,drawdown,rows_loader=cached_rows):
    """Reserve capital and stop-risk against all held or in-flight entries."""
    if len(exposures)>=LIMITS['max_positions'] or any(v['ticker']==plan['ticker'] for v in exposures):return None
    equity=account['totalValue'];cash=account['cash']['availableToTrade']
    if not a.finite_positive(equity) or not a.finite_positive(cash):return None
    gross=sum(v['value_gbp'] for v in exposures)
    risk=sum(v['value_gbp']*v['stop_fraction'] for v in exposures)
    room=min(cash-equity*LIMITS['cash_buffer'],equity*LIMITS['max_gross_weight']-gross,
             (equity*LIMITS['max_planned_stop_risk']-risk)/plan['stop_fraction'],equity*LIMITS['max_weight'])
    if room<=0:return None
    # Missing evidence does not count as diversification.
    for held in exposures:
        try:corr=correlation(rows_loader(plan['ticker']),rows_loader(held['ticker']))
        except (OSError,ValueError,KeyError):return None
        if corr is None or corr>=LIMITS['max_correlation']:return None
    sized=a.size_plan(copy.deepcopy(plan),record,account,drawdown,
                      sizing_policy=portfolio_sizing_policy())
    if not sized:return None
    requested=sized['sizing']['planned_allocation_gbp']
    amount=min(room,requested)
    from decimal import Decimal,ROUND_DOWN
    q=float((Decimal(str(amount*sized['fx_quote']['price']))/Decimal(str(sized['price_quote']['price']))).quantize(Decimal('.001'),rounding=ROUND_DOWN))
    amount=q*sized['price_quote']['price']/sized['fx_quote']['price']
    if amount<a.TUNING['minimum_allocation_gbp']:return None
    sized.update(quantity=q,max_reference_notional_usd=q*sized['price_quote']['price']*1.02)
    sized['sizing'].update(quantity=q,planned_allocation_gbp=amount,allocation_fraction=amount/equity,
                          planned_stop_risk_gbp=amount*plan['stop_fraction'],risk_fraction=amount*plan['stop_fraction']/equity)
    sized['sizing'].update(mode='model_signal_portfolio_v1',
                          requested_allocation_gbp=requested,
                          portfolio_room_gbp=room,
                          portfolio_limit_applied=room+1e-8<requested,
                          maturity_multiplier=1.,
                          base_risk_fraction=LIMITS['max_planned_stop_risk'])
    sized['portfolio_limits']=dict(LIMITS)
    return sized


class ScopedClient:
    """Per-symbol view; coordinator validates the entire account before writes."""
    def __init__(self,client,ticker):self.client=client;self.ticker=ticker
    def __getattr__(self,key):return getattr(self.client,key)
    def request(self,method,path,body=None):
        if method=='POST' and body.get('ticker')!=self.ticker:raise d.LiveError('Cross-symbol write')
        value=self.client.request(method,path,body)
        if method=='GET' and path in ('/equity/positions','/equity/orders'):
            return [r for r in value if m.ticker(r)==self.ticker]
        return value
    def snapshot(self):
        return {'summary':self.client.verify(),'positions':self.request('GET','/equity/positions'),
                'pending_orders':self.request('GET','/equity/orders')}


class Runner(a.Runner):
    def step(self,market_open,history,allow_entry=True,review=None,drawdown=0.):
        # A late broker fill can resolve a prior review state, even outside entry hours.
        # Unknown submissions remain blocked by portfolio ownership before this runs.
        if self.state['phase'] in ('NEEDS_REVIEW','EXITING') and self.own_order('buy') and not self.check_owned():
            self.save('EXITING')
            return self.exit_and_reconcile()
        return super().step(market_open,history,allow_entry,review,drawdown)

    def reconciliation_history(self):
        """Read back to this cycle's entry, bounded and deduplicated across pages."""
        buy=self.own_order('buy')
        path='/equity/history/orders?limit=50';seen_paths=set();rows=[];seen_fills={}
        for page in range(20):
            path=d.normalise_history_path(path)
            if path in seen_paths:raise d.LiveError('Repeated order-history cursor')
            seen_paths.add(path)
            if page:time.sleep(10.1)  # Historical orders permit six requests per minute.
            response=self.c.request('GET',path)
            if not isinstance(response,dict) or not isinstance(response.get('items'),list):
                raise d.LiveError('Invalid order-history response')
            for row in response['items']:
                fill=row.get('fill') or {}
                identity=fill.get('id')
                if identity is not None:
                    key=str(identity)
                    if key in seen_fills:
                        if seen_fills[key]!=row:raise d.LiveError('Conflicting broker fill identity')
                        continue
                    seen_fills[key]=row
                elif row in rows:continue
                rows.append(row)
            matches=self.historical(rows,buy['broker_id']) if buy and buy['broker_id'] else []
            quantity=sum(abs(v.get('fill',{}).get('quantity',0)) for v in matches if v.get('fill') and (v.get('order') or v).get('status')=='FILLED')
            next_path=response.get('nextPagePath')
            if not next_path or not buy or quantity+1e-8>=self.plan['quantity']:return rows
            path=next_path
        raise d.LiveError('Entry evidence exceeds bounded history scan')

    def external_exit_fills(self,history,buys,known):
        """Prove a complete externally closed position from this cycle's fills."""
        if not buys:return []
        try:
            entered=max(m.parsed(v['fill']['filledAt']) for v in buys)
            if any(v['fill'].get('id') is None for v in buys):raise ValueError('Missing entry fill identity')
        except (KeyError,TypeError,ValueError):raise d.LiveError('External exit needs dated entry fills') from None
        external=[]
        for row in history:
            order=row.get('order') or row;fill=row.get('fill') or {}
            if m.ticker(order)!=self.plan['ticker'] or m.order_id(order) in known or order.get('status')!='FILLED' or not fill:continue
            try:filled_at=m.parsed(fill['filledAt'])
            except (KeyError,TypeError,ValueError):raise d.LiveError('External fill timestamp missing') from None
            if filled_at<entered:continue
            quantity=order.get('quantity')
            if not isinstance(quantity,(int,float)) or not math.isfinite(quantity) or not quantity:
                raise d.LiveError('External order quantity missing')
            if quantity>0:raise d.LiveError('External purchase makes cycle ownership ambiguous')
            if fill.get('id') is None or not a.finite_positive(abs(fill.get('quantity',0))):
                raise d.LiveError('External sell fill evidence missing')
            external.append(row)
        return external

    def exit_and_reconcile(self):
        position=self.check_owned()
        for kind in ('protective','restored-protective'):
            order=self.own_order(kind)
            if order and any(m.order_id(v)==order['broker_id'] for v in self.pending()):
                cancelled=self.cancel_and_confirm(kind);position=self.position()
                if not cancelled and position:raise d.LiveError('Stop filled with residual position')
        if position:
            if self.pending():
                prior=self.own_order('sell')
                if not prior or any(m.order_id(v)!=prior['broker_id'] for v in self.pending()):raise d.LiveError('Unresolved order blocks exit')
            sell=self.submit_order('sell',-float(position['quantity']))
            if sell['state']=='REJECTED':
                price=position.get('currentPrice')
                if a.finite_positive(price) and not self.pending():
                    restored=self.submit_order('restored-protective',-float(position['quantity']),'stop',round(price*(1-self.plan['stop_fraction']),2))
                    self.save(restored_protective_order_id=restored.get('broker_id'))
                raise d.LiveError('Exit rejected; inspect restored protection')
            self.save('EXITING',sell_order_id=sell['broker_id'])
        if self.position() or self.pending():return self.state
        history=self.reconciliation_history();fills=[]
        for kind in ('buy','sell','protective','restored-protective'):
            order=self.own_order(kind)
            if order and order['broker_id']:
                for row in self.historical(history,order['broker_id']):
                    if (row.get('order') or row).get('status')=='FILLED':fills.append(row)
        buys=[v for v in fills if (v.get('order') or v).get('quantity',0)>0]
        sells=[v for v in fills if (v.get('order') or v).get('quantity',0)<0]
        external=[]
        if buys:
            bought=sum(abs(v['fill']['quantity']) for v in buys if v.get('fill'))
            sold=sum(abs(v['fill']['quantity']) for v in sells if v.get('fill'))
            # Only search outside the journal if owned exits do not explain the closure.
            if sold+1e-8<bought:
                known={v['broker_id'] for v in self.j.known_orders(self.c) if v['broker_id']}
                if abs(bought-self.plan['quantity'])>1e-8:
                    raise d.LiveError('External exit needs complete entry quantity')
                external=self.external_exit_fills(history,buys,known)
                fills.extend(external);sells.extend(external)
        if self.own_order('buy') and not buys and not self.state.get('buy_rejected'):
            raise d.LiveError('Entry fill evidence missing')
        if buys:
            bq=sum(abs(v['fill']['quantity']) for v in buys if v.get('fill'))
            sq=sum(abs(v['fill']['quantity']) for v in sells if v.get('fill'))
            if bq<=0 or abs(bq-sq)>1e-8:raise d.LiveError('Exit fill quantity not reconciled')
        if external:
            # Persist attribution only after exact share reconciliation; no extra sell.
            self.save('EXITING',exit_reason='MANUAL_SALE',
                      external_exit_order_ids=sorted({m.order_id(v.get('order') or v) for v in external}))
        net=0.
        for row in fills:
            fill=row.get('fill') or {};wallet=fill.get('walletImpact') or {}
            if wallet.get('currency')!='GBP' or not isinstance(wallet.get('netValue'),(int,float)) or not math.isfinite(wallet['netValue']):
                raise d.LiveError('Per-trade GBP settlement evidence missing')
            # Preserve broker net values and fee evidence separately for reconciliation.
            net+=abs(wallet['netValue'])*(-1 if row['order']['quantity']>0 else 1)
        result={'ticker':self.plan['ticker'],'symbol':self.plan['symbol'],'completed_at':m.stamp(),
                'exit_session':a.datetime.now(a.timezone.utc).date().isoformat(),'entry_session':self.plan['entry_session'],
                'exit_reason':self.state.get('exit_reason','STOP' if sells and not self.own_order('sell') else 'CLEANUP'),'filled_buy':bool(buys),'filled_exit':bool(sells),
                'order_net_value_delta_gbp':net,'broker_history':fills,
                'fee_evidence':[v.get('fill',{}).get('walletImpact',{}).get('taxes',[]) for v in fills],
                'external_exit_order_ids':self.state.get('external_exit_order_ids',[]),
                'manual_sale_reconciled':bool(external),
                'net_pnl_validated':False,'live_orders_enabled':True}
        m.atomic(self.root/'result.json',result);self.save('DONE' if buys else 'NO_FILL');return self.state


def ownership(snapshot,cycles,account_id):
    known={};orders=set()
    for cycle in cycles:
        plan=json.loads((cycle/'plan.json').read_text());ticker=plan['ticker']
        if ticker in known:raise d.LiveError('Duplicate active symbol')
        known[ticker]=plan
        path=cycle/'journal.sqlite'
        if path.exists():
            db=sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True)
            try:
                for account,state,broker_id in db.execute('select account,state,broker_id from intents'):
                    if str(account)!=str(account_id):raise d.LiveError('Journal account mismatch')
                    if state in ('UNKNOWN','SUBMITTING'):raise d.UncertainSubmission('Unresolved portfolio write')
                    if broker_id:orders.add(str(broker_id))
            finally:db.close()
    for pos in snapshot['positions']:
        plan=known.get(m.ticker(pos))
        if not plan or not a.finite_positive(pos['quantity']) or pos['quantity']>plan['quantity']+1e-8:raise d.LiveError('Unowned portfolio holding')
    if any(m.order_id(v) not in orders for v in snapshot['pending_orders']):raise d.LiveError('Unowned portfolio order')
    return known


def complete_cycle(ledger,identity,result,plan):
    """Release a reconciled slot and respect a manual sell with the existing cooldown."""
    if identity not in ledger['active']:return
    ledger['active'].remove(identity)
    if identity not in ledger['completed']:ledger['completed'].append(identity)
    if result['exit_reason'].startswith('STOP') or result['exit_reason']=='MANUAL_SALE':
        ledger['cooldowns'][plan['symbol']]=result['exit_session']


def legacy_clean():
    if (a.ROOT/'active.json').exists():return False
    ledger=json.loads((a.ROOT/'ledger.json').read_text())
    return bool(ledger.get('cycles')) and all(json.loads((a.ROOT/'cycles'/k/'state.json').read_text())['phase'] in ('DONE','NO_FILL') for k in ledger['cycles'])


def run():
    ROOT.mkdir(parents=True,exist_ok=True)
    with (ROOT/'worker.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return {'status':'busy'}
        cfg=json.loads((ROOT/'config.json').read_text())
        status={'updated_at':m.stamp(),'live_orders_enabled':True,'enabled':cfg['enabled'],'limits':LIMITS,
                'sizing_mode':'model_signal_portfolio_v1','sizing_policy':portfolio_sizing_policy(),
                'manual_sale_reconciliation_enabled':True}
        def finish(name,**kw):
            status.update(status=name,**kw);m.atomic(ROOT/'status.json',status);return status
        if not cfg['enabled']:return finish('staged_disabled')
        control.validate_live_config(cfg)
        if cfg['host']!=d.LIVE_BASE or cfg['limits']!=LIMITS:raise d.LiveError('Portfolio configuration mismatch')
        for name,value in cfg['source_hashes'].items():
            if a.digest(a.events.BASE/name)!=value:raise d.LiveError('Portfolio source changed')
        if a.digest(a.TUNING_PATH)!=cfg['adaptive_policy_sha256']:raise d.LiveError('Sizing policy changed')
        if a.digest(a.events.AI/'runtime/llm-selection/experiment.json')!=cfg['selection_experiment_sha256']:raise d.LiveError('Selection experiment changed')
        credentials=d.load_live_credentials()
        client=d.LiveClient(credentials['T212_LIVE_API_KEY'],credentials.get('T212_LIVE_API_SECRET',''),credentials['T212_LIVE_AUTH_MODE'],writes_enabled=True,expected_account_id=cfg['account_id'])
        account=client.verify()
        account=control.budget_account(account,cfg)
        if account['currency']!='GBP':raise d.LiveError('Account currency mismatch')
        ledger_path=ROOT/'ledger.json'
        ledger=json.loads(ledger_path.read_text()) if ledger_path.exists() else {'active':[],'completed':[],'entries':{},'cooldowns':{},'peak':account['totalValue']}
        funding=cfg.get('authorised_funding_gbp',cfg['initial_capital_gbp'])
        previous_funding=ledger.get('authorised_funding_gbp',cfg['initial_capital_gbp'])
        ledger['peak']=max(0.,ledger['peak']+funding-previous_funding)
        ledger['authorised_funding_gbp']=funding
        ledger['peak']=max(ledger['peak'],account['totalValue']);drawdown=max(0.,1-account['totalValue']/ledger['peak'])
        history=json.loads((a.events.AI/'runtime/daily/history.json').read_text());instruments,exchanges=m.metadata(client,time.time())
        paths=[ROOT/'cycles'/k for k in ledger['active']]
        ownership(client.snapshot(),paths,cfg['account_id'])
        blocked=False;missing_exit_signals=[]
        for identity in list(ledger['active']):
            cycle=ROOT/'cycles'/identity;plan=json.loads((cycle/'plan.json').read_text())
            runner=Runner(cycle,plan,ScopedClient(client,plan['ticker']))
            try:
                opened=bool(a.session_open(a.trading_events(instruments,exchanges,plan['ticker'],plan['isin']),time.time()))
                review=a.review_position(plan,history)
                state=runner.step(opened,history,allow_entry=control.entries_allowed('live'),review=review,drawdown=drawdown)
                if state['phase']=='PROTECTED' and review.get('weak') is None:missing_exit_signals.append(plan['ticker'])
            except Exception as exc:
                # Preserve phase on read failures; never replay uncertain submissions.
                if isinstance(exc,d.LiveError):runner.save('NEEDS_REVIEW',error_type=type(exc).__name__)
                blocked=True;continue
            finally:runner.close()
            if state['phase'] in ('DONE','NO_FILL'):
                result=json.loads((cycle/'result.json').read_text())
                complete_cycle(ledger,identity,result,plan)
                m.atomic(ledger_path,ledger)
            elif state['phase']!='PROTECTED':blocked=True
        if blocked:return finish('entries_blocked_pending_reconciliation',active=ledger['active'])
        if missing_exit_signals:return finish('degraded_exit_signals_unavailable',active=ledger['active'],missing_exit_signals=missing_exit_signals)
        if not control.entries_allowed('live'):return finish('managing_existing_positions',active=ledger['active'])
        files=sorted((a.events.AI/'runtime/llm-selection/forward').glob('signals-*.json'))
        if not files:return finish('waiting_for_selection',active=ledger['active'])
        source=files[-1];record=json.loads(source.read_text());experiment=json.loads((a.events.AI/'runtime/llm-selection/experiment.json').read_text())
        if record['model_sha256']!=experiment['baseline_model']:raise d.LiveError('Selection model mismatch')
        for row in sorted(record['rows'],key=lambda v:(-v['score'],v['symbol'])):
            if not control.entries_allowed('live') or len(ledger['active'])>=LIMITS['max_positions']:break
            subset=dict(record,rows=[row]);plan=a.candidate(subset,instruments,exchanges,history,time.time(),ledger['cooldowns'])
            if not plan:continue
            session=plan['entry_session'];used=ledger['entries'].get(session,[])
            if len(used)>=LIMITS['max_entries_per_session'] or plan['ticker'] in used:continue
            paths=[ROOT/'cycles'/k for k in ledger['active']];snap=client.snapshot();snap['summary']=control.budget_account(snap['summary'],cfg);known=ownership(snap,paths,cfg['account_id'])
            exposures=[]
            for ticker,held in known.items():
                pos=next((v for v in snap['positions'] if m.ticker(v)==ticker),None)
                value=max(held['sizing']['planned_allocation_gbp'],(pos or {}).get('walletImpact',{}).get('currentValue',0))
                exposures.append({'ticker':ticker,'value_gbp':value,'stop_fraction':held['stop_fraction']})
            plan=allocate(plan,record,snap['summary'],exposures,drawdown)
            if not plan:continue
            identity=hashlib.sha256((session+plan['ticker']+a.digest(source)).encode()).hexdigest()[:20]
            cycle=ROOT/'cycles'/identity
            if cycle.exists():continue
            plan.update(selection_file=str(source),selection_sha256=a.digest(source))
            m.atomic(cycle/'plan.json',plan);ledger['active'].append(identity);ledger['entries'].setdefault(session,[]).append(plan['ticker']);m.atomic(ledger_path,ledger)
            # Persist reservation first. Next invocation enters it under the same journal.
            break
        m.atomic(ledger_path,ledger)
        return finish('running',active=ledger['active'],completed=len(ledger['completed']))

if __name__=='__main__':
    try:print(json.dumps(run()))
    except Exception as exc:
        m.atomic(ROOT/'status.json',{'status':'worker_error','error_type':type(exc).__name__,'updated_at':m.stamp(),'live_orders_enabled':True})
        raise
