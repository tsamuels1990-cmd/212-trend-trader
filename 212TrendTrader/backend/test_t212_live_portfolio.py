import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import t212_live_portfolio as p
import t212_live_execution as d

def client(broker):
    result=d.LiveClient('fake','fake',writes_enabled=True,expected_account_id=123,transport=broker,pace_seconds=0)
    result.verify();return result


class Broker:
    def __init__(self):self.orders={};self.positions={};self.posts=[];self.cash=1000.;self.delay=False
    def __call__(self,method,path,body):
        if path=='/equity/account/summary':return {'id':123,'currency':'GBP','cash':{'availableToTrade':self.cash},'totalValue':1000.}
        if path=='/equity/positions':return [{'instrument':{'ticker':k},'quantity':q,'currentPrice':100.,'averagePricePaid':100.} for k,q in self.positions.items() if q]
        if path=='/equity/orders':return [v for v in self.orders.values() if v['status']=='NEW']
        if path.startswith('/equity/history/orders'):
            return {'items':[{'order':v,'fill':{'quantity':abs(v['quantity']),'walletImpact':{'currency':'GBP','netValue':abs(v['quantity'])*100}} if v['status']=='FILLED' else None} for v in self.orders.values()]}
        if method=='DELETE':self.orders[int(path.rsplit('/',1)[1])]['status']='CANCELLED';return {}
        if method=='POST':
            self.posts.append(copy.deepcopy(body));i=len(self.orders)+1;stop=path.endswith('/stop')
            v=dict(body,id=i,status='NEW' if stop else 'FILLED',type='STOP' if stop else 'MARKET');self.orders[i]=v
            if not stop:self.positions[body['ticker']]=self.positions.get(body['ticker'],0)+body['quantity'];self.cash-=body['quantity']*100
            return v
        raise AssertionError((method,path))

class PortfolioTests(unittest.TestCase):
    def setUp(self):self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.b=Broker();self.c=client(self.b);self.history={'data':{'SPY':{'rows':[]}}}
    def tearDown(self):self.tmp.cleanup()
    def plan(self,ticker):return {'ticker':ticker,'symbol':ticker,'isin':'US0378331005','quantity':.1,'stop_fraction':.04,'max_reference_notional_usd':20.,'entry_session':'2026-12-09','host':d.LIVE_BASE}
    def runner(self,ticker):return p.Runner(self.root/ticker,self.plan(ticker),p.ScopedClient(self.c,ticker))
    def test_two_positions_independent_exit_and_restart(self):
        r=self.runner('A');self.assertEqual(r.step(True,self.history)['phase'],'PROTECTED');r.close()
        s=self.runner('B');self.assertEqual(s.step(True,self.history)['phase'],'PROTECTED');s.close()
        r=self.runner('A');self.assertEqual(r.step(True,self.history)['phase'],'PROTECTED');r.save('EXITING',exit_reason='SIGNAL_WEAKENED')
        self.assertEqual(r.step(True,self.history)['phase'],'DONE');r.close()
        self.assertEqual(self.b.positions['A'],0);self.assertEqual(self.b.positions['B'],.1)
        self.assertTrue(any(v['ticker']=='B' and v['type']=='STOP' and v['status']=='NEW' for v in self.b.orders.values()))
        r=self.runner('A');self.assertEqual(r.step(True,self.history)['phase'],'DONE');r.close();self.assertEqual(len(self.b.posts),5)
    def test_disabled_runner_never_loads_credentials(self):
        p.m.atomic(self.root/'config.json',{'enabled':False})
        with patch.object(p,'ROOT',self.root),patch.object(p.d,'load_live_credentials') as credentials:
            self.assertEqual(p.run()['status'],'staged_disabled');credentials.assert_not_called()
    def test_uncertain_write_blocks_entire_portfolio(self):
        cycle=self.root/'A';p.m.atomic(cycle/'plan.json',self.plan('A'))
        journal=d.Journal(cycle/'journal.sqlite')
        journal.db.execute("INSERT INTO intents VALUES(?,?,?,?,?,?,?,?,?)",('test','123','POST','/equity/orders/market','{}','UNKNOWN',None,None,0));journal.db.commit();journal.close()
        with self.assertRaises(d.UncertainSubmission):p.ownership({'positions':[],'pending_orders':[]},[cycle],123)
    def test_unknown_inventory_blocks_coordinator(self):
        with self.assertRaises(d.LiveError):p.ownership({'positions':[{'ticker':'OTHER','quantity':1}],'pending_orders':[]},[],123)
    def test_unknown_order_blocks_coordinator(self):
        with self.assertRaises(d.LiveError):p.ownership({'positions':[],'pending_orders':[{'id':99}]},[],123)
    def test_cross_symbol_post_rejected(self):
        with self.assertRaises(d.LiveError):p.ScopedClient(self.c,'A').request('POST','/equity/orders/market',{'ticker':'B','quantity':1})
    def test_stop_fill_does_not_sell_again(self):
        r=self.runner('A');r.step(True,self.history);self.b.positions['A']=0;self.b.orders[2]['status']='FILLED'
        self.assertEqual(r.step(True,self.history)['phase'],'DONE');self.assertEqual(len(self.b.posts),2);r.close()
    def test_cancel_recovery_preserves_other_stock(self):
        r=self.runner('A');r.step(True,self.history);s=self.runner('B');s.step(True,self.history);s.close()
        r.cancel_and_confirm('protective');r.save('NEEDS_REVIEW',exit_reason='SIGNAL_WEAKENED')
        self.assertEqual(r.step(False,self.history)['phase'],'EXITING');self.assertEqual(r.step(True,self.history)['phase'],'DONE');r.close();self.assertEqual(self.b.positions['B'],.1)
    def test_incomplete_fill_evidence_blocks_completion(self):
        r=self.runner('A');r.step(True,self.history);self.b.positions['A']=0;self.b.orders[2]['status']='FILLED';self.b.orders[2]['quantity']=-.05
        with self.assertRaises(d.LiveError):r.step(True,self.history)
        r.close()

class SizingTests(unittest.TestCase):
    def setUp(self):
        self.plan={'ticker':'A','stop_fraction':.04};self.account={'totalValue':1000.,'cash':{'availableToTrade':1000.}}
        self.sized=dict(self.plan,quantity=10.,sizing={'planned_allocation_gbp':900.},price_quote={'price':100.},fx_quote={'price':1.})
    def allocate(self,exposures,account=None,loader=None):
        with patch.object(p.a,'size_plan',return_value=copy.deepcopy(self.sized)):
            return p.allocate(self.plan,{},account or self.account,exposures,0,rows_loader=loader or (lambda k:[]))
    def test_combined_stop_risk_caps_size(self):
        result=self.allocate([]);self.assertLessEqual(result['sizing']['planned_stop_risk_gbp'],10.)
    def test_cash_buffer(self):
        result=self.allocate([],{'totalValue':1000.,'cash':{'availableToTrade':110.}});self.assertLessEqual(result['sizing']['planned_allocation_gbp'],10.)
    def test_no_slots_no_allocation(self):
        self.assertIsNone(self.allocate([{'ticker':str(k)} for k in range(p.LIMITS['max_positions'])]))
    def test_fourth_position_allowed_with_cash_and_risk_room(self):
        exposures=[{'ticker':k,'value_gbp':10.,'stop_fraction':.04} for k in ['B','C','D']]
        with patch.object(p,'correlation',return_value=.1):
            result=self.allocate(exposures)
        self.assertIsNotNone(result)
        self.assertLessEqual(result['sizing']['planned_stop_risk_gbp']+1.2,10.)
    def test_fourth_position_blocked_when_risk_budget_full(self):
        exposures=[{'ticker':k,'value_gbp':100.,'stop_fraction':.04} for k in ['B','C','D']]
        self.assertIsNone(self.allocate(exposures))
    def test_no_duplicate_symbol(self):self.assertIsNone(self.allocate([{'ticker':'A'}]))
    def test_unknown_correlation_blocks(self):self.assertIsNone(self.allocate([{'ticker':'B','value_gbp':10.,'stop_fraction':.04}]))
    def test_high_correlation_blocks(self):
        with patch.object(p,'correlation',return_value=.95):self.assertIsNone(self.allocate([{'ticker':'B','value_gbp':10.,'stop_fraction':.04}]))
    def test_existing_risk_consumes_budget(self):
        with patch.object(p,'correlation',return_value=.1):
            result=self.allocate([{'ticker':'B','value_gbp':200.,'stop_fraction':.04}]);self.assertLessEqual(result['sizing']['planned_stop_risk_gbp'],2.)
    def test_three_allocations_share_cash_and_risk(self):
        exposures=[];account=copy.deepcopy(self.account)
        with patch.object(p,'correlation',return_value=.1):
            for i in range(3):
                self.plan['ticker']=str(i);self.sized['ticker']=str(i);self.sized['sizing']['planned_allocation_gbp']=50.
                result=self.allocate(exposures,account);self.assertIsNotNone(result)
                amount=result['sizing']['planned_allocation_gbp'];account['cash']['availableToTrade']-=amount
                exposures.append({'ticker':str(i),'value_gbp':amount,'stop_fraction':.04})
        self.assertLessEqual(sum(v['value_gbp']*v['stop_fraction'] for v in exposures),10.)

class ModelSizingTests(unittest.TestCase):
    def size(self,score=1.,decision=None,stop=.05,drawdown=0.,exposures=None):
        account={'totalValue':10000.,'cash':{'availableToTrade':10000.}}
        plan={'ticker':'A','symbol':'A','stop_fraction':stop}
        record={'rows':[{'symbol':'A','score':score},{'symbol':'B','score':1.}],
                'decisions':[]}
        def quote_plan(plan,record,account,drawdown,sizing_policy=None):
            result=p.a.adaptive.allocation(account['totalValue'],account['cash']['availableToTrade'],
                100.,1.25,stop,score,[r['score'] for r in record['rows']],decision,drawdown,sizing_policy)
            if result is None:return None
            return dict(plan,sizing=result,price_quote={'price':100.},fx_quote={'price':1.25})
        with patch.object(p.a,'size_plan',side_effect=quote_plan),patch.object(p,'correlation',return_value=.1):
            return p.allocate(plan,record,account,exposures or [],drawdown,rows_loader=lambda ticker:[])
    def test_larger_evidence_based_size_with_same_aggregate_risk_limit(self):
        result=self.size()
        self.assertGreater(result['sizing']['planned_allocation_gbp'],100.)
        self.assertLessEqual(result['sizing']['planned_stop_risk_gbp'],100.)
        self.assertEqual(result['sizing']['mode'],'model_signal_portfolio_v1')
    def test_stronger_model_signal_receives_more_capital(self):
        self.assertGreater(self.size(1.)['quantity'],self.size(.1)['quantity'])
    def test_news_and_drawdown_reduce_allocation(self):
        neutral=self.size(decision={'coverage':'analysed','action':'neutral'})['quantity']
        self.assertLess(self.size(decision={'coverage':'analysed','action':'demote'})['quantity'],neutral)
        self.assertLess(self.size(drawdown=.05)['quantity'],self.size()['quantity'])
    def test_wider_stop_gets_less_capital(self):
        self.assertLess(self.size(stop=.08)['quantity'],self.size(stop=.02)['quantity'])
    def test_existing_exposure_still_caps_total_risk(self):
        held=[{'ticker':'B','value_gbp':1500.,'stop_fraction':.05}]
        result=self.size(exposures=held)
        self.assertLessEqual(result['sizing']['planned_stop_risk_gbp']+75.,100.)
    def test_avoid_and_drawdown_circuit_breaker_block_entry(self):
        self.assertIsNone(self.size(decision={'coverage':'analysed','action':'avoid'}))
        self.assertIsNone(self.size(drawdown=.10))
    def test_legacy_policy_and_limits_unchanged(self):
        original=copy.deepcopy(p.a.TUNING)
        policy=p.portfolio_sizing_policy()
        self.assertEqual(p.a.TUNING,original)
        self.assertEqual(policy['maturity_multiplier'],1.)
        self.assertEqual(policy['base_risk_fraction'],p.LIMITS['max_planned_stop_risk'])
        self.assertEqual(p.LIMITS['max_planned_stop_risk'],.01)


class ManualBroker(Broker):
    def __init__(self):
        super().__init__();self.history_override=None;self.deletes=[]
    def __call__(self,method,path,body):
        if method=='DELETE':self.deletes.append(int(path.rsplit('/',1)[1]))
        if path.startswith('/equity/history/orders'):
            if self.history_override is not None:return {'items':copy.deepcopy(self.history_override)}
            response=super().__call__(method,path,body)
            for row in response['items']:
                order=row['order'];fill=row.get('fill')
                if fill:
                    fill.update(id=1000+order['id'],filledAt=order.get('filledAt','2026-12-22T15:00:00Z'))
            return response
        return super().__call__(method,path,body)
    def manual_sell(self,ticker,quantity=None,when='2026-12-22T16:00:00Z'):
        quantity=self.positions[ticker] if quantity is None else quantity
        identity=len(self.orders)+1
        self.orders[identity]={'id':identity,'ticker':ticker,'quantity':-quantity,'status':'FILLED',
                               'type':'MARKET','filledAt':when,'initiatedFrom':'MOBILE'}
        self.positions[ticker]-=quantity;self.cash+=quantity*100
        if abs(self.positions[ticker])<1e-8:self.positions[ticker]=0.
        return identity

class ManualSaleTests(unittest.TestCase):
    tearDown=PortfolioTests.tearDown
    plan=PortfolioTests.plan
    runner=PortfolioTests.runner
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.b=ManualBroker();self.c=client(self.b);self.history={'data':{'SPY':{'rows':[]}}}
    def opened(self):
        r=self.runner('A');self.assertEqual(r.step(True,self.history)['phase'],'PROTECTED');return r
    def test_full_manual_sale_cancels_orphan_stop_without_another_sell(self):
        r=self.opened();external=self.b.manual_sell('A')
        self.assertEqual(r.step(False,self.history)['phase'],'DONE')
        result=json.loads((self.root/'A/result.json').read_text())
        self.assertEqual(result['exit_reason'],'MANUAL_SALE')
        self.assertEqual(result['external_exit_order_ids'],[str(external)])
        self.assertTrue(result['manual_sale_reconciled'])
        self.assertIn(2,self.b.deletes);self.assertEqual(len(self.b.posts),2);r.close()
    def test_other_holding_and_stop_untouched(self):
        r=self.opened();s=self.runner('B');s.step(True,self.history);s.close()
        self.b.manual_sell('A');self.assertEqual(r.step(True,self.history)['phase'],'DONE')
        self.assertEqual(self.b.positions['B'],.1)
        self.assertEqual(self.b.orders[4]['status'],'NEW');r.close()
    def test_missing_history_waits_then_recovers_outside_market_hours(self):
        r=self.opened();self.b.manual_sell('A');r.cancel_and_confirm('protective')
        self.b.history_override=self.b('GET','/equity/history/orders?limit=50',None)['items'][:2]
        with self.assertRaises(d.LiveError):r.step(False,self.history)
        r.save('NEEDS_REVIEW');r.close();self.b.history_override=None
        r=self.runner('A');self.assertEqual(r.step(False,self.history)['phase'],'DONE')
        self.assertEqual(len(self.b.posts),2);r.close()
    def test_restart_does_not_duplicate_orders_or_result(self):
        r=self.opened();self.b.manual_sell('A');r.step(False,self.history);r.close()
        old=(self.root/'A/result.json').read_bytes();r=self.runner('A')
        self.assertEqual(r.step(True,self.history)['phase'],'DONE')
        self.assertEqual((self.root/'A/result.json').read_bytes(),old)
        self.assertEqual(len(self.b.posts),2);self.assertEqual(self.b.deletes,[2]);r.close()
    def test_partial_manual_sale_does_not_force_sale_of_remainder(self):
        r=self.opened();self.b.manual_sell('A',.04)
        with self.assertRaises(d.LiveError):r.step(True,self.history)
        self.assertAlmostEqual(self.b.positions['A'],.06)
        self.assertEqual(len(self.b.posts),2);self.assertNotIn(2,self.b.deletes);r.close()
    def test_several_manual_fills_can_close_entire_position(self):
        r=self.opened();self.b.manual_sell('A',.04);self.b.manual_sell('A',.06)
        self.assertEqual(r.step(False,self.history)['phase'],'DONE');r.close()
    def test_old_sales_not_attributed_to_current_cycle(self):
        r=self.opened();self.b.manual_sell('A',when='2026-12-21T16:00:00Z')
        with self.assertRaises(d.LiveError):r.step(False,self.history)
        self.assertFalse((self.root/'A/result.json').exists());r.close()
    def test_quantity_mismatch_does_not_free_slot(self):
        r=self.opened();external=self.b.manual_sell('A')
        self.b.orders[external]['quantity']=-.05
        with self.assertRaises(d.LiveError):r.step(False,self.history)
        self.assertFalse((self.root/'A/result.json').exists());r.close()
    def test_missing_fill_date_requires_review(self):
        r=self.opened();self.b.manual_sell('A',when='bad-date')
        with self.assertRaises(d.LiveError):r.step(False,self.history)
        r.close()
    def test_external_buy_after_entry_is_ambiguous(self):
        r=self.opened();self.b.manual_sell('A')
        self.b.orders[4]={'id':4,'ticker':'A','quantity':.03,'status':'FILLED','type':'MARKET','filledAt':'2026-12-22T15:30:00Z'}
        with self.assertRaises(d.LiveError):r.step(False,self.history)
        r.close()
    def test_manual_exit_releases_slot_and_cools_down_same_stock(self):
        ledger={'active':[str(i) for i in range(10)],'completed':[],'cooldowns':{}}
        result={'exit_reason':'MANUAL_SALE','exit_session':'2026-12-22'}
        p.complete_cycle(ledger,'0',result,{'symbol':'A'})
        p.complete_cycle(ledger,'0',result,{'symbol':'A'})
        self.assertEqual(len(ledger['active']),9);self.assertEqual(ledger['completed'],['0'])
        self.assertEqual(ledger['cooldowns'],{'A':'2026-12-22'})
    def test_page_overlap_deduplicates_real_fill_ids(self):
        r=self.opened();self.b.manual_sell('A');r.cancel_and_confirm('protective')
        rows=self.b('GET','/equity/history/orders?limit=50',None)['items']
        self.b.history_override=rows+[copy.deepcopy(rows[-1])]
        self.assertEqual(r.step(False,self.history)['phase'],'DONE');r.close()
    def test_conflicting_fill_id_is_rejected(self):
        r=self.opened();self.b.manual_sell('A');r.cancel_and_confirm('protective')
        rows=self.b('GET','/equity/history/orders?limit=50',None)['items']
        conflict=copy.deepcopy(rows[-1]);conflict['fill']['quantity']=.05
        self.b.history_override=rows+[conflict]
        with self.assertRaises(d.LiveError):r.step(False,self.history)
        r.close()
    def test_history_pagination_finds_entry_on_later_page(self):
        r=self.opened();self.b.manual_sell('A');r.cancel_and_confirm('protective')
        rows=self.b('GET','/equity/history/orders?limit=50',None)['items']
        responses=[{'items':rows[2:],'nextPagePath':'/api/v0/equity/history/orders?cursor=123&limit=50'},
                   {'items':rows[:2],'nextPagePath':None}]
        with patch.object(r.c,'request',side_effect=lambda *args:responses.pop(0)),patch.object(p.time,'sleep'):
            history=r.reconciliation_history()
        self.assertEqual(len(history),3);self.assertFalse(responses);r.close()
    def test_external_page_url_is_rejected(self):
        with self.assertRaises(d.LiveError):d.normalise_history_path('https://example.com/equity/history/orders?limit=50')
        with self.assertRaises(d.LiveError):d.normalise_history_path('/equity/orders/market?limit=50')
        with self.assertRaises(d.LiveError):d.normalise_history_path('/equity/history/orders?limit=50&limit=1')
    def test_new_pagination_path_stays_read_only(self):
        with self.assertRaises(d.LiveError):self.c.request('POST','/equity/history/orders?cursor=123&limit=50',{})
    def test_wrong_settlement_currency_does_not_complete(self):
        r=self.opened();self.b.manual_sell('A');r.cancel_and_confirm('protective')
        rows=self.b('GET','/equity/history/orders?limit=50',None)['items']
        rows[-1]['fill']['walletImpact']['currency']='USD';self.b.history_override=rows
        with self.assertRaises(d.LiveError):r.step(False,self.history)
        self.assertFalse((self.root/'A/result.json').exists());r.close()


    @patch.object(p.control,'validate_live_config',new=lambda cfg:None)
    @patch.object(p.control,'budget_account',new=lambda account,cfg:account)
    @patch.object(p.control,'entries_allowed',new=lambda mode:True)
    def test_coordinator_reconciles_manual_sale_and_reserves_another_stock(self):
        from contextlib import ExitStack
        root=self.root/'portfolio';ai=self.root/'ai';legacy=self.root/'legacy'
        p.m.atomic(legacy/'config.json',{'enabled':False})
        p.m.atomic(root/'config.json',{'enabled':True,'initial_capital_gbp':100.,'host':d.LIVE_BASE,'limits':p.LIMITS,
            'account_id':123,'source_hashes':{},'adaptive_policy_sha256':'hash',
            'selection_experiment_sha256':'hash'})
        for ticker in ('A','B'):
            plan=self.plan(ticker);plan['sizing']={'planned_allocation_gbp':10.}
            r=p.Runner(root/'cycles'/ticker,plan,p.ScopedClient(self.c,ticker))
            self.assertEqual(r.step(True,self.history)['phase'],'PROTECTED');r.close()
            p.m.atomic(root/'cycles'/ticker/'plan.json',plan)
        p.m.atomic(root/'ledger.json',{'active':['A','B'],'completed':[],'entries':{},
            'cooldowns':{},'peak':1000.})
        p.m.atomic(ai/'runtime/daily/history.json',self.history)
        p.m.atomic(ai/'runtime/llm-selection/experiment.json',{'baseline_model':'model'})
        p.m.atomic(ai/'runtime/llm-selection/forward/signals-test.json',
            {'model_sha256':'model','rows':[{'ticker':'C','symbol':'C','score':1.}]})
        self.b.manual_sell('A')
        replacement=self.plan('C');replacement['sizing']={'planned_allocation_gbp':10.}
        credentials={'T212_LIVE_API_KEY':'fake','T212_LIVE_AUTH_MODE':'legacy'}
        with ExitStack() as stack:
            for obj,name,value in [(p,'ROOT',root),(p.a,'ROOT',legacy),
                (p.a.events,'AI',ai),(p.a,'digest',lambda path:'hash'),
                (p,'legacy_clean',lambda:True),(p.d,'load_live_credentials',lambda:credentials),
                (p.d,'LiveClient',lambda *args,**kw:self.c),
                (p.m,'metadata',lambda *args:([],[])),
                (p.a,'trading_events',lambda *args:[]),(p.a,'session_open',lambda *args:True),
                (p.a,'review_position',lambda *args:{'weak':False}),
                (p,'allocate',lambda *args:copy.deepcopy(replacement))]:
                stack.enter_context(patch.object(obj,name,value))
            candidate=stack.enter_context(patch.object(p.a,'candidate',return_value=copy.deepcopy(replacement)))
            status=p.run()
        ledger=json.loads((root/'ledger.json').read_text())
        self.assertEqual(status['status'],'running')
        self.assertIn('A',ledger['completed']);self.assertNotIn('A',ledger['active'])
        self.assertIn('B',ledger['active']);self.assertEqual(len(ledger['active']),2)
        self.assertIn('A',ledger['cooldowns'])
        self.assertIn('A',candidate.call_args.args[-1])
        created=[v for v in ledger['active'] if v!='B']
        plan=json.loads((root/'cycles'/created[0]/'plan.json').read_text())
        self.assertEqual(plan['ticker'],'C')
        self.assertEqual(len(self.b.posts),4)  # No second sell and no replacement buy before reservation.
        self.assertEqual(self.b.orders[4]['status'],'NEW')

if __name__=='__main__':unittest.main()
