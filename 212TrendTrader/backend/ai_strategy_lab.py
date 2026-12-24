"""Bounded offline strategy comparison and frozen forward observations. NO BROKER CLIENT."""
import os
os.environ.setdefault('OPENBLAS_NUM_THREADS','1')
os.environ.setdefault('OMP_NUM_THREADS','1')
import argparse
from collections import Counter
from datetime import datetime, timezone
import fcntl
import gzip
import hashlib
import json
from pathlib import Path
import pickle
import time
import numpy as np
import ai_broad_research as b

ROOT=b.AI/'runtime/strategy-lab'
FEATURE_INDEX=list(range(12))+[12,13,17,18,16]
COSTS={'base':.0025,'double_execution':.0035,'severe':.0055}
POLICY={'seed':1000.,'max_positions':3,'max_weight':.25,'risk_fraction':.0025,
        'max_drawdown':.05,'stop_cooldown_sessions':5,'min_score_return':.002}
LIMITATIONS=[
 'Current selected listings and revised adjusted history; survivorship and selection bias remain',
 'Previous historical terminal dates were already inspected; this is development evidence, not a fresh holdout',
 'USD diagnostic account; FX/spread costs are assumptions, not executable broker quotes or GBP exchange-rate returns',
 'Daily OHLC stops and matched benchmark close on exit day approximate intraday execution',
 'ISIN/corporate actions, sectors, earnings and broker fill validation remain incomplete',
 'No sector diversification claim; missing or discontinuous held prices invalidate a replay',
 'No real orders, broker paper orders or automatic promotion; forward diagnostic results use revised daily bars']

def stamp():return datetime.now(timezone.utc).isoformat()

def point_in_time_row(by,symbol,i):
    try:b.validate_window(by[symbol][i-60:i+1])
    except ValueError:return None
    return b.d.point(by,symbol,i)

def load_data(items):
    history=json.loads((b.AI/'runtime/daily/history.json').read_text())
    spy=history['data']['SPY'];days=[r['day'] for r in spy['rows']]
    n,t=len(items),len(days);first=max(200,t-262)
    prices=np.full((n,t,6),np.nan);features=np.full((n,t,17),np.nan)
    stops=np.full((n,t),np.nan);eligible=np.zeros((n,t),dtype=bool)
    benchmark=np.array([[r[k] for k in ('o','h','l','c')] for r in spy['rows']])
    errors=[];hashes={};fresh=0
    for j,item in enumerate(items):
        ticker,symbol=item['ticker'],item['symbol']
        path=b.ROOT/'cache'/(hashlib.sha256(ticker.encode()).hexdigest()+'.json.gz')
        try:
            raw=path.read_bytes();stock=json.loads(gzip.decompress(raw))
            identity=stock.get('identity',{})
            if identity.get('symbol','').upper()!=symbol.upper() or identity.get('currency')!='USD':
                raise ValueError('Cached identity mismatch')
            hashes[ticker]=hashlib.sha256(raw).hexdigest()
            if stock['rows'][-1]['day']==days[-1]:fresh+=1
            b.d.SECTORS[symbol]='SPY'
            aligned,by=b.d.align({'data':{'SPY':spy,symbol:stock}})
            rows=by[symbol]
            for i,r in enumerate(rows):
                if r is not None:prices[j,i]=[r[k] for k in ('o','h','l','c','v','dollar_volume')]
            for i in range(first,t):
                # Eligibility never inspects a future price or outcome.
                row=point_in_time_row(by,symbol,i)
                if row is None:continue
                features[j,i]=np.asarray(row['x'])[FEATURE_INDEX]
                stops[j,i]=row['stop']
                eligible[j,i]=bool(row['liquid'] and row['regime'])
        except (OSError,ValueError,KeyError) as exc:errors.append({'ticker':ticker,'error':str(exc)})
        if (j+1)%50==0:print(json.dumps({'loaded_listings':j+1,'of':n}),flush=True)
    return dict(days=days,items=items,prices=prices,x=features,stops=stops,eligible=eligible,
                spy=benchmark,first=first,hashes=hashes,errors=errors,fresh=fresh)

def label_data(data,horizon):
    p=data['prices'];n,t=p.shape[:2]
    y=np.full((n,t),np.nan);ends=np.full((n,t),-1,dtype=int)
    for i in range(data['first'],t-horizon):
        for j in range(n):
            if not np.isfinite(data['x'][j,i]).all():continue
            window=p[j,i:i+horizon+1]
            if not np.isfinite(window).all():continue
            if np.max(np.abs(window[1:,3]/window[:-1,3]-1))>.50:continue
            cost=b.d.POLICY['cost'];entry=p[j,i+1,0]*(1+cost)
            barrier=entry*(1-data['stops'][j,i])/(1-cost)
            exit_price=p[j,i+horizon,3]
            for k in range(i+1,i+horizon+1):
                if p[j,k,0]<=barrier:exit_price=p[j,k,0];break
                if p[j,k,2]<=barrier:exit_price=barrier;break
            market=data['spy'][i+horizon,3]/data['spy'][i+1,0]-1
            y[j,i]=exit_price*(1-cost)/entry-1-market;ends[j,i]=i+horizon
    return y,ends

def ranked_labels(y):
    from scipy.stats import rankdata
    result=np.full_like(y,np.nan)
    for i in range(y.shape[1]):
        good=np.isfinite(y[:,i]);count=int(good.sum())
        if count>=10:result[good,i]=(rankdata(y[good,i])-.5)/count-.5
    return result

def fit(data,labels,ends,before,config):
    if config['kind'] in ('momentum','reversal','cash'):return None
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    from sklearn.linear_model import Ridge
    from sklearn.ensemble import HistGradientBoostingRegressor
    mask=np.isfinite(labels)&(ends<before)&(ends>=0)&data['eligible']
    if int(mask.sum())<500:raise ValueError('Too few purged training rows')
    y=ranked_labels(np.where(data['eligible'],labels,np.nan)) if config['kind'].endswith('_rank') else labels
    mask &= np.isfinite(y)
    x=data['x'][mask];target=y[mask]
    if config['kind']=='boost_rank':
        model=HistGradientBoostingRegressor(max_iter=60,max_leaf_nodes=7,min_samples_leaf=60,
                  learning_rate=.05,l2_regularization=10.,early_stopping=False,random_state=212)
    else:model=make_pipeline(StandardScaler(),Ridge(alpha=100.))
    model.fit(x,target)
    return model

def entry_eligibility(data,config):
    gate=config.get('market_gate','market_sma200')
    if gate=='market_sma200':return data['eligible'].copy()
    if gate!='stock_strength_v1':raise ValueError('Unknown entry market gate')
    x=data['x']
    # Bear-market exceptions need complete, liquid, individually strong stocks.
    # Features: return5, SMA60 distance, relative20 vs SPY, log dollar volume.
    strong=(np.isfinite(x).all(axis=2) & (x[:,:,1]>0) & (x[:,:,7]>0)
            & (x[:,:,16]>0) & (x[:,:,9]>=np.log(b.d.POLICY['min_dollar_volume'])))
    return data['eligible'] | strong

def predict(data,config,model,start,end):
    x=data['x'];result=np.full(x.shape[:2],np.nan)
    valid=entry_eligibility(data,config)
    valid[:,:start]=False;valid[:,end+1:]=False
    if config['kind']=='cash':return result
    if config['kind']=='momentum':result[valid]=(x[:,:,3]-x[:,:,1])[valid]
    elif config['kind']=='reversal':result[valid]=-x[:,:,1][valid]
    else:
        if valid.any():result[valid]=model.predict(x[valid])
    # Scores are research rankings, never expected guaranteed returns.
    result[~np.isfinite(result)]=np.nan
    return result

def replay(data,scores,horizon,start,end,cost,policy=None,stop_override=None,liquidate_end=True):
    cfg=dict(POLICY);cfg.update(policy or {})
    cash=ref_cash=cfg['seed'];positions=[];cooldown={};trades=[]
    equity=peak=cfg['seed'];drawdown=0.;halted=False;errors=0;curve=[]
    prices=data['prices'];spy=data['spy'];end=min(end,len(data['days'])-1)
    threshold=cfg.get('threshold',0.)
    def close(pos,price,day,reason):
        nonlocal cash,ref_cash
        proceeds=pos['quantity']*price*(1-cost);cash+=proceeds
        ref_cash+=pos['ref_quantity']*spy[day,3]*(1-cost)
        trades.append({'ticker':data['items'][pos['j']]['ticker'],'signal_day':data['days'][pos['signal']],
                       'entry_day':data['days'][pos['entry_i']],'exit_day':data['days'][day],
                       'profit':proceeds-pos['invested'],'reason':reason})
        if reason.startswith('STOP'):cooldown[pos['j']]=day+cfg['stop_cooldown_sessions']
    for i in range(start+1,end+1):
        prior_equity=equity
        if not halted and len(positions)<cfg['max_positions']:
            occupied={p['j'] for p in positions}
            candidates=[j for j in range(len(data['items'])) if
                j not in occupied and i>cooldown.get(j,-1) and np.isfinite(scores[j,i-1]) and scores[j,i-1]>threshold]
            candidates.sort(key=lambda j:(-scores[j,i-1],data['items'][j]['ticker']))
            for j in candidates:
                if len(positions)>=cfg['max_positions']:break
                row=prices[j,i];previous=prices[j,i-1]
                if not np.isfinite(row[0]) or not np.isfinite(previous[3]):
                    errors+=1;continue
                # Next-open eligibility uses the preceding close, never this day's close.
                if abs(row[0]/previous[3]-1)>.50:errors+=1;continue
                stop=float(stop_override[j,i-1] if stop_override is not None else data['stops'][j,i-1])
                if not np.isfinite(stop) or not .02<=stop<=.08:errors+=1;continue
                weight=min(cfg['max_weight'],cfg['risk_fraction']/stop)
                invested=min(cash,prior_equity*weight)
                if invested<=0:continue
                entry=row[0]*(1+cost)
                positions.append(dict(j=j,signal=i-1,entry_i=i,due=i+horizon-1,invested=invested,
                    quantity=invested/entry,ref_quantity=invested/(spy[i,0]*(1+cost)),
                    barrier=entry*(1-stop)/(1-cost),last_close=previous[3]))
                cash-=invested;ref_cash-=invested
        remaining=[]
        for pos in positions:
            j=pos['j'];row=prices[j,i];bad=not np.isfinite(row).all()
            discontinuity=not bad and abs(row[3]/pos['last_close']-1)>.50
            price=reason=None
            if bad or discontinuity:
                errors+=1;price=pos['last_close'];reason='INVALID_DATA'
            elif halted:price=row[0];reason='DRAWDOWN_EXIT'
            elif row[0]<=pos['barrier']:price=row[0];reason='STOP_GAP'
            elif row[2]<=pos['barrier']:price=pos['barrier'];reason='STOP'
            elif i>=pos['due']:price=row[3];reason='HORIZON'
            elif i==end and liquidate_end:price=row[3];reason='WINDOW_END'
            if price is not None:close(pos,price,i,reason)
            else:pos['last_close']=row[3];remaining.append(pos)
        positions=remaining
        equity=cash+sum(p['quantity']*p['last_close']*(1-cost) for p in positions)
        peak=max(peak,equity);drawdown=max(drawdown,1-equity/peak)
        if drawdown>=cfg['max_drawdown']:halted=True
        curve.append({'day':data['days'][i],'equity':equity})
    matched=ref_cash+sum(p['ref_quantity']*spy[end,3]*(1-cost) for p in positions)
    full_market=spy[end,3]*(1-cost)/(spy[start+1,0]*(1+cost))-1 if end>start else 0.
    result={'return_pct':(equity/cfg['seed']-1)*100,'equity':equity,
            'matched_benchmark_pct':(matched/cfg['seed']-1)*100,
            'excess_pct':(equity-matched)/cfg['seed']*100,
            'buy_hold_spy_pct':full_market*100,'max_drawdown_pct':drawdown*100,
            'trades':len(trades),'wins':int(sum(p['profit']>0 for p in trades)),
            'data_errors':errors,'halted':bool(halted),'cost_per_side':cost,'open_positions':len(positions)}
    return result,trades,curve

def diagnostics(scores,y,start,end):
    correlations=[];errors=[];baseline=[]
    for i in range(start,end+1):
        good=np.isfinite(scores[:,i])&np.isfinite(y[:,i])
        if good.sum()<10:continue
        from scipy.stats import spearmanr
        a=scores[good,i];z=y[good,i]
        if np.std(a)>0 and np.std(z)>0:correlations.append(float(spearmanr(a,z).statistic))
    return {'mean_daily_rank_correlation':float(np.mean(correlations)) if correlations else None,
            'rank_correlation_sessions':len(correlations)}

def evaluate(data,config,model,start,end,labels):
    scores=predict(data,config,model,start,end)
    policy={'threshold':POLICY['min_score_return'] if config['kind']=='ridge_return' else 0.}
    scenarios={name:replay(data,scores,config['horizon'],start,end,cost,policy)[0] for name,cost in COSTS.items()}
    return {'start':data['days'][start],'end':data['days'][end],'scenarios':scenarios,
            'prediction_diagnostics':diagnostics(scores,labels,start,end-config['horizon'])}

def gates(folds):
    reasons=[]
    if sum(f['scenarios']['base']['trades'] for f in folds)<20:reasons.append('Fewer than 20 validation trades')
    for f in folds:
        for name in ('base','double_execution'):
            r=f['scenarios'][name]
            if r['return_pct']<=0 or r['excess_pct']<=0:reasons.append('Return/excess not positive in each base and stressed fold')
            if r['max_drawdown_pct']>5 or r['data_errors']:reasons.append('Drawdown or price-data gate')
    return sorted(set(reasons))

def run():
    ROOT.mkdir(parents=True,exist_ok=True)
    with (ROOT/'experiment.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        pointer=json.loads((b.ROOT/'latest-training.json').read_text())
        source=Path(pointer['directory'])
        manifest=json.loads((source/'manifest.json').read_text())
        items=[{'ticker':r['ticker'],'symbol':r['symbol']} for r in manifest['listings']]
        output=ROOT/datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ');output.mkdir()
        config_record={'created_at':stamp(),'source_training':str(source),'items':items,'policy':POLICY,
                       'costs':COSTS,'models':['momentum','reversal','ridge_return','ridge_rank','boost_rank'],
                       'horizons':[5,10],'selection':'Validation folds only; worst stressed excess, then mean base excess',
                       'terminal_status':'Reused development diagnostic, never independent holdout',
                       'live_orders_enabled':False}
        b.d.atomic(output/'preregistered.json',config_record)
        data=load_data(items);first=data['first'];last=len(data['days'])-11
        eligible=np.arange(first,last+1);a,c,e=[int(len(eligible)*v) for v in (.55,.70,.85)]
        folds=[(int(eligible[a]),int(eligible[c-1])),(int(eligible[c]),int(eligible[e-1]))]
        diagnostic=(int(eligible[e]),len(data['days'])-1)
        results=[];label_cache={h:label_data(data,h) for h in (5,10)}
        for horizon in (5,10):
            y,ends=label_cache[horizon]
            for kind in config_record['models']:
                config={'kind':kind,'horizon':horizon};evaluated=[]
                for start,end in folds:
                    model=fit(data,y,ends,start,config)
                    evaluated.append(evaluate(data,config,model,start,end,y))
                blockers=gates(evaluated)
                result={'config':config,'folds':evaluated,'blockers':blockers}
                results.append(result);b.d.atomic(output/'progress.json',{'completed':results})
                print(json.dumps({'tested':config,'blockers':blockers}),flush=True)
        def key(r):
            return (not r['blockers'],min(f['scenarios']['double_execution']['excess_pct'] for f in r['folds']),
                    np.mean([f['scenarios']['base']['excess_pct'] for f in r['folds']]))
        chosen=max(results,key=key);config=chosen['config'];y,ends=label_cache[config['horizon']]
        diagnostic_model=fit(data,y,ends,diagnostic[0],config)
        terminal=evaluate(data,config,diagnostic_model,*diagnostic,y)
        diagnostic_blockers=gates([terminal])
        # Freeze a research model even if rejected, explicitly exploratory and never trade-approved.
        frozen=fit(data,y,ends,len(data['days']),config)
        raw=pickle.dumps(frozen);(output/'frozen-model.pkl').write_bytes(raw)
        frozen_pointer={'directory':str(output),'model_sha256':hashlib.sha256(raw).hexdigest(),'config':config,
                        'items':items,'frozen_at':stamp(),'trained_through':data['days'][-1],
                        'code_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                        'session_clock_sha256':hashlib.sha256(Path(__file__).with_name('ai_session_clock.py').read_bytes()).hexdigest(),
                        'validation_passed':not chosen['blockers'] and not diagnostic_blockers,
                        'validation_folds_passed':not chosen['blockers'],'diagnostic_blockers':diagnostic_blockers,'mode':'exploratory_forward_diagnostic',
                        'live_orders_enabled':False,'policy':POLICY,'costs':COSTS}
        report={'created_at':stamp(),'candidates':results,'selected':chosen,'historical_diagnostic':terminal,
                'historical_diagnostic_is_independent':False,'frozen_research_model':frozen_pointer,
                'activated_for_trading':False,'live_orders_enabled':False,'limitations':LIMITATIONS,
                'source_hashes':data['hashes'],'load_errors':data['errors'],'feature_names':
                b.d.PRICE_FEATURES+['market_return5','market_return20','market_volatility20','market_sma200_distance','relative_market20']}
        b.d.atomic(output/'report.json',report);b.d.atomic(ROOT/'current-experiment.json',frozen_pointer)
        print(json.dumps({'directory':str(output),'chosen':config,'blockers':chosen['blockers'],
                          'historical_diagnostic':terminal,'live_orders_enabled':False}),flush=True)
        return output

def observe():
    import ai_session_clock as session_clock
    if not (ROOT/'current-experiment.json').exists():return
    with (ROOT/'observe.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return
        pointer=json.loads((ROOT/'current-experiment.json').read_text());output=Path(pointer['directory'])
        if hashlib.sha256(Path(__file__).read_bytes()).hexdigest()!=pointer['code_sha256']:
            raise ValueError('Frozen experiment source changed; explicit new comparison required')
        if pointer.get('session_clock_sha256')!=hashlib.sha256(Path(session_clock.__file__).read_bytes()).hexdigest():
            raise ValueError('Session clock source changed; review required')
        history=json.loads((b.AI/'runtime/daily/history.json').read_text())
        latest=history['latest_day'];record_path=output/'forward'/('signals-'+latest+'.json')
        status_path=output/'forward-status.json'
        if record_path.exists():
            existing=json.loads(record_path.read_text())
            # Nothing can settle until a later completed market session.
            if (output/'last-observed-session.txt').exists() and (output/'last-observed-session.txt').read_text()==latest:return
        data=load_data(pointer['items'])
        if data['fresh']<.90*len(pointer['items']):
            b.d.atomic(status_path,{'updated_at':stamp(),'status':'waiting_for_current_cache_coverage',
                'fresh_listings':data['fresh'],'required':int(np.ceil(.90*len(pointer['items']))),'latest_session':latest,'live_orders_enabled':False})
            return
        raw=(output/'frozen-model.pkl').read_bytes()
        if hashlib.sha256(raw).hexdigest()!=pointer['model_sha256']:raise ValueError('Frozen model checksum mismatch')
        model=pickle.loads(raw);i=len(data['days'])-1
        if not record_path.exists():
            score=predict(data,pointer['config'],model,i,i)
            timely=session_clock.timely(latest,time.time())
            rows=[{'ticker':item['ticker'],'symbol':item['symbol'],'score':float(score[j,i]),
                   'stop':float(data['stops'][j,i]),'features':data['x'][j,i].tolist()}
                  for j,item in enumerate(pointer['items']) if np.isfinite(score[j,i])]
            b.d.atomic(record_path,{'signal_day':latest,'issued_at':stamp(),'timely':timely,'rows':rows,
                    'model_sha256':pointer['model_sha256'],'market_gate':pointer['config'].get('market_gate','market_sma200'),
                    'selection_diagnostics':{'fresh_listings':data['fresh'],'eligible_listings':int(entry_eligibility(data,pointer['config'])[:,i].sum()),'scored_listings':len(rows)},'live_orders_enabled':False})
        scores=np.full(data['eligible'].shape,np.nan);stops=np.full_like(scores,np.nan)
        index={day:k for k,day in enumerate(data['days'])};stocks={v['ticker']:j for j,v in enumerate(pointer['items'])}
        first=i;observations=0;late=0
        for path in sorted((output/'forward').glob('signals-*.json')):
            rec=json.loads(path.read_text());day=rec['signal_day']
            if rec['model_sha256']!=pointer['model_sha256']:raise ValueError('Mixed forward models')
            if not rec['timely']:late+=1;continue
            if day not in index:continue
            k=index[day];first=min(first,k);observations+=1
            for row in rec['rows']:
                j=stocks[row['ticker']];scores[j,k]=row['score'];stops[j,k]=row['stop']
        cfg=pointer['config'];policy=dict(pointer['policy']);policy.update({'threshold':POLICY['min_score_return'] if cfg['kind']=='ridge_return' else 0.})
        result,trades,curve=replay(data,scores,cfg['horizon'],first,i,pointer['costs']['base'],policy,stops,liquidate_end=False)
        status={'updated_at':stamp(),'mode':'frozen_forward_daily_bar_diagnostic','latest_session':latest,
                'signal_dates':observations,'late_signal_dates_excluded':late,'model_sha256':pointer['model_sha256'],
                'validation_passed':pointer['validation_passed'],'portfolio':result,'trades':trades,
                'live_orders_enabled':False,'limitations':LIMITATIONS}
        b.d.atomic(status_path,status);b.d.atomic(output/'forward-equity.json',curve)
        (output/'last-observed-session.txt').write_text(latest)
        print(json.dumps(status),flush=True)

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=['compare','observe'])
    args=parser.parse_args()
    if args.action=='compare':run()
    else:observe()
