from datetime import datetime,timezone
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import t212_live_strategy as a
import t212_live_execution as d
from test_t212_demo_market_test import Broker

def client(broker):
    result=d.LiveClient('fake','fake',writes_enabled=True,expected_account_id=123,transport=broker,pace_seconds=0)
    result.verify();return result


class PracticeBroker(Broker):
    def __call__(self,method,path,body):
        result=super().__call__(method,path,body)
        if method=='POST' and path.endswith('/stop'):
            self.orders[result['id']].update(type='STOP',stopPrice=body['stopPrice'])
        return result

class PracticeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.b=PracticeBroker()
        self.plan={'ticker':'AAPL_US_EQ','symbol':'AAPL','isin':'US0378331005','quantity':.01,
                   'max_reference_notional_usd':10.,'stop_fraction':.02,'host':d.LIVE_BASE,
                   'entry_session':'2026-11-30','hold_sessions':2}
        self.history={'data':{'SPY':{'rows':[]}}}
    def tearDown(self):self.tmp.cleanup()
    def runner(self):return a.Runner(self.root,self.plan,client(self.b))
    def test_restart_keeps_position_and_does_not_rebuy_or_exit(self):
        r=self.runner();self.assertEqual(r.step(True,self.history)['phase'],'PROTECTED');r.close()
        r=self.runner();self.assertEqual(r.step(True,self.history)['phase'],'PROTECTED');r.close()
        self.assertEqual(len(self.b.posts),2);self.assertAlmostEqual(self.b.holding,.01)
    def test_holding_age_does_not_force_exit(self):
        r=self.runner();r.step(True,self.history)
        history={'data':{'SPY':{'rows':[{'day':'2026-11-30'},{'day':'2026-12-01'}]}}}
        self.assertEqual(r.step(True,history)['phase'],'PROTECTED');r.close()
        self.assertAlmostEqual(self.b.holding,.01);self.assertEqual(len(self.b.posts),2)
    def test_stop_fill_does_not_send_second_sell(self):
        r=self.runner();r.step(True,self.history)
        self.b.orders[2]['status']='FILLED';self.b.holding=0.;self.b.cash+=1.
        self.assertEqual(r.step(True,self.history)['phase'],'DONE');r.close()
        self.assertEqual(len(self.b.posts),2)
        self.assertEqual(json.loads((self.root/'result.json').read_text())['exit_reason'],'STOP')
    def test_delayed_cancel_recovers_without_duplicate_orders(self):
        r=self.runner();r.step(True,self.history)
        self.assertTrue(r.cancel_and_confirm('protective'))
        r.save('NEEDS_REVIEW',exit_reason='SIGNAL_WEAKENED')
        self.assertEqual(r.step(False,self.history)['phase'],'EXITING')
        self.assertEqual(len(self.b.posts),2)
        self.assertEqual(r.step(True,self.history)['phase'],'DONE')
        self.assertEqual(len(self.b.posts),3)
        self.assertEqual(self.b.holding,0)
        r.close()
    def test_settlement_fees_reconcile_and_restart_does_not_resell(self):
        r=self.runner();r.step(True,self.history);r.save('EXITING')
        self.assertEqual(r.step(True,self.history)['phase'],'DONE')
        self.b.cash-=.36
        raw=r.history()
        for index,row in enumerate(raw):
            if row['order']['status']=='FILLED':
                row['fill']={'id':index,'walletImpact':{'taxes':[{'currency':'GBP','quantity':-.18}]}}
        r.save('NEEDS_REVIEW',exit_reason='SIGNAL_WEAKENED')
        count=len(self.b.posts)
        with patch.object(r,'history',return_value=raw):
            self.assertEqual(r.step(True,self.history)['phase'],'DONE')
        self.assertEqual(len(self.b.posts),count)
        result=json.loads((self.root/'result.json').read_text())
        self.assertAlmostEqual(result['settlement_fees_gbp'],-.36)
        self.assertTrue(result['cash_reconciled_within_5p']);r.close()
    def test_unexplained_gap_still_blocks_confirmed_exit_recovery(self):
        r=self.runner();r.step(True,self.history);r.save('EXITING');r.step(True,self.history)
        self.b.cash-=.36;r.save('NEEDS_REVIEW',exit_reason='SIGNAL_WEAKENED')
        count=len(self.b.posts)
        with self.assertRaises(d.LiveError):r.step(True,self.history)
        self.assertEqual(len(self.b.posts),count);r.close()
    def test_unconfirmed_cancel_stays_in_review(self):
        r=self.runner();r.step(True,self.history)
        r.save('NEEDS_REVIEW',exit_reason='SIGNAL_WEAKENED')
        self.assertEqual(r.step(True,self.history)['phase'],'NEEDS_REVIEW')
        self.assertEqual(len(self.b.posts),2)
        r.close()
    def test_closed_session_cannot_open_new_position(self):
        r=self.runner();self.assertEqual(r.step(False,self.history)['phase'],'READY');r.close()
        self.assertEqual(self.b.posts,[])
    def test_disabled_entry_does_not_buy(self):
        r=self.runner();self.assertEqual(r.step(True,self.history,allow_entry=False)['phase'],'NO_FILL');r.close()
        self.assertEqual(self.b.posts,[])
    def test_expired_plan_does_not_buy(self):
        self.plan['entry_expires_at']=0
        r=self.runner();self.assertEqual(r.step(True,self.history)['phase'],'NO_FILL');r.close()
        self.assertEqual(self.b.posts,[])
    def test_rejected_stop_causes_cleanup_exit(self):
        self.b.reject_stop=True;r=self.runner();self.assertEqual(r.step(True,self.history)['phase'],'DONE');r.close()
        self.assertEqual(self.b.holding,0)
    def test_rejected_buy_is_not_retried(self):
        self.b.reject_buy=True;r=self.runner();self.assertEqual(r.step(True,self.history)['phase'],'NO_FILL');r.close()
        r=self.runner();self.assertEqual(r.step(True,self.history)['phase'],'NO_FILL');r.close()
        self.assertEqual(len(self.b.posts),1)
    def test_unknown_buy_is_never_replayed(self):
        broker=self.b
        def transport(method,path,body):
            result=broker(method,path,body)
            if method=='POST' and body['quantity']>0:raise TimeoutError()
            return result
        c=d.LiveClient('fake','fake',writes_enabled=True,expected_account_id=123,transport=transport);c.verify()
        r=a.Runner(self.root,self.plan,c)
        with self.assertRaises(d.UncertainSubmission):r.step(True,self.history)
        r.close();r=self.runner()
        with self.assertRaises(d.UncertainSubmission):r.step(True,self.history)
        r.close();self.assertEqual(len(self.b.posts),1)
    def test_external_pending_order_halts(self):
        r=self.runner();r.step(True,self.history);self.b.orders[999]={'id':999,'status':'NEW','quantity':1,'ticker':'OTHER'}
        with self.assertRaises(d.LiveError):r.step(True,self.history)
        r.close();self.assertEqual(len(self.b.posts),2)
    def test_changed_stop_quantity_halts(self):
        r=self.runner();r.step(True,self.history);self.b.orders[2]['quantity']=-.001
        with self.assertRaises(d.LiveError):r.step(True,self.history)
        r.close()
    def test_changed_stop_trigger_halts(self):
        r=self.runner();r.step(True,self.history);self.b.orders[2]['stopPrice']=1.
        with self.assertRaises(d.LiveError):r.step(True,self.history)
        r.close()
    def test_cash_gap_is_not_marked_clean(self):
        r=self.runner();r.step(True,self.history);self.b.cash+=1.
        r.save('EXITING')
        with self.assertRaises(d.LiveError):r.step(True,self.history)
        r.close()

class CandidateTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.now=datetime(2026,12,1,14,35,tzinfo=timezone.utc).timestamp()
        self.record={'timely':True,'signal_day':'2026-11-30','model_sha256':'model','asof':self.now-1200,
                     'rows':[{'ticker':'AAPL_US_EQ','symbol':'AAPL','score':1.,'stop':.04}]}
        self.instruments=[{'ticker':'AAPL_US_EQ','isin':'US0378331005','currencyCode':'USD','workingScheduleId':1}]
        self.exchanges=[{'workingSchedules':[{'id':1,'timeEvents':[{'type':'OPEN','date':'2026-12-01T14:30:00Z'},{'type':'CLOSE','date':'2026-12-01T21:00:00Z'}]}]}]
        self.history={'latest_day':'2026-11-30','data':{'SPY':{'rows':[{'day':'2026-11-30'}]}}}
        (self.root/'trading212_instruments.json').write_text(json.dumps(self.instruments))
        cache=self.root/'runtime/broad-research/cache';cache.mkdir(parents=True)
        self.path=cache/(hashlib.sha256(b'AAPL_US_EQ').hexdigest()+'.json.gz')
        self.stock={'identity':{'symbol':'AAPL','currency':'USD'},'rows':[{'day':'2026-11-30','c':100.}]}
        self.path.write_bytes(gzip.compress(json.dumps(self.stock).encode()))
        self.p1=patch.object(a.events,'AI',self.root);self.p2=patch.object(a.events,'BASE',self.root);self.p1.start();self.p2.start()
    def tearDown(self):self.p1.stop();self.p2.stop();self.tmp.cleanup()
    def pick(self,cooldowns=None):return a.candidate(self.record,self.instruments,self.exchanges,self.history,self.now,cooldowns or {})
    def test_timely_candidate_has_bounded_quantity(self):
        result=self.pick();self.assertEqual(result['quantity'],.001);self.assertEqual(result['stop_fraction'],.04)
    def test_old_late_or_future_decision_cannot_trade(self):
        for field,value in [('timely',False),('signal_day','2026-11-27'),('asof',self.now+1),('asof',self.now-10000)]:
            with self.subTest(field=field):
                original=self.record[field];self.record[field]=value;self.assertIsNone(self.pick());self.record[field]=original
    def test_after_open_news_is_not_backdated(self):
        self.record['asof']=self.now-60;self.assertIsNone(self.pick())
    def test_earnings_or_news_veto_removed_row_cannot_trade(self):
        self.record['rows']=[];self.assertIsNone(self.pick())
    def test_cooldown_blocks_reentry(self):self.assertIsNone(self.pick({'AAPL':'2026-11-30'}))
    def test_cached_issuer_and_broker_identity_must_match(self):
        self.stock['identity']['symbol']='OTHER';self.path.write_bytes(gzip.compress(json.dumps(self.stock).encode()));self.assertIsNone(self.pick())
    def test_outside_entry_window_cannot_buy(self):
        self.now+=3600;self.record['asof']=self.now-4000;self.assertIsNone(self.pick())
    def test_nonpositive_score_cannot_trade(self):
        self.record['rows'][0]['score']=0.;self.assertIsNone(self.pick())

if __name__=='__main__':unittest.main()
