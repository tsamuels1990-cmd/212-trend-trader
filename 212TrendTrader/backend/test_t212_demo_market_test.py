from datetime import datetime,timezone
import json
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError
import t212_demo_execution as d
import t212_demo_market_test as m

class Broker:
    def __init__(self):
        self.orders={};self.holding=0.;self.cash=1000.;self.posts=[];self.calls=[]
        self.reject_buy=False;self.reject_stop=False;self.reject_sell=False
    def __call__(self,method,path,body):
        self.calls.append((method,path))
        if path=='/equity/account/summary':
            return {'id':123,'currency':'GBP','cash':{'availableToTrade':self.cash,'reservedForOrders':0},
                    'investments':{'realizedProfitLoss':0},'totalValue':1000.}
        if path=='/equity/positions':
            return [{'instrument':{'ticker':'AAPL_US_EQ','currency':'USD'},'quantity':self.holding,
                     'quantityAvailableForTrading':self.holding,'currentPrice':100.,'averagePricePaid':100.}] if self.holding else []
        if path=='/equity/orders':return [dict(row) for row in self.orders.values() if row['status']=='NEW']
        if path.startswith('/equity/history/orders'):return {'items':[{'order':dict(row),'fill':None} for row in self.orders.values()]}
        if method=='POST':
            self.posts.append((path,dict(body)))
            buy=path.endswith('/market') and body['quantity']>0
            sell=path.endswith('/market') and body['quantity']<0
            stop=path.endswith('/stop')
            if buy and self.reject_buy or sell and self.reject_sell or stop and self.reject_stop:
                raise HTTPError(d.DEMO_BASE+path,400,'rejected',{},None)
            identity=len(self.orders)+1
            row={'id':identity,'status':'NEW' if stop else 'FILLED','quantity':body['quantity'],'ticker':body['ticker']}
            self.orders[identity]=row
            if not stop:self.holding+=body['quantity'];self.cash-=body['quantity']*100
            return dict(row)
        if method=='DELETE':
            identity=int(path.rsplit('/',1)[1]);self.orders[identity]['status']='CANCELLED';return {}
        raise AssertionError((method,path))

def client(broker):
    c=d.DemoClient('fake','fake',writes_enabled=True,expected_account_id=123,transport=broker,pace_seconds=0)
    c.verify();return c

class MarketTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.b=Broker()
        self.plan={'ticker':'AAPL_US_EQ','isin':'US0378331005','quantity':.01,
                   'max_reference_notional_usd':10.,'stop_fraction':.02,'host':d.DEMO_BASE}
    def tearDown(self):self.tmp.cleanup()
    def runner(self,pid):return m.Runner(self.root,self.plan,client(self.b),pid)

    def test_full_cycle_uses_two_processes_and_one_buy(self):
        first=self.runner(101)
        self.assertEqual(first.run()['phase'],'PROTECTED');first.close()
        self.assertAlmostEqual(self.b.holding,.01)
        self.assertEqual(self.b.posts[-1][1]['timeValidity'],'GOOD_TILL_CANCEL')
        second=self.runner(202)
        self.assertEqual(second.run()['phase'],'DONE');second.close()
        result=json.loads((self.root/'result.json').read_text())
        self.assertTrue(result['buy_and_exit_fills_verified'])
        self.assertTrue(result['server_process_restart_verified'])
        self.assertTrue(result['controlled_read_failure_test'])
        self.assertTrue(result['practice_account_clean'])
        self.assertEqual(len(self.b.posts),3)
        self.assertEqual(sum(path.endswith('/market') and body['quantity']>0 for path,body in self.b.posts),1)

    def test_same_process_cannot_claim_process_restart(self):
        r=self.runner(101);r.run()
        self.assertEqual(r.run()['phase'],'PROTECTED');r.close()
        self.assertEqual(len(self.b.posts),2)

    def test_completed_plan_never_submits_again(self):
        r=self.runner(101);r.run();r.close();r=self.runner(202);r.run();r.close()
        count=len(self.b.posts);r=self.runner(303)
        self.assertEqual(r.run()['phase'],'DONE');r.close();self.assertEqual(len(self.b.posts),count)

    def test_existing_position_prevents_test_buy(self):
        self.b.holding=.02;r=self.runner(101)
        with self.assertRaises(d.DemoError):r.run()
        r.close();self.assertEqual(self.b.posts,[])

    def test_rejected_buy_leaves_clean_account(self):
        self.b.reject_buy=True;r=self.runner(101)
        self.assertEqual(r.run()['phase'],'FAILED_CLEAN');r.close()
        self.assertEqual(self.b.holding,0);self.assertEqual(len(self.b.posts),1)

    def test_rejected_stop_triggers_cleanup_sell(self):
        self.b.reject_stop=True;r=self.runner(101)
        self.assertEqual(r.run()['phase'],'FAILED_CLEAN');r.close()
        self.assertEqual(self.b.holding,0)
        self.assertEqual(len(self.b.posts),3)

    def test_rejected_exit_restores_broker_protection(self):
        r=self.runner(101);r.run();r.close();self.b.reject_sell=True;r=self.runner(202)
        with self.assertRaises(d.DemoError):r.run()
        r.close()
        self.assertAlmostEqual(self.b.holding,.01)
        active=[v for v in self.b.orders.values() if v['status']=='NEW']
        self.assertEqual(len(active),1)
        self.assertLess(active[0]['quantity'],0)

    def test_recover_after_stop_ack_before_phase_checkpoint(self):
        r=self.runner(101);r.run();r.save('ATTACHING_STOP');r.close()
        self.b.orders[1]['status']='FILLED'
        second=self.runner(202)
        self.assertEqual(second.run()['phase'],'PROTECTED');second.close()
        self.assertEqual(len(self.b.posts),2)

    def test_market_guard_excludes_pre_after_and_weekends(self):
        events=[{'date':'2026-11-30T09:00:00Z','type':'PRE_MARKET_OPEN'},
                {'date':'2026-11-30T14:30:00Z','type':'OPEN'},
                {'date':'2026-11-30T21:00:00Z','type':'AFTER_HOURS_OPEN'},
                {'date':'2026-12-01T01:00:00Z','type':'OVERNIGHT_OPEN'}]
        epoch=lambda v:datetime.fromisoformat(v).replace(tzinfo=timezone.utc).timestamp()
        self.assertFalse(m.regular_window(events,epoch('2026-11-30T13:00:00')))
        self.assertTrue(m.regular_window(events,epoch('2026-11-30T15:00:00')))
        self.assertFalse(m.regular_window(events,epoch('2026-11-30T21:10:00')))
        self.assertFalse(m.regular_window(events,epoch('2026-12-05T15:00:00')))

    def test_market_guard_requires_cleanup_time(self):
        events=[{'date':'2026-11-30T14:30:00Z','type':'OPEN'},{'date':'2026-11-30T21:00:00Z','type':'CLOSE'}]
        self.assertFalse(m.regular_window(events,m.parsed('2026-11-30T20:55:00Z')))

    def test_instrument_identity_mismatch_blocks_schedule(self):
        with self.assertRaises(d.DemoError):m.schedule_for([{'ticker':'AAPL_US_EQ','isin':'wrong','currencyCode':'USD'}],[],self.plan)

    def test_schedule_rejects_naive_timestamp(self):
        with self.assertRaises(d.DemoError):m.parsed('2026-11-30T14:30:00')

if __name__=='__main__':unittest.main()
