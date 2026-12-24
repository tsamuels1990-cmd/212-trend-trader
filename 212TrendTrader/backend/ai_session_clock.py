"""Read-only regular US session clock from fresh, identity-checked broker metadata."""
from datetime import datetime,timezone
from zoneinfo import ZoneInfo
from pathlib import Path
import json,math
ROOT=Path('/home/tsamuels1990/212-ai-research/runtime/t212-demo')
HOST='https://demo.trading212.com/api/v0'
NY=ZoneInfo('America/New_York')

def next_open(signal_day,now,root=ROOT):
    try:
        datetime.strptime(signal_day,'%Y-%m-%d')
        docs=[json.loads((root/name).read_text()) for name in ('demo-instruments.json','demo-exchanges.json')]
        if any(d.get('host')!=HOST or not 0<=now-d.get('received_at',0)<=3600 for d in docs):return None
        items=[v for v in docs[0]['data'] if v.get('ticker')=='AAPL_US_EQ' and v.get('isin')=='US0378331005' and v.get('currencyCode')=='USD']
        if len(items)!=1:return None
        schedules=[s for e in docs[1]['data'] for s in e.get('workingSchedules',[]) if s.get('id')==items[0]['workingScheduleId']]
        if len(schedules)!=1:return None
        rows=[]
        for v in schedules[0]['timeEvents']:
            dt=datetime.fromisoformat(v['date'].replace('Z','+00:00'))
            if dt.tzinfo is None:return None
            rows.append((dt.timestamp(),v['type']))
        rows.sort();sessions=[]
        for i,(start,kind) in enumerate(rows[:-1]):
            if kind=='OPEN':
                end=rows[i+1][0]
                if not 0<end-start<=8*3600:return None
                sessions.append((datetime.fromtimestamp(start,NY).date().isoformat(),start,end))
        # Never skip a missed opening to reclassify a stale signal as timely.
        previous=[v for v in sessions if v[0]==signal_day]
        following=[v for v in sessions if v[0]>signal_day]
        if len(previous)!=1 or not following:return None
        day,start,end=min(following,key=lambda v:v[1])
        if not previous[0][2]<=now<start:return None
        return start
    except (OSError,ValueError,KeyError,TypeError,OverflowError):return None

def timely(signal_day,now,root=ROOT):
    return next_open(signal_day,now,root) is not None
