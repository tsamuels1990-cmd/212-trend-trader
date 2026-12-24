"""Frozen, prospective LLM selection comparison. No broker access or model calls."""
from datetime import datetime,timezone
from zoneinfo import ZoneInfo
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import time
import ai_event_context as events
import ai_news_interpreter as news
import ai_session_clock as session_clock

ROOT=events.AI/'runtime/llm-selection'
POLICY_VERSION='llm-selection-v2-broker-clock'
NY=ZoneInfo('America/New_York')


def load_analyses(path,asof,model,prompt):
    if not Path(path).exists():return []
    db=sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True)
    rows=db.execute('SELECT event_id,event_version,completed,source_received,packet,result FROM analyses WHERE completed<=? AND completed>=? AND model=? AND prompt=? ORDER BY completed DESC',(asof,asof-72*3600,model,prompt)).fetchall()
    db.close();out=[]
    for event,version,completed,received,packet,result in rows:
        packet=json.loads(packet);result=json.loads(result)
        published=packet.get('published_at')
        if not isinstance(published,(int,float)) or not asof-72*3600<=published<=asof or received>asof:continue
        if packet.get('first_received_at',received)>asof:continue
        try:news.validate(result,packet)
        except (ValueError,TypeError):continue
        out.append({'event_id':event,'event_version':version,'completed_at':completed,'published_at':published,'source_received_at':received,'packet':packet,'analysis':result})
    return out


def adjust(row,analyses):
    """Heuristic score changes are experiment settings, not calibrated returns."""
    score=row['score']
    if not math.isfinite(score):raise ValueError('Non-finite score')
    matches=[v for v in analyses if v['packet'].get('symbol')==row['symbol'] and v['analysis'].get('symbol')==row['symbol']]
    direct=[v for v in matches if v['analysis']['relevance']=='direct']
    # Newer versions replace older interpretations of the same source event.
    latest={}
    for v in sorted(direct,key=lambda v:v['completed_at'],reverse=True):latest.setdefault(v['event_id'],v)
    direct=list(latest.values())
    decision={'symbol':row['symbol'],'coverage':'analysed' if direct else 'unknown','action':'unchanged',
              'original_score':score,'adjusted_score':score,'evidence':[],'pestle':[]}
    for v in direct:
        a=v['analysis'];decision['evidence'].append({k:v[k] for k in ('event_id','event_version','completed_at','published_at','source_received_at')})
        decision['pestle'].extend(a['pestle'])
    decision['pestle']=sorted(set(decision['pestle']))
    if any(v['analysis']['direction']=='negative' and v['analysis']['materiality']=='high' for v in direct):
        decision.update(action='avoid',adjusted_score=None)
    elif score>0 and any(v['analysis']['direction']=='negative' and v['analysis']['materiality']=='medium' for v in direct):
        decision.update(action='demote',adjusted_score=score*.75)
    elif score>0 and any(v['analysis']['direction']=='positive' and v['analysis']['materiality']=='high' for v in direct) and not any(v['analysis']['direction'] in ('negative','mixed','unclear') for v in direct):
        decision.update(action='promote',adjusted_score=score*1.10)
    return decision


def compare(rows,analyses,blocked=(),count=3):
    baseline=[dict(v) for v in rows if v['symbol'] not in blocked and math.isfinite(v['score'])]
    decisions=[adjust(v,analyses) for v in baseline]
    by={v['symbol']:v for v in decisions};changed=[]
    for row in baseline:
        d=by[row['symbol']]
        if d['action']!='avoid':changed.append(dict(row,score=d['adjusted_score']))
    def picks(items):return [r['symbol'] for r in sorted(items,key=lambda r:(-r['score'],r['symbol'])) if r['score']>0][:count]
    return {'raw_rows':baseline,'rows':changed,'decisions':decisions,'baseline_top':picks(baseline),'news_top':picks(changed)}


def decision_window(signal_day,regular_start,now):
    if not isinstance(regular_start,(float,int)):return False
    local=datetime.fromtimestamp(now,NY);opening=datetime.fromtimestamp(regular_start,NY)
    return bool(local.weekday()<5 and local.hour==9 and 15<=local.minute<30 and signal_day<local.date().isoformat() and opening.date()==local.date() and now<regular_start)


def observe():
    # Importing the replay engine is deferred so pure selection tests stay small.
    import ai_strategy_lab as lab
    ROOT.mkdir(parents=True,exist_ok=True)
    import fcntl
    with (ROOT/'worker.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return
        pointer=json.loads((events.AI/'runtime/strategy-lab/ml-challenger/current-experiment.json').read_text())
        base=Path(pointer['directory']);history=json.loads((events.AI/'runtime/daily/history.json').read_text())
        latest=history['latest_day'];source=base/'forward'/('signals-'+latest+'.json')
        if not source.exists():
            events.atomic(ROOT/'status.json',{'status':'waiting_for_baseline','live_orders_enabled':False});return
        cfg=news.settings();model=cfg.get('OPENAI_NEWS_MODEL','');now=time.time()
        hashes={name:hashlib.sha256((events.BASE/name).read_bytes()).hexdigest() for name in ('ai_news_selection.py','ai_news_interpreter.py','ai_event_context.py','ai_strategy_lab.py','ai_session_clock.py')}
        frozen={'baseline_model':pointer['model_sha256'],'baseline_directory':str(base),'policy_version':POLICY_VERSION,'hashes':hashes,'news_model':model,'prompt_version':news.PROMPT_VERSION}
        config_path=ROOT/'experiment.json'
        if config_path.exists():
            if json.loads(config_path.read_text())!=frozen:raise ValueError('Experiment changed; explicit new version required')
        else:events.atomic(config_path,frozen)
        raw_bytes=source.read_bytes();raw=json.loads(raw_bytes)
        if raw['model_sha256']!=pointer['model_sha256']:raise ValueError('Baseline model mismatch')
        analyses=load_analyses(news.ROOT/'interpretations.sqlite',now,model,news.PROMPT_VERSION)
        db=events.connect();rule_decisions=[events.assess(db,v['symbol'],now,pointer['config']['horizon']) for v in raw['rows']];db.close()
        blocked={v['symbol'] for v in rule_decisions if v['veto']}
        compact=[{k:v[k] for k in ('ticker','symbol','score','stop')} for v in raw['rows']]
        result=compare(compact,analyses,blocked,pointer['policy']['max_positions'])
        opening=session_clock.next_open(latest,now)
        timely=bool(raw['timely'] and opening is not None)
        record=dict(result,signal_day=latest,asof=now,issued_at=datetime.fromtimestamp(now,timezone.utc).isoformat(),timely=timely,
                    model_sha256=pointer['model_sha256'],baseline_signal_sha256=hashlib.sha256(raw_bytes).hexdigest(),
                    shared_rule_vetoes=sorted(blocked),analysis_packets=analyses,live_orders_enabled=False)
        events.atomic(ROOT/'preview.json',record)
        local=datetime.fromtimestamp(now,NY)
        # Freeze once at 09:15-09:29 New York time before next-open execution.
        target=ROOT/'forward'/('signals-'+latest+'.json')
        window=decision_window(latest,opening,now)
        if timely and window and not target.exists():events.atomic(target,record)
        previous_path=ROOT/'status.json'
        if previous_path.exists():
            previous=json.loads(previous_path.read_text())
            if previous.get('latest_session')==latest and previous.get('decision_dates')==len(list((ROOT/'forward').glob('signals-*.json'))):
                previous.update(updated_at=datetime.now(timezone.utc).isoformat(),preview_timely=timely,baseline_top=result['baseline_top'],news_top=result['news_top'],changed_symbols=[v['symbol'] for v in result['decisions'] if v['action']!='unchanged'],analysed_candidates=sum(v['coverage']=='analysed' for v in result['decisions']),unknown_candidates=sum(v['coverage']=='unknown' for v in result['decisions']))
                events.atomic(previous_path,previous);print(json.dumps(previous));return
        import numpy as np
        data=lab.load_data(pointer['items'])
        if data['days'][-1]!=latest:raise ValueError('Replay session does not match baseline session')
        if data['fresh']<.90*len(pointer['items']):
            events.atomic(ROOT/'status.json',{'status':'waiting_for_cache_coverage','live_orders_enabled':False});return
        scores=np.full(data['eligible'].shape,np.nan);baseline_scores=np.full_like(scores,np.nan);stops=np.full_like(scores,np.nan)
        index={d:i for i,d in enumerate(data['days'])};stocks={v['ticker']:j for j,v in enumerate(pointer['items'])}
        first=len(data['days'])-1;count=0
        for path in sorted((ROOT/'forward').glob('signals-*.json')):
            r=json.loads(path.read_text())
            if r['model_sha256']!=pointer['model_sha256']:raise ValueError('Mixed model versions')
            if not r['timely'] or r['signal_day'] not in index:continue
            i=index[r['signal_day']];first=min(first,i);count+=1
            for v in r['raw_rows']:baseline_scores[stocks[v['ticker']],i]=v['score'];stops[stocks[v['ticker']],i]=v['stop']
            for v in r['rows']:scores[stocks[v['ticker']],i]=v['score']
        policy=dict(pointer['policy']);policy['threshold']=0.
        args=(pointer['config']['horizon'],first,len(data['days'])-1,pointer['costs']['base'],policy,stops)
        enriched,trades,curve=lab.replay(data,scores,*args,liquidate_end=False)
        baseline,base_trades,_=lab.replay(data,baseline_scores,*args,liquidate_end=False)
        status={'updated_at':datetime.now(timezone.utc).isoformat(),'mode':'llm_selection_forward_diagnostic_only',
                'latest_session':latest,'decision_dates':count,'preview_timely':timely,'baseline_top':result['baseline_top'],'news_top':result['news_top'],
                'changed_symbols':[v['symbol'] for v in result['decisions'] if v['action']!='unchanged'],
                'analysed_candidates':sum(v['coverage']=='analysed' for v in result['decisions']),
                'unknown_candidates':sum(v['coverage']=='unknown' for v in result['decisions']),
                'news_portfolio':enriched,'matched_baseline_portfolio':baseline,'trades':trades,
                'return_difference_percentage_points':enriched['return_pct']-baseline['return_pct'],
                'live_orders_enabled':False,'broker_orders_enabled':False,'validation_passed':False,
                'limitations':['Heuristic score factors are experimental, not calibrated probabilities or returns',
                  'Bounded daily model requests give sparse coverage; missing interpretation stays unknown',
                  'Source quotes do not prove every inference or factual claim',
                  'Same rule vetoes, capital, cost and risk settings in both arms; daily-bar fills only',
                  'Preview is not a historical decision; only timely pre-open frozen records enter performance',
                  'No intraday news exits, broker orders, automatic model promotion or profitability claim']}
        events.atomic(ROOT/'status.json',status);events.atomic(ROOT/'equity.json',curve)
        print(json.dumps({k:v for k,v in status.items() if k not in ('trades','limitations')}),flush=True)

if __name__=='__main__':observe()
