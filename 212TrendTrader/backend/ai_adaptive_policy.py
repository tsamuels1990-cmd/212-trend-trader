"""Adaptive practice allocation and exits; scores are not return probabilities."""
from decimal import Decimal,ROUND_DOWN
import math
import statistics

DEFAULT={'base_risk_fraction':.0025,'trailing_atr_multiple':3.,'weak_signal_confirmations':2,
         'maturity_multiplier':.5,'max_drawdown':.10,'cash_buffer':.02,'max_weight':1.,
         'trailing_activation_r':1.,'minimum_allocation_gbp':5.,'max_quantity':100000.}


def positive(v):return isinstance(v,(float,int)) and math.isfinite(v) and v>0


def strength(score,scores):
    if not positive(score):return 0.
    values=[v for v in scores if isinstance(v,(float,int)) and math.isfinite(v)]
    if not values:return 0.
    percentile=sum(v<=score for v in values)/len(values)
    scale=statistics.median(abs(v) for v in values)
    magnitude=min(1.,score/max(scale,1e-8))
    return max(0.,min(1.,.5*(percentile+magnitude)))


def news_factor(decision):
    if not decision or decision.get('coverage')!='analysed':return .6
    if decision.get('action')=='avoid':return 0.
    if decision.get('action')=='demote':return .4
    if decision.get('action')=='promote':return 1.
    return .8


def atr_fraction(rows,period=14):
    if len(rows)<period+1:raise ValueError('Insufficient ATR history')
    tr=[]
    for prior,row in zip(rows[-period-1:-1],rows[-period:]):
        if not all(positive(row.get(k)) for k in ('h','l','c')) or not positive(prior.get('c')):raise ValueError('Invalid ATR history')
        tr.append(max(row['h']-row['l'],abs(row['h']-prior['c']),abs(row['l']-prior['c'])))
    value=statistics.mean(tr)/rows[-1]['c']
    if not positive(value):raise ValueError('Invalid ATR volatility')
    return value


def allocation(equity_gbp,cash_gbp,price_usd,usd_per_gbp,stop,score,scores,decision=None,drawdown=0.,policy=None):
    p=dict(DEFAULT);p.update(policy or {})
    if not all(positive(v) for v in (equity_gbp,cash_gbp,price_usd,usd_per_gbp,stop)):raise ValueError('Invalid sizing inputs')
    if not .02<=stop<=.08 or not 0<=drawdown<=1:raise ValueError('Invalid sizing risk')
    confidence=strength(score,scores);news=news_factor(decision)
    if confidence<=0 or news<=0 or drawdown>=p['max_drawdown']:return None
    risk=p['base_risk_fraction']*(.5+.5*confidence)*news*p['maturity_multiplier']*max(.25,1-drawdown/p['max_drawdown'])
    available=cash_gbp*(1-p['cash_buffer'])
    # Stop risk is a planning estimate; gaps can lose more than this amount.
    planned=min(available,equity_gbp*p['max_weight'],equity_gbp*risk/stop)
    if planned<p['minimum_allocation_gbp']:return None
    q=(Decimal(str(planned*usd_per_gbp))/Decimal(str(price_usd))).quantize(Decimal('.001'),rounding=ROUND_DOWN)
    q=min(q,Decimal(str(p['max_quantity'])))
    if q<=0:return None
    amount=float(q)*price_usd/usd_per_gbp
    return {'quantity':float(q),'planned_allocation_gbp':amount,'allocation_fraction':amount/equity_gbp,
            'planned_stop_risk_gbp':amount*stop,'risk_fraction':risk,'signal_strength':confidence,
            'news_multiplier':news,'equity_gbp':equity_gbp,'available_cash_gbp':cash_gbp,
            'usd_per_gbp':usd_per_gbp,'reference_price_usd':price_usd,
            'score_is_calibrated_probability':False}


def exit_decision(price,entry,peak,stop_fraction,atr,weak_count=0,news_avoid=False,drawdown=0.,policy=None,previous_stop=None):
    p=dict(DEFAULT);p.update(policy or {})
    if not all(positive(v) for v in (price,entry,peak,stop_fraction,atr)):raise ValueError('Invalid exit inputs')
    peak=max(peak,price);initial=entry*(1-stop_fraction)
    distance=min(.12,max(.02,p['trailing_atr_multiple']*atr))
    activated=peak>=entry*(1+p['trailing_activation_r']*stop_fraction)
    barrier=max(initial,peak*(1-distance)) if activated else initial
    if positive(previous_stop):barrier=max(barrier,previous_stop)
    reason=None
    if price<=initial:reason='STOP_SOFTWARE'
    elif news_avoid:reason='MATERIAL_NEGATIVE_NEWS'
    elif drawdown>=p['max_drawdown']:reason='ACCOUNT_DRAWDOWN'
    elif price<=barrier:reason='TRAILING_EXIT'
    elif weak_count>=p['weak_signal_confirmations']:reason='SIGNAL_WEAKENED'
    return {'exit_reason':reason,'high_water_price':peak,'software_stop_price':barrier,
            'trailing_active':activated,'trailing_distance':distance,'fixed_holding_period':False}
