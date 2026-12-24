"""Validate replacement live credentials using GETs only; never return or log secrets."""
import os
import tempfile
import time
from urllib.error import HTTPError
import t212_account_control as c
import t212_live_execution as d


def save_credentials(api_key,api_secret,revision):
    key=api_key.strip();secret=api_secret.strip()
    if any(not value or len(value)>1024 or any(ord(char)<33 or ord(char)>126 for char in value) for value in (key,secret)):
        raise c.ControlError('Enter a valid API key and secret without spaces or line breaks')
    with c.locked('account-worker.lock',nonblocking=True):
        c.source_hashes()
        with c.locked():
            if revision!=c.state()['revision']:raise c.ControlError('Settings changed; refresh and try again')
            cfg=c.read(c.LIVE/'config.json',{});c.validate_live_config(cfg)
        client=d.LiveClient(key,secret,writes_enabled=False,expected_account_id=cfg['account_id'])
        try:
            snap=client.snapshot();c.budget_account(snap['summary'],cfg)
            history=client.request('GET','/equity/history/orders?limit=1')
            if not isinstance(history,dict) or not isinstance(history.get('items'),list):raise c.ControlError('Invalid order-history response')
            instruments=client.request('GET','/equity/metadata/instruments')
            exchanges=client.request('GET','/equity/metadata/exchanges')
            if not isinstance(instruments,list) or not instruments or not isinstance(exchanges,list) or not exchanges:
                raise c.ControlError('Instrument and exchange access could not be verified')
        except HTTPError as exc:
            if exc.code==403:raise c.ControlError('The key needs permission to read the account, holdings, orders, order history and instruments') from None
            if exc.code==401:raise c.ControlError('Trading 212 rejected the API key or secret') from None
            if exc.code==429:raise c.ControlError('Trading 212 rate limit reached; wait a minute and try again') from None
            raise c.ControlError('Trading 212 could not verify the key; existing credentials were kept') from None
        except c.ControlError:raise
        except Exception:raise c.ControlError('Could not verify this key for the pinned live account; existing credentials were kept') from None
        with c.locked():
            s=c.state()
            if revision!=s['revision']:raise c.ControlError('Settings changed during verification; refresh and try again')
            # Atomic replacement is private to the server user; no backup of submitted secrets.
            target=d.CONFIG;target.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
            fd,name=tempfile.mkstemp(prefix='.credentials-',dir=target.parent)
            try:
                with os.fdopen(fd,'w') as f:
                    f.write('T212_LIVE_API_KEY='+key+'\nT212_LIVE_API_SECRET='+secret+'\nT212_LIVE_AUTH_MODE=basic\n')
                    f.flush();os.fsync(f.fileno())
                os.replace(name,target)
            finally:
                if os.path.exists(name):os.unlink(name)
            c.atomic(c.LIVE/'account-cache.json',{'snapshot':snap,'received_at':time.time(),'error':None})
            s.update(revision=s['revision']+1,updated_at=time.time());c.atomic(c.ROOT/'control.json',s)
            with (c.ROOT/'audit.jsonl').open('a') as f:
                f.write('{"event":"live_credentials_replaced","at":'+str(time.time())+'}\n')
            return {'saved':True,'read_permissions_verified':True,'order_write_permissions_tested':False,
                    'live_trading_enabled':bool(cfg.get('ever_activated')),'revision':s['revision']}
