"""Account switching and live adapter fault tests. All broker calls use fake transports."""
import copy
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import t212_account_control as c
import t212_demo_execution as demo
import t212_live_execution as live

ACCOUNT={'id':123,'currency':'GBP','totalValue':90.04,'cash':{'availableToTrade':90.04},'investments':{'currentValue':0.,'realizedProfitLoss':-207.69,'unrealizedProfitLoss':0.}}

class ControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();root=Path(self.tmp.name)
        self.patches=[patch.object(c,'ROOT',root/'control'),patch.object(c,'LIVE',root/'live'),patch.object(c,'PRACTICE',root/'practice'),patch.object(c,'BASE',root/'source')]
        for p in self.patches:p.start()
        c.BASE.mkdir();(c.BASE/'ok.py').write_text('pass\n')
        import hashlib
        c.atomic(c.ROOT/'release.json',{'live_tests_passed':True,'source_hashes':{'ok.py':hashlib.sha256(b'pass\n').hexdigest()}})
        self.cfg={'account_id':'123','host':live.LIVE_BASE,'initial_capital_gbp':90.04,'initial_realized_profit_gbp':-207.69,'enabled':False}
        c.atomic(c.LIVE/'config.json',self.cfg);self.cache(ACCOUNT)
    def tearDown(self):
        for p in reversed(self.patches):p.stop()
        self.tmp.cleanup()
    def cache(self,account,**changes):
        value={'received_at':time.time(),'snapshot':{'summary':copy.deepcopy(account),'positions':[],'pending_orders':[]}}
        value.update(changes);c.atomic(c.LIVE/'account-cache.json',value)
    def test_default_practice(self):
        self.assertTrue(c.entries_allowed('practice'));self.assertFalse(c.entries_allowed('live'))
    def test_live_requires_consent_and_worker_acknowledgement(self):
        with self.assertRaises(c.ControlError):c.request_mode('live',0)
        s=c.request_mode('live',0,True)
        self.assertEqual(s['active_mode'],'practice');self.assertFalse(c.entries_allowed('practice'));self.assertFalse(c.entries_allowed('live'))
        self.assertFalse(c.read(c.LIVE/'config.json')['enabled'])
        c.acknowledge();self.assertTrue(c.entries_allowed('live'));self.assertTrue(c.read(c.LIVE/'config.json')['ever_activated'])
        c.request_mode('practice',1);self.assertFalse(c.entries_allowed('live'))
        c.acknowledge();self.assertTrue(c.entries_allowed('practice'))
        self.assertTrue(c.read(c.LIVE/'config.json')['enabled']) # management survives a switch
    def test_stale_revision_rejected(self):
        c.request_mode('paused',0)
        with self.assertRaises(c.ControlError):c.request_mode('live',0,True)
    def test_stale_or_error_cache_blocks_activation(self):
        self.cache(ACCOUNT,received_at=time.time()-121)
        self.assertFalse(c.readiness()['ready'])
        self.cache(ACCOUNT,error='HTTPError');self.assertFalse(c.readiness()['ready'])
    def test_unowned_initial_positions_block_activation(self):
        self.cache(ACCOUNT);cache=c.read(c.LIVE/'account-cache.json');cache['snapshot']['positions']=[{'quantity':1}];c.atomic(c.LIVE/'account-cache.json',cache)
        self.assertFalse(c.readiness()['ready'])
    def test_source_change_blocks_activation(self):
        (c.BASE/'ok.py').write_text('changed\n');self.assertFalse(c.readiness()['ready'])
    def test_extra_deposits_cannot_increase_budget(self):
        account=copy.deepcopy(ACCOUNT);account['totalValue']=1090.04;account['cash']['availableToTrade']=1090.04
        bounded=c.budget_account(account,self.cfg)
        self.assertAlmostEqual(bounded['totalValue'],90.04);self.assertAlmostEqual(bounded['cash']['availableToTrade'],90.04)
    def test_profits_compound_and_losses_reduce_budget(self):
        account=copy.deepcopy(ACCOUNT);account['totalValue']=110.04;account['cash']['availableToTrade']=110.04;account['investments']['realizedProfitLoss']+=20
        self.assertAlmostEqual(c.budget_account(account,self.cfg)['totalValue'],110.04)
        account['totalValue']=80.04;account['cash']['availableToTrade']=80.04;account['investments']['realizedProfitLoss']-=30
        self.assertAlmostEqual(c.budget_account(account,self.cfg)['totalValue'],80.04)
    def test_funding_increase_requires_deposited_cash(self):
        with self.assertRaises(c.ControlError):c.set_funding(200,0)
        account=copy.deepcopy(ACCOUNT);account['totalValue']=200;account['cash']['availableToTrade']=200;self.cache(account)
        c.set_funding(200,0);cfg=c.read(c.LIVE/'config.json')
        self.assertAlmostEqual(c.budget_account(account,cfg)['totalValue'],200)
        c.set_funding(50,1);self.assertAlmostEqual(c.budget_account(account,c.read(c.LIVE/'config.json'))['totalValue'],50)
    def test_missing_order_permission_preserves_balance_but_blocks_live(self):
        import t212_account_worker as worker
        from urllib.error import HTTPError
        class ReadClient:
            def verify(self):return copy.deepcopy(ACCOUNT)
            def request(self,method,path):
                if path=='/equity/positions':return []
                raise HTTPError('https://live.trading212.com',403,'Forbidden',{},None)
        credentials={'T212_LIVE_API_KEY':'test','T212_LIVE_API_SECRET':'secret','T212_LIVE_AUTH_MODE':'basic'}
        with patch.object(live,'load_live_credentials',return_value=credentials),patch.object(live,'LiveClient',return_value=ReadClient()):
            worker.refresh_account('live')
        self.assertFalse(c.readiness()['ready'])
        self.assertIn('permission',c.readiness()['reason'])
        view=c.account_view('live')
        self.assertAlmostEqual(view['summary']['total_value'],90.04)
        self.assertIsNone(view['pending_orders'])

    def test_credentials_are_saved_privately_after_get_checks_only(self):
        import t212_account_credentials as credentials
        calls=[]
        class ReadClient:
            def snapshot(self):return {'summary':copy.deepcopy(ACCOUNT),'positions':[],'pending_orders':[]}
            def request(self,method,path):
                calls.append((method,path))
                return {'items':[]} if 'history' in path else [{'id':1}]
        target=c.LIVE.parent/'.env.live'
        with patch.object(live,'CONFIG',target),patch.object(live,'LiveClient',return_value=ReadClient()) as factory:
            result=credentials.save_credentials('new-key','new-secret',0)
            factory.assert_called_once_with('new-key','new-secret',writes_enabled=False,expected_account_id='123')
        self.assertTrue(result['saved']);self.assertEqual(target.stat().st_mode & 0o777,0o600)
        self.assertTrue(all(method=='GET' for method,path in calls))
        self.assertNotIn('new-secret',str(result));self.assertNotIn('new-key',str(result))
        self.assertFalse(c.read(c.LIVE/'config.json')['enabled']);self.assertTrue(c.entries_allowed('practice'))
        self.assertFalse(result['order_write_permissions_tested'])

    def test_bad_credentials_never_replace_existing_key(self):
        import t212_account_credentials as credentials
        from urllib.error import HTTPError
        target=c.LIVE.parent/'.env.live';target.parent.mkdir(parents=True,exist_ok=True);target.write_text('old-credentials')
        class Forbidden:
            def snapshot(self):raise HTTPError('https://live.trading212.com',403,'Forbidden',{},None)
        with patch.object(live,'CONFIG',target),patch.object(live,'LiveClient',return_value=Forbidden()):
            with self.assertRaises(c.ControlError):credentials.save_credentials('new-key','new-secret',0)
        self.assertEqual(target.read_text(),'old-credentials');self.assertEqual(c.state()['revision'],0)

    def test_new_key_for_another_account_is_rejected(self):
        import t212_account_credentials as credentials
        class OtherAccount:
            def snapshot(self):return {'summary':dict(ACCOUNT,id=456),'positions':[],'pending_orders':[]}
        with patch.object(live,'LiveClient',return_value=OtherAccount()):
            with self.assertRaises(c.ControlError):credentials.save_credentials('new-key','new-secret',0)

    def test_credentials_reject_stale_revision_and_line_breaks(self):
        import t212_account_credentials as credentials
        with self.assertRaises(c.ControlError):credentials.save_credentials('key','secret\nINJECT=yes',0)
        c.request_mode('paused',0)
        with patch.object(live,'LiveClient') as factory:
            with self.assertRaises(c.ControlError):credentials.save_credentials('key','secret',0)
            factory.assert_not_called()

    def test_live_key_can_be_verified_while_practice_worker_is_busy(self):
        import t212_account_credentials as credentials
        class ReadClient:
            def snapshot(self):return {'summary':copy.deepcopy(ACCOUNT),'positions':[],'pending_orders':[]}
            def request(self,method,path):return {'items':[]} if 'history' in path else [{'id':1}]
        with c.locked('account-worker.lock',nonblocking=True),patch.object(live,'CONFIG',c.LIVE.parent/'.env.live'),patch.object(live,'LiveClient',return_value=ReadClient()):
            result=credentials.save_credentials('test-key','test-secret',0)
        self.assertTrue(result['saved'])
        self.assertFalse(c.read(c.LIVE/'config.json')['enabled'])

    def test_live_key_setup_does_not_overlap_live_account_access(self):
        import t212_account_credentials as credentials
        with c.locked('live-account.lock',nonblocking=True),patch.object(live,'LiveClient') as factory:
            with self.assertRaises(BlockingIOError):credentials.save_credentials('test-key','test-secret',0)
            factory.assert_not_called()

    def test_live_refresh_uses_the_same_account_lock_as_key_setup(self):
        import t212_account_worker as worker
        with c.locked('live-account.lock',nonblocking=True),patch.object(live,'load_live_credentials') as loader:
            with self.assertRaises(BlockingIOError):worker.refresh_account('live')
            loader.assert_not_called()

    def test_nonfinite_and_bad_account_rejected(self):
        with self.assertRaises(c.ControlError):c.set_funding(float('nan'),0)
        with self.assertRaises(c.ControlError):c.set_funding(.001,0)
        account=copy.deepcopy(ACCOUNT);account['id']=456
        with self.assertRaises(c.ControlError):c.budget_account(account,self.cfg)

class LiveAdapterTests(unittest.TestCase):
    def client(self,transport,write=True):
        return live.LiveClient('test','secret',writes_enabled=write,expected_account_id='123',transport=transport,pace_seconds=0)
    def test_hosts_remain_isolated(self):
        with self.assertRaises(demo.DemoError):demo.DemoClient('x','y',base_url=live.LIVE_BASE)
        with self.assertRaises(live.LiveError):live.LiveClient('x','y',base_url=demo.DEMO_BASE)
    def test_writes_require_verification_and_pin(self):
        calls=[];client=self.client(lambda *args:calls.append(args))
        with self.assertRaises(live.LiveError):client.request('POST','/equity/orders/market',{})
        self.assertEqual(calls,[])
    def test_wrong_account_cannot_write(self):
        client=self.client(lambda *args:dict(ACCOUNT,id=456))
        with self.assertRaises(live.LiveError):client.verify()
        self.assertIsNone(client._verified)
    def test_read_only_client_refuses_order(self):
        client=self.client(lambda *args:ACCOUNT,False);client.verify()
        with self.assertRaises(live.LiveError):client.request('POST','/equity/orders/market',{})
    def test_uncertain_write_is_never_replayed(self):
        calls=[]
        def transport(method,path,body):
            if method=='GET':return ACCOUNT
            calls.append((method,path,body));raise TimeoutError()
        client=self.client(transport);client.verify()
        with tempfile.TemporaryDirectory() as tmp:
            j=live.Journal(Path(tmp)/'journal.sqlite')
            try:
                for _ in range(2):
                    with self.assertRaises(live.UncertainSubmission):j.order(client,'buy','AAPL_US_EQ',.01)
                self.assertEqual(len(calls),1)
            finally:j.close()
    def test_stop_order_and_owned_cancel_use_same_journal(self):
        calls=[]
        def transport(method,path,body):
            calls.append((method,path,body))
            if method=='GET':return ACCOUNT
            return {'id':10,'status':'NEW'} if method=='POST' else {}
        client=self.client(transport);client.verify()
        with tempfile.TemporaryDirectory() as tmp:
            j=live.Journal(Path(tmp)/'journal.sqlite')
            try:
                first=j.order(client,'stop','AAPL_US_EQ',-.01,'stop',100,time_validity='GOOD_TILL_CANCEL')
                repeat=j.order(client,'stop','AAPL_US_EQ',-.01,'stop',100,time_validity='GOOD_TILL_CANCEL')
                self.assertEqual(first['broker_id'],repeat['broker_id'])
                j.cancel(client,'cancel','stop')
                self.assertEqual(sum(v[0]=='POST' for v in calls),1)
                self.assertEqual(calls[-1][1],'/equity/orders/10')
            finally:j.close()
    def test_history_cannot_escape_host(self):
        for path in ['https://live.trading212.com/api/v0/equity/history/orders?limit=50','//evil.test/equity/history/orders?limit=50','/equity/history/orders?limit=50&cursor=1&cursor=2']:
            with self.assertRaises(live.LiveError):live.normalise_history_path(path)

if __name__=='__main__':unittest.main()
