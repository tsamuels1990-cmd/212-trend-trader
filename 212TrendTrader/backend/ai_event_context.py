"""Timestamped event research. Public RSS and existing earnings key; no orders or paid subscriptions."""
import argparse
import csv
from datetime import datetime,timezone,timedelta
from email.utils import parsedate_to_datetime
import fcntl
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import urlencode,quote,urlsplit
from urllib.request import Request,urlopen
import xml.etree.ElementTree as ET

AI=Path('/home/tsamuels1990/212-ai-research')
BASE=Path(__file__).resolve().parent
ROOT=AI/'runtime/event-context'
VERSION=1
TTL={'calendar':36*3600,'yahoo_rss':18*3600,'sec_filings':36*3600}
TAGS={
 'political':['tariff','sanction','election','trade war','government policy'],
 'economic':['inflation','interest rate','recession','earnings','profit warning','guidance','outlook'],
 'social':['boycott','strike','workforce','labor dispute','labour dispute'],
 'technological':['cyberattack','data breach','patent','artificial intelligence','semiconductor'],
 'legal':['lawsuit','litigation','antitrust','fraud','regulator','bankruptcy','chapter 11'],
 'environmental':['climate','flood','wildfire','emissions','carbon','environmental']}
MATERIAL=['files for bankruptcy','filed for bankruptcy','chapter 11','profit warning',
          'cuts guidance','cut guidance','lowers guidance','lowers outlook','trading halted',
          'fraud charges','data breach','cyberattack']
NEGATIONS=['dismissed','denies','denied','rumor','rumour','avoids bankruptcy','not a data breach']
COMMON={'inc','corp','corporation','company','co','ltd','limited','holdings','holding','group',
        'the','class','plc','sa','ag','nv','stock','stocks','global','international','financial','technologies'}

def atomic(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_suffix(path.suffix+'.tmp')
    temp.write_text(json.dumps(value,indent=2,allow_nan=False)+'\n');temp.replace(path)

def digest(value):return hashlib.sha256(value.encode()).hexdigest()

def utc(value):
    if isinstance(value,(float,int)):return float(value)
    dt=datetime.fromisoformat(value.replace('Z','+00:00'))
    if dt.tzinfo is None:raise ValueError('Publication timestamp requires timezone')
    return dt.timestamp()

def names_match(a,z):
    def words(s):return {v for v in re.findall('[a-z0-9]+',s.lower()) if len(v)>2 and v not in COMMON}
    aa,zz=words(a),words(z)
    return bool(aa and zz and aa&zz)

def explicit_company(title,symbol,name):
    # One-letter tickers and ordinary words require a ticker marker or company name.
    marker=re.search(r'\$'+re.escape(symbol)+r'\b|\('+re.escape(symbol)+r'\)',title)
    token=len(symbol)>=3 and re.search(r'(?<![A-Za-z0-9])'+re.escape(symbol)+r'(?![A-Za-z0-9])',title)
    words=[v for v in re.findall('[a-z0-9]+',name.lower()) if len(v)>2 and v not in COMMON]
    normalized=' '.join(re.findall('[a-z0-9]+',title.lower()))
    generic={'american','united','first','national','general','new','china','bank','bancorp'}
    phrase=' '.join(words)
    name_hit=bool(phrase and (len(words)>1 or words[0] not in generic) and re.search(r'\b'+re.escape(phrase)+r'\b',normalized))
    return bool(marker or token or name_hit)

def classify(title,summary,symbol,name):
    body=(title+' '+summary).lower()
    tags=[tag for tag,terms in TAGS.items() if any(re.search(r'\b'+re.escape(t)+r'\b',body) for t in terms)]
    confirmed=explicit_company(title,symbol,name)
    lower=title.lower()
    flags=[term for term in MATERIAL if term in lower] if confirmed else []
    if any(term in lower for term in NEGATIONS):flags=[]
    return {'pestle':tags,'risk':bool(flags),'evidence_terms':flags,
            'identity':'explicit_title_match' if confirmed else 'ticker_feed_association_only'}

def connect(root=ROOT):
    root=Path(root);root.mkdir(parents=True,exist_ok=True)
    db=sqlite3.connect(root/'events.sqlite',timeout=30);db.row_factory=sqlite3.Row
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('CREATE TABLE IF NOT EXISTS events(id TEXT,version TEXT,symbol TEXT,kind TEXT,source TEXT,url TEXT,published REAL,received REAL,event_day TEXT,title TEXT,summary TEXT,pestle TEXT,risk INTEGER,identity TEXT,PRIMARY KEY(id,version))')
    db.execute('CREATE TABLE IF NOT EXISTS checks(source TEXT,symbol TEXT,checked REAL,status TEXT,detail TEXT,PRIMARY KEY(source,symbol,checked))')
    db.execute('CREATE INDEX IF NOT EXISTS event_time ON events(symbol,received,published)')
    db.execute('CREATE TABLE IF NOT EXISTS requests(provider TEXT,day TEXT,count INTEGER,PRIMARY KEY(provider,day))')
    db.commit();return db

def save_event(db,event,received):
    source=event['source'];symbol=event['symbol']
    identity=event.get('id') or digest(source+'|'+symbol+'|'+event['url']+'|'+str(event.get('published')))
    # Updates create a new first-observed version; original versions are immutable.
    version=digest(json.dumps(event,sort_keys=True))
    db.execute('INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
       (identity,version,symbol,event['kind'],source,event['url'],event.get('published'),received,
        event.get('event_day'),event['title'][:500],event.get('summary','')[:1500],
        json.dumps(event.get('pestle',[])),int(event.get('risk',False)),event.get('identity','unknown')))
    return identity

def check(db,source,symbol,now,status,detail=None):
    db.execute('INSERT OR REPLACE INTO checks VALUES(?,?,?,?,?)',
               (source,symbol,now,status,json.dumps(detail or {})))
    db.commit()

def budget(db,provider,limit,now):
    day=datetime.fromtimestamp(now,timezone.utc).date().isoformat()
    count=db.execute('SELECT count FROM requests WHERE provider=? AND day=?',(provider,day)).fetchone()
    if count and count[0]>=limit:raise ValueError('Daily research request cap reached')
    db.execute('INSERT INTO requests VALUES(?,?,1) ON CONFLICT(provider,day) DO UPDATE SET count=count+1',(provider,day))
    db.commit()

def fetch(url,agent='212TrendTrader/1.0 public research reader'):
    with urlopen(Request(url,headers={'User-Agent':agent,'Accept':'application/json,application/xml,text/csv,*/*'}),timeout=15) as r:
        data=r.read(3*1024*1024+1)
    if len(data)>3*1024*1024:raise ValueError('Source response too large')
    return data

def credentials():
    values={}
    path=BASE/'.env'
    if path.exists():
        for line in path.read_text().splitlines():
            key,sep,value=line.partition('=')
            if sep and key.strip() in ('ALPHA_VANTAGE_API_KEY','SEC_USER_AGENT'):
                values[key.strip()]=value.strip().strip('"').strip("'")
    for key in ('ALPHA_VANTAGE_API_KEY','SEC_USER_AGENT'):
        if os.getenv(key):values[key]=os.environ[key]
    return values

def universe():
    pointer=json.loads((AI/'runtime/strategy-lab/current-experiment.json').read_text())
    catalogue={r['ticker']:r for r in json.loads((BASE/'trading212_instruments.json').read_text())}
    result=[]
    for item in pointer['items']:
        info=catalogue.get(item['ticker'],{})
        result.append(dict(item,name=info.get('name',''),isin=info.get('isin','')))
    return result

def parse_calendar(raw,items):
    text=raw.decode('utf-8-sig')
    reader=csv.DictReader(io.StringIO(text))
    if not {'symbol','name','reportDate'}.issubset(reader.fieldnames or []):
        raise ValueError('Calendar response is not valid earnings CSV')
    by={r['symbol']:r for r in items};events=[];rows=0;matched=[]
    for row in reader:
        rows+=1
        symbol=row['symbol'].strip()
        if symbol not in by:continue
        item=by[symbol]
        if not names_match(row['name'],item['name']):continue
        day=datetime.strptime(row['reportDate'],'%Y-%m-%d').date().isoformat()
        events.append({'id':digest('calendar|'+symbol),'symbol':symbol,'source':'calendar','kind':'expected_earnings',
             'url':'https://www.alphavantage.co/documentation/#earnings-calendar',
             'published':None,'event_day':day,'title':row['name']+' expected earnings',
             'summary':'Provider expected date, not issuer-confirmed. Session: '+row.get('timeOfTheDay','unknown'),
             'pestle':['economic'],'identity':'symbol_and_name_overlap','risk':True})
        matched.append(symbol)
    if rows<20:raise ValueError('Calendar response too small to establish broad coverage')
    return events,sorted(set(matched)),rows

def parse_rss(raw,item):
    feed=ET.fromstring(raw)
    if feed.tag!='rss':raise ValueError('Not an RSS feed')
    events=[]
    for row in feed.findall('./channel/item'):
        title=row.findtext('title') or '';url=row.findtext('link') or '';when=row.findtext('pubDate')
        if not title or not when or urlsplit(url).scheme not in ('https','http'):continue
        published=parsedate_to_datetime(when)
        if published.tzinfo is None:continue
        summary=re.sub('<[^>]+>',' ',row.findtext('description') or '')
        tags=classify(title,summary,item['symbol'],item['name'])
        events.append({'symbol':item['symbol'],'source':'yahoo_rss','kind':'company_news',
             'url':url,'published':published.timestamp(),'title':title,'summary':summary[:1500],**tags})
    return events

def recent_check(db,source,symbol,asof):
    return db.execute('SELECT * FROM checks WHERE source=? AND symbol=? AND checked<=? ORDER BY checked DESC LIMIT 1',
                      (source,symbol,asof)).fetchone()

def assess(db,symbol,asof,horizon):
    result={'symbol':symbol,'asof':asof,'policy_version':VERSION,'veto':False,'reasons':[],
            'coverage':{},'event_ids':[],'pestle':{},'news_interpretation':'rules_only_not_llm'}
    cal=recent_check(db,'calendar','*',asof);news=recent_check(db,'yahoo_rss',symbol,asof)
    for source,row in [('calendar',cal),('yahoo_rss',news)]:
        fresh=bool(row and row['status']=='ok' and asof-row['checked']<=TTL[source])
        if source=='calendar' and fresh:
            fresh=symbol in json.loads(row['detail']).get('matched_symbols',[])
        result['coverage'][source]=('observed_expected_schedule' if source=='calendar' else 'partial_ticker_feed') if fresh else 'unknown'
    sec=recent_check(db,'sec_filings',symbol,asof)
    result['coverage']['sec_filings']='partial_filings' if sec and sec['status']=='ok' and asof-sec['checked']<=TTL['sec_filings'] else 'unknown'
    result['coverage']['general_pestle']='partial_headline_tags_only'
    # Only the newest version known at this decision time may influence it.
    rows=db.execute('SELECT * FROM events WHERE symbol=? AND received<=? ORDER BY received DESC,rowid DESC',(symbol,asof)).fetchall()
    seen=set()
    today=datetime.fromtimestamp(asof,timezone.utc).date()
    for r in rows:
        if r['id'] in seen:continue
        seen.add(r['id'])
        if r['published'] is not None and r['published']>asof:continue
        relevant=False
        if r['kind']=='expected_earnings' and result['coverage']['calendar']!='unknown':
            event=datetime.strptime(r['event_day'],'%Y-%m-%d').date()
            # Deliberately conservative calendar buffer; not an exchange holiday calendar.
            if today-timedelta(days=1)<=event<=today+timedelta(days=2*horizon+2):
                result['veto']=True;result['reasons'].append('Expected earnings inside conservative holding-period buffer');relevant=True
        elif r['published'] is not None and asof-r['published']<=72*3600:
            relevant=True
            if r['risk']:
                result['veto']=True;result['reasons'].append('Recent explicitly matched material-event headline or filing')
        if relevant:
            result['event_ids'].append({'id':r['id'],'version':r['version'],'source':r['source'],'url':r['url'],
                                       'published_at':r['published'],'first_received_at':r['received']})
            for tag in json.loads(r['pestle']):result['pestle'][tag]=result['pestle'].get(tag,0)+1
    result['reasons']=sorted(set(result['reasons']))
    result['unknown_coverage']=any(result['coverage'][k]=='unknown' for k in ('calendar','yahoo_rss','sec_filings'))
    result['unknown_policy']='retain_raw_score_for_diagnostic_only; unknown is not an all-clear'
    return result

def priority_symbols():
    result=[]
    roots=[AI/'runtime/strategy-lab',AI/'runtime/strategy-lab/ml-challenger']
    for root in roots:
        p=json.loads((root/'current-experiment.json').read_text())
        files=sorted((Path(p['directory'])/'forward').glob('signals-*.json'))
        if files:
            rows=json.loads(files[-1].read_text())['rows']
            result.extend(r['symbol'] for r in sorted(rows,key=lambda r:-r['score'])[:20])
    return set(result)

def collect(batch=20):
    ROOT.mkdir(parents=True,exist_ok=True)
    with (ROOT/'collect.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return
        db=connect();now=time.time();items=universe();secret=credentials()
        cal=recent_check(db,'calendar','*',now)
        if not cal or now-cal['checked']>=24*3600:
            if not secret.get('ALPHA_VANTAGE_API_KEY'):
                check(db,'calendar','*',now,'missing_existing_api_key')
            else:
                try:
                    budget(db,'alpha_calendar',1,now)
                    raw=fetch('https://www.alphavantage.co/query?'+urlencode({'function':'EARNINGS_CALENDAR','horizon':'3month','apikey':secret['ALPHA_VANTAGE_API_KEY']}))
                    events,matched,count=parse_calendar(raw,items)
                    received=time.time()
                    for event in events:save_event(db,event,received)
                    check(db,'calendar','*',received,'ok',{'matched_symbols':matched,'provider_rows':count,'source_hash':hashlib.sha256(raw).hexdigest()})
                    with gzip.open(ROOT/'calendar-latest.csv.gz','wb') as f:f.write(raw)
                except Exception as exc:check(db,'calendar','*',time.time(),'unknown',{'error_type':type(exc).__name__,'http_status':getattr(exc,'code',None)})
        priorities=priority_symbols();queue=[]
        for item in items:
            prev=recent_check(db,'yahoo_rss',item['symbol'],now)
            elapsed=now-prev['checked'] if prev else float('inf')
            required=4*3600 if item['symbol'] in priorities else 12*3600
            if elapsed>=required:queue.append((item['symbol'] not in priorities,prev['checked'] if prev else 0,item))
        queue.sort(key=lambda r:(r[0],r[1],r[2]['symbol']))
        for _,_,item in queue[:batch]:
            received=time.time()
            try:
                budget(db,'yahoo_rss',500,received)
                raw=fetch('https://feeds.finance.yahoo.com/rss/2.0/headline?'+urlencode({'s':item['symbol'],'region':'US','lang':'en-US'}))
                events=parse_rss(raw,item)
                received=time.time()
                for event in events:save_event(db,event,received)
                check(db,'yahoo_rss',item['symbol'],received,'ok',{'article_count':len(events),'source_hash':hashlib.sha256(raw).hexdigest(),'coverage':'partial_ticker_feed_not_exhaustive'})
            except Exception as exc:check(db,'yahoo_rss',item['symbol'],time.time(),'unknown',{'error_type':type(exc).__name__,'http_status':getattr(exc,'code',None)})
            time.sleep(.3)
        # SEC access was probed and returned 403. No proxy, fabricated contact or bypass is used.
        sec=recent_check(db,'sec_access','*',now)
        if not sec:check(db,'sec_access','*',now,'blocked_http_403',{'filing_coverage':'unknown','contact_configuration_available':bool(secret.get('SEC_USER_AGENT'))})
        assessments=[assess(db,item['symbol'],time.time(),10) for item in items]
        counts={key:sum(row['coverage'][key]!='unknown' for row in assessments) for key in ('calendar','yahoo_rss','sec_filings')}
        status={'updated_at':datetime.now(timezone.utc).isoformat(),'mode':'event_research_only','live_orders_enabled':False,
                'universe':len(items),'coverage_counts':counts,'events':db.execute('SELECT count(*) FROM events').fetchone()[0],
                'currently_vetoed':sum(r['veto'] for r in assessments),'classification':'conservative_rules_not_llm',
                'sec_status':'blocked_http_403; filing coverage unknown','premium_news_api_used':False,
                'limitations':['RSS headlines are partial, may be delayed, and are not independently verified',
                  'Expected earnings dates may change; symbol/name overlap is not ISIN verification',
                  'PESTLE tags describe text topics; no full macro/fundamental or sentiment model',
                  'Unknown sources remain unknown; raw scores may be retained only in non-trading diagnostic research']}
        atomic(ROOT/'status.json',status);db.close();print(json.dumps(status),flush=True)

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--batch',type=int,default=20)
    args=parser.parse_args()
    if not 1<=args.batch<=50:parser.error('batch must be 1..50')
    collect(args.batch)
