"""Collect only missing mapped train weather hours. Preview unless --commit."""
import argparse
import time
from collections import defaultdict
from datetime import timedelta
import pandas as pd
from database import get_connection
import collect_weather as cw

SQL = '''WITH required AS (
 SELECT l.WeatherLocationID, CAST(TRUNC(m.ScheduledArrival,'HH24') AS TIMESTAMP) ts
 FROM TRAIN_MOVEMENTS m JOIN WEATHER_LOCATIONS l ON l.StationCode=m.LocationCode
 WHERE m.ScheduledArrival IS NOT NULL
 UNION
 SELECT l.WeatherLocationID, CAST(TRUNC(m.ScheduledDeparture,'HH24') AS TIMESTAMP) ts
 FROM TRAIN_MOVEMENTS m JOIN WEATHER_LOCATIONS l ON l.StationCode=m.LocationCode
 WHERE m.ScheduledDeparture IS NOT NULL
)
SELECT l.WeatherLocationID,l.StationCode,l.StationName,l.StationLatitude,
 l.StationLongitude,l.WeatherLatitude,l.WeatherLongitude,l.Elevation,r.ts
FROM required r JOIN WEATHER_LOCATIONS l ON l.WeatherLocationID=r.WeatherLocationID
WHERE NOT EXISTS (SELECT 1 FROM WEATHER w WHERE w.WeatherLocationID=r.WeatherLocationID AND w.WeatherTimestamp=r.ts)
ORDER BY l.StationCode,r.ts'''
COLS = ['WeatherLocationID','StationCode','StationDesc','StationLatitude','StationLongitude','WeatherLatitude','WeatherLongitude','Elevation','WeatherTimestamp']

def plan(rows, batch_size, days):
    groups = defaultdict(set)
    for row in rows:
        day = row[-1].date()
        groups[day - timedelta(days=day.toordinal() % days)].add(row[1])
    for start, codes in sorted(groups.items()):
        end = start + timedelta(days=days-1)
        relevant = [r for r in rows if start <= r[-1].date() <= end]
        start = min(r[-1].date() for r in relevant)
        end = max(r[-1].date() for r in relevant)
        codes = sorted(codes)
        for i in range(0,len(codes),batch_size):
            selected = set(codes[i:i+batch_size])
            yield start.isoformat(),end.isoformat(),[r for r in relevant if r[1] in selected]

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--commit',action='store_true')
    p.add_argument('--station-batch',type=int,default=25)
    p.add_argument('--days-per-request',type=int,default=7)
    p.add_argument('--pause',type=float,default=2)
    p.add_argument('--limit',type=int,default=0,help='Maximum batches; 0 means all')
    a=p.parse_args()
    if not 1<=a.station_batch<=25 or not 1<=a.days_per_request<=7 or a.pause<0 or a.limit<0:
        p.error('Invalid batch, day, pause or limit setting')
    conn=get_connection()
    try:
        conn.autocommit=False
        with conn.cursor() as cur:
            cur.execute(SQL)
            rows=cur.fetchall()
        jobs=list(plan(rows,a.station_batch,a.days_per_request))
        print(f'Missing hours: {len(rows)} | Stations: {len({r[1] for r in rows})} | Batches: {len(jobs)}')
        if not a.commit:
            print('PREVIEW ONLY: no API requests or database writes. Add --commit to collect.')
            return 0
        import openmeteo_requests
        client=openmeteo_requests.Client()
        written=0
        for i,(start,end,needed) in enumerate(jobs[:a.limit or None],1):
            df=pd.DataFrame(needed,columns=COLS)
            batch=df.drop_duplicates('StationCode').copy()
            for col in ['StationLatitude','StationLongitude','WeatherLatitude','WeatherLongitude','Elevation']:
                batch[col]=batch[col].astype(float)
            print(f'Batch {i}/{len(jobs)}: {start}..{end} | {len(batch)} stations | {len(needed)} required hours',flush=True)
            responses=cw.fetch_batch(client,batch,start,end)
            frame,problems=cw.build_frames(batch,responses)
            if problems or frame.empty:
                raise RuntimeError(f'Invalid response: {problems}')
            clean,warnings,errors,_=cw.check_weather(frame,batch.StationCode.tolist(),start,end)
            for message in warnings+errors: print(message)
            stored=batch.set_index('StationCode')
            for code,part in clean.groupby('StationCode'):
                for field,tolerance in cw.LOCATION_FIELDS:
                    if not all(cw.close_enough(stored.loc[code,field],v,tolerance) for v in part[field]):
                        raise RuntimeError(f'Mapping mismatch: {code} {field}')
            keys=df[['StationCode','WeatherTimestamp']].copy()
            keys['WeatherTimestamp']=pd.to_datetime(keys['WeatherTimestamp'],utc=True)
            target=clean.merge(keys,on=['StationCode','WeatherTimestamp'],how='inner',validate='one_to_one')
            if len(target)!=len(needed):
                raise RuntimeError(f'Incomplete required coverage: {len(target)}/{len(needed)}; batch not written')
            mapping=dict(zip(batch.StationCode,batch.WeatherLocationID))
            count,failures=cw.write_weather(conn,target,mapping,repair_only=True)
            written+=count
            print(f'Committed batch rows: {count} | Total: {written}',flush=True)
            if failures: raise RuntimeError('; '.join(failures))
            if i<len(jobs): time.sleep(a.pause)
        with conn.cursor() as cur:
            cur.execute(SQL)
            remaining=len(cur.fetchall())
        print(f'Rows processed: {written} | Missing hours remaining: {remaining}')
        return int(remaining!=0)
    finally:
        conn.close()

if __name__=='__main__':
    raise SystemExit(main())
