"""Keep the app hostname pointed at this GCP VM. Credentials stay in private runtime data."""
from pathlib import Path
import fcntl
import ipaddress
import json
import os
import socket
import tempfile
import time
import uuid
from urllib.parse import urlencode
from urllib.request import Request,build_opener,HTTPRedirectHandler

ROOT=Path('/home/tsamuels1990/212-ai-research/runtime/account-control')
DOMAIN='tom212trader'
METADATA='http://metadata.google.internal/computeMetadata/v1/instance/network-interfaces/0/access-configs/0/external-ip'
ENDPOINT='https://www.duckdns.org/update'

class UpdateError(ValueError):pass
class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):raise UpdateError('Redirect refused')

def atomic(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    fd,name=tempfile.mkstemp(dir=path.parent,prefix=path.name+'.')
    try:
        with os.fdopen(fd,'w') as f:
            json.dump(value,f,allow_nan=False);f.write('\n');f.flush();os.fsync(f.fileno())
        os.replace(name,path)
    finally:
        if os.path.exists(name):os.unlink(name)

def public_ip(opener):
    with opener.open(Request(METADATA,headers={'Metadata-Flavor':'Google'}),timeout=5) as response:
        value=response.read(128).decode().strip()
    ip=ipaddress.IPv4Address(value)
    if not ip.is_global:raise UpdateError('VM did not report a public IPv4 address')
    return str(ip)

def sync(config,opener=None,resolver=socket.gethostbyname,force=False):
    if config.get('domain')!=DOMAIN:raise UpdateError('Unexpected DNS domain')
    try:token=str(uuid.UUID(config['token']))
    except (ValueError,TypeError,KeyError,AttributeError):raise UpdateError('Invalid DNS credential') from None
    opener=opener or build_opener(NoRedirects())
    ip=public_ip(opener)
    try:observed=resolver(DOMAIN+'.duckdns.org')
    except OSError:observed=None
    if force or observed!=ip:
        url=ENDPOINT+'?'+urlencode({'domains':DOMAIN,'token':token,'ip':ip})
        with opener.open(Request(url),timeout=15) as response:result=response.read(256).decode().strip()
        if result!='OK':raise UpdateError('DNS provider did not accept the update')
        status='update_accepted'
    else:status='already_current'
    return {'status':status,'domain':DOMAIN+'.duckdns.org','public_ip':ip,'observed_ip':observed,'checked_at':time.time()}

def run(force=False):
    ROOT.mkdir(parents=True,exist_ok=True,mode=0o700)
    with (ROOT/'duckdns.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return {'status':'busy'}
        config=ROOT/'duckdns-private.json'
        if not config.exists():return {'status':'waiting_for_dns_credentials'}
        try:result=sync(json.loads(config.read_text()),force=force)
        except Exception as exc:
            # URLs contain credentials; never print exception text or a traceback.
            result={'status':'update_failed','error_type':type(exc).__name__,'checked_at':time.time()}
        atomic(ROOT/'duckdns-status.json',result);return result

if __name__=='__main__':print(json.dumps(run()))
