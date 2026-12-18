"""Read-only local Streamlit dashboard for the approved Irish Rail EDA cohort."""
from pathlib import Path
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "trains" / "transformed"
CSV_PATH = DATA / "rail_weather_eda.csv"
APPROVED = DATA / "train_movements_2026-06-17_to_2026-12-16_selected.csv"
CODES = ["P222", "A205", "A212", "D910", "D810", "A714", "A213", "A111"]
KEYS = ["train_code", "train_date", "origin", "destination", "location_order"]
TIMES = [f"{kind}_{event}" for kind in ("scheduled", "expected", "actual")
         for event in ("arrival", "departure")]
FACTORS = {
    "temperature": ("Temperature (°C)", [-np.inf, 0, 5, 10, 15, 20, np.inf], "#DC8A28"),
    "rainfall": ("Rainfall (mm)", [-np.inf, 0, 0.5, 2, 5, np.inf], "#2878BD"),
    "humidity": ("Humidity (%)", [0, 40, 60, 80, 90, 100], "#8555B0"),
    "wind_speed": ("Wind speed (km/h)", [-np.inf, 15, 30, 45, 60, np.inf], "#39A875"),
    "wind_gust": ("Wind gusts (km/h)", [-np.inf, 20, 40, 60, 80, np.inf], "#946C45"),
    "snowfall": ("Snowfall (cm)", [-np.inf, 0, 0.1, 0.5, 1, np.inf], "#41BBCD"),
}
PRIMARY = "#176B87"
SECONDARY = "#DB7134"
COUNT_SQL = """SELECT 'TRAIN_SERVICES',COUNT(*) FROM TRAIN_SERVICES UNION ALL
SELECT 'TRAIN_MOVEMENTS',COUNT(*) FROM TRAIN_MOVEMENTS UNION ALL
SELECT 'WEATHER_LOCATIONS',COUNT(*) FROM WEATHER_LOCATIONS UNION ALL
SELECT 'WEATHER',COUNT(*) FROM WEATHER"""

def load_csv(path, modified):
    return pd.read_csv(path, dtype={"train_code": str, "location_code": str}), None

def load_oracle():
    # Reuse the exact SELECT from the previously tested local exporter.
    from export_rail_weather_eda import SQL
    from database import get_connection
    if not APPROVED.exists():
        raise FileNotFoundError("The approved transformed movement file is needed to identify the historical cohort.")
    approved = pd.read_csv(APPROVED, usecols=["TrainCode","TrainDate","Origin","Destination","LocationOrder"],
                           dtype={"TrainCode": str}).rename(columns=dict(zip(
                               ["TrainCode","TrainDate","Origin","Destination","LocationOrder"], KEYS)))
    approved["train_date"] = pd.to_datetime(approved.train_date).dt.strftime("%Y-%m-%d")
    if approved.duplicated(KEYS).any():
        raise ValueError("Duplicate approved movement identities.")
    conn = get_connection()
    try:
        conn.autocommit = False
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(COUNT_SQL)
            totals = dict(cur.fetchall())
            cur.arraysize = 1000
            cur.execute(SQL)
            cols = [c[0].lower() for c in cur.description]
            result = pd.DataFrame(cur.fetchall(), columns=cols)
        result["train_date"] = pd.to_datetime(result.train_date).dt.strftime("%Y-%m-%d")
        result = result.merge(approved, on=KEYS, how="inner", validate="one_to_one")
        if len(result) != len(approved):
            raise ValueError(f"Only {len(result):,}/{len(approved):,} approved movement keys were returned.")
        return result, totals
    finally:
        try:
            conn.rollback()
        finally:
            conn.close()

def prepare(raw):
    d = raw.copy()
    d.columns = [c.lower() for c in d.columns]
    missing = set(["service_id","train_code","train_date","origin","destination",
                   "location_order","location_code","location_name","location_type",
                   "arrival_weather_id","departure_weather_id"] + TIMES +
                  [f"{side}_{f}" for side in ("arrival","departure") for f in FACTORS]) - set(d.columns)
    if missing:
        raise ValueError(f"Missing columns: {', '.join(sorted(missing))}")
    if d.duplicated(["service_id","location_order"]).any():
        raise ValueError("Duplicate service/location-order pair.")
    d["train_date"] = pd.to_datetime(d.train_date, errors="raise").dt.normalize()
    for c in TIMES:
        d[c] = pd.to_datetime(d[c], errors="coerce", utc=True)
    for f in FACTORS:
        for side in ("arrival","departure"):
            c = f"{side}_{f}"
            d[c] = pd.to_numeric(d[c], errors="coerce")
    d["location_type"] = d.location_type.str.strip().str.upper()
    d["location_name"] = d.location_name.fillna(d.location_code)
    d["route"] = d.origin + " → " + d.destination
    d["arrival_delay_min"] = (d.actual_arrival - d.scheduled_arrival).dt.total_seconds()/60
    d["departure_delay_min"] = (d.actual_departure - d.scheduled_departure).dt.total_seconds()/60
    return d.sort_values(["service_id","location_order"]).reset_index(drop=True)

def analysis(d):
    stops = d[d.location_type.isin(["O","S","D"])].copy()
    stops["train_delay"] = stops.arrival_delay_min.where(stops.location_type.ne("O"), stops.departure_delay_min)
    for f in FACTORS:
        stops[f] = stops[f"arrival_{f}"].where(stops.location_type.ne("O"), stops[f"departure_{f}"])
    end = d.groupby("service_id", sort=False).tail(1).copy()
    end = end[end.location_type.eq("D") & end.location_name.str.strip().str.casefold().eq(
        end.destination.str.strip().str.casefold()) & end.arrival_delay_min.notna()].copy()
    end["late"] = end.arrival_delay_min > 5
    g = stops.groupby("service_id", sort=False)
    for c in ["location_code","location_name","location_type","actual_departure",
              "scheduled_departure","departure_delay_min"]:
        stops["prev_"+c] = g[c].shift(1)
    actual = (stops.actual_arrival - stops.prev_actual_departure).dt.total_seconds()/60
    scheduled = (stops.scheduled_arrival - stops.prev_scheduled_departure).dt.total_seconds()/60
    pair = stops.location_type.isin(["S","D"]) & stops.prev_location_type.isin(["O","S"])
    valid = pair & actual.gt(0) & scheduled.gt(0)
    segments = stops[valid].copy()
    segments["delay_gain_min"] = actual[valid] - scheduled[valid]
    segments["month"] = segments.train_date.dt.to_period("M").astype(str)
    segments["day_group"] = np.where(segments.train_date.dt.dayofweek >= 5,"Weekend","Weekday")
    return stops, end, segments, int((pair & ~valid).sum())

def weather_summary(segments, factor):
    label, bins, _ = FACTORS[factor]
    temp = segments.dropna(subset=[factor, "delay_gain_min"]).copy()
    temp["condition"] = pd.cut(temp[factor], bins, include_lowest=True)
    out = temp.groupby("condition", observed=True).delay_gain_min.agg(
        observations="size", average="mean", typical="median").reset_index()
    out = out[out.observations >= 10].copy()
    out["condition"] = out.condition.astype(str)
    return out

def matched_summary(segments):
    temp = segments.dropna(subset=["rainfall","delay_gain_min"]).copy()
    temp["condition"] = np.where(temp.rainfall > 0,"wet","dry")
    keys = ["train_code","origin","destination","prev_location_code","location_code","month","day_group"]
    p = temp.groupby(keys+["condition"], observed=True).delay_gain_min.agg(
        observations="size", typical="median").unstack("condition")
    if p.empty or not {"wet","dry"}.issubset(p.columns.get_level_values(1)):
        return pd.DataFrame(columns=["train_code","groups","difference"])
    p = p[(p[("observations","wet")] >= 5) & (p[("observations","dry")] >= 5)].copy()
    if p.empty:
        return pd.DataFrame(columns=["train_code","groups","difference"])
    diff = (p[("typical","wet")] - p[("typical","dry")]).rename("difference")
    return diff.groupby(level="train_code").agg(groups="size",difference="median").reset_index()

def history():
    import streamlit as st
    import plotly.express as px
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    st.header("Data & filters")
    source = st.radio("Data source", ["Saved Oracle extract (CSV)", "Oracle (live read-only)"])
    if st.button("Refresh data"):
        st.cache_data.clear()
    try:
        if source.startswith("Saved"):
            if not CSV_PATH.exists():
                st.info("Run the existing export_rail_weather_eda.py script, or upload its CSV below.")
                uploaded = st.file_uploader("Upload rail_weather_eda.csv", type="csv")
                if uploaded is None:
                    st.stop()
                raw, totals = pd.read_csv(uploaded, dtype={"train_code":str,"location_code":str}), None
            else:
                raw, totals = st.cache_data(show_spinner=False)(load_csv)(str(CSV_PATH), CSV_PATH.stat().st_mtime)
        else:
            with st.spinner("Reading approved records from Oracle…"):
                raw, totals = st.cache_data(ttl=300, show_spinner=False)(load_oracle)()
        d = prepare(raw)
    except Exception as e:
        st.error(f"Could not load data: {type(e).__name__}. Check CSV columns or the existing Oracle connection.")
        st.caption("Check your local terminal and database configuration. No database changes were made.")
        st.stop()
    d = d[d.train_code.isin(CODES) & d.train_date.between("2026-06-17","2026-12-16")].copy()
    if d.empty:
        st.warning("No records within the historical scope.")
        st.stop()
    st.caption(f"{len(d):,} movement rows · {d.service_id.nunique():,} services before filters")
    lo, hi = d.train_date.min().date(), d.train_date.max().date()
    dates = st.date_input("Service date range", (lo,hi), min_value=lo,max_value=hi)
    if len(dates) != 2:
        st.info("Select both a start and an end date.")
        st.stop()
    choices = sorted(d.train_code.unique())
    trains = st.multiselect("Train codes", choices, default=choices)
    routed = d[d.train_code.isin(trains)]
    route_opts = sorted(routed.route.unique())
    routes = st.multiselect("Routes (empty = all)", route_opts)
    subset = d[d.train_code.isin(trains) & d.train_date.between(pd.Timestamp(dates[0]),pd.Timestamp(dates[1]))].copy()
    if routes:
        subset = subset[subset.route.isin(routes)]
    if subset.empty:
        st.warning("No movements match these filters.")
        st.stop()
    stops, end, segments, excluded = analysis(subset)
    pages = ["Overview", "Journey explorer", "Weather analysis", "Data quality"]
    page = st.radio("View", pages, horizontal=True)
    st.caption("Weather is linked to scheduled UTC hours. Results describe associations, not causes.")

    def show(fig):
        fig.update_layout(template="plotly_white", margin=dict(l=20,r=20,t=45,b=20),
                          font=dict(family="Arial"), legend_title_text="")
        st.plotly_chart(fig, width="stretch")

    def format_minutes(value):
        return "—" if pd.isna(value) else f"{value:.2f} min"

    if page == "Overview":
        a,b,c,e = st.columns(4)
        a.metric("Train services", f"{subset.service_id.nunique():,}")
        b.metric("Movement records", f"{len(subset):,}")
        c.metric("Typical final arrival delay", format_minutes(end.arrival_delay_min.median()))
        e.metric("Final arrivals > 5 min late", "—" if end.empty else f"{100*end.late.mean():.1f}%")
        st.caption(f"Punctuality uses {len(end):,} completed planned destinations with actual arrival times. Five minutes is an analysis threshold.")
        if not end.empty:
            left,right=st.columns(2)
            result=end.groupby("train_code").agg(journeys=("service_id","size"),late_rate=("late","mean"),
                                                  average=("arrival_delay_min","mean"),typical=("arrival_delay_min","median")).reset_index()
            result["late_pct"]=100*result.late_rate
            with left:
                st.subheader("Which trains arrive late?")
                show(px.bar(result.sort_values("late_pct"), x="late_pct",y="train_code",orientation="h",
                            color_discrete_sequence=[PRIMARY],hover_data=["journeys"],
                            labels={"late_pct":"Arrivals > 5 min late (%)","train_code":"Train"}))
            with right:
                st.subheader("Delay over time")
                weekly=end.groupby(pd.Grouper(key="train_date",freq="W-SUN")).arrival_delay_min.agg(
                    average="mean",typical="median").reset_index()
                show(px.line(weekly,x="train_date",y=["average","typical"],markers=True,
                             color_discrete_sequence=[SECONDARY,PRIMARY],labels={"train_date":"Week ending","value":"Arrival delay (min)","variable":"Statistic"}))
        st.subheader("Collected services")
        counts=subset.groupby("train_code").service_id.nunique().reset_index(name="services")
        show(px.bar(counts,x="train_code",y="services",color_discrete_sequence=[PRIMARY],labels={"train_code":"Train","services":"Journeys"}))
        if totals:
            st.subheader("Oracle database totals (unfiltered)")
            cols=st.columns(4)
            for col,(name,count) in zip(cols,totals.items()):
                col.metric(name.replace("_"," ").title(),f"{count:,}")
        else:
            st.caption("Saved extract mode shows historical cohort metrics only. Select live Oracle for current database totals.")

    elif page == "Journey explorer":
        available = sorted(stops.train_date.dt.date.unique())
        if not available:
            st.info("No passenger stops are available.")
            st.stop()
        default = available.index(pd.Timestamp("2026-11-16").date()) if pd.Timestamp("2026-11-16").date() in available else len(available)-1
        day=st.selectbox("Journey date",available,index=default)
        data=stops[stops.train_date.dt.date.eq(day)].copy()
        labels=data.groupby("service_id").first()
        all_journeys=st.checkbox("Show all journeys on this date")
        ids=list(labels.index) if all_journeys else [st.selectbox("Select a service",list(labels.index),
            format_func=lambda k:f"{labels.loc[k,'train_code']} | {labels.loc[k,'route']} (ID {k})")]
        st.caption("Delay is in minutes (left axis). Weather is scaled separately to 0–100 over the selected day (right axis); hover for original units. Missing values are gaps and constant measurements are flat at zero.")
        for sid in ids:
            j=data[data.service_id.eq(sid)].sort_values("location_order")
            fig=make_subplots(specs=[[{"secondary_y":True}]])
            fig.add_trace(go.Scatter(x=j.location_order,y=j.train_delay,name="Train delay (min)",
                          mode="lines+markers",line=dict(color="#C23642",width=4),
                          hovertemplate="Delay: %{y:.2f} min<extra></extra>"),secondary_y=False)
            for f,(label,_,color) in FACTORS.items():
                lo,hi=data[f].min(),data[f].max()
                if pd.isna(lo):
                    continue
                scaled=(j[f]-lo)/(hi-lo)*100 if hi>lo else j[f].where(j[f].isna(),0)
                fig.add_trace(go.Scatter(x=j.location_order,y=scaled,customdata=j[f],name=label,
                    line=dict(color=color,width=2),mode="lines+markers",
                    hovertemplate=label+": %{customdata:.2f}<extra></extra>"),secondary_y=True)
            fig.add_hline(y=0,line_dash="dash",line_color="#8C8C8C",secondary_y=False)
            fig.update_xaxes(tickmode="array",tickvals=j.location_order,ticktext=j.location_name,
                             tickangle=-35,title="Passenger stops")
            fig.update_yaxes(title="Delay (minutes)",secondary_y=False)
            fig.update_yaxes(title="Relative weather (0–100)",secondary_y=True,range=[0,100])
            fig.update_layout(title=f"{j.train_code.iloc[0]} · {j.route.iloc[0]}",height=530,hovermode="x unified",
                              legend=dict(orientation="h",y=1.02))
            show(fig)
            with st.expander("Station timings and original weather values"):
                table=j[["location_name","scheduled_arrival","actual_arrival","scheduled_departure","actual_departure","train_delay"]+list(FACTORS)]
                st.dataframe(table,width="stretch",hide_index=True)
    elif page == "Weather analysis":
        st.subheader("Does weather accompany delay gained along journeys?")
        st.caption("Passenger-stop segments: actual travel time minus scheduled travel time. Positive means time lost; negative means time recovered. Destination station's scheduled-hour weather is used as a proxy.")
        station_opts=sorted(segments.location_name.unique())
        stations=st.multiselect("Filter segment destination stations (empty = all)",station_opts)
        if stations:
            segments=segments[segments.location_name.isin(stations)]
        st.metric("Valid inter-stop segments",f"{len(segments):,}")
        if segments.empty:
            st.info("No valid segments in this selection.")
            st.stop()
        cols=st.columns(2)
        for i,(factor,(label,_,_)) in enumerate(FACTORS.items()):
            with cols[i%2]:
                results=weather_summary(segments,factor)
                st.markdown(f"**{label}**")
                if results.empty:
                    st.info("Insufficient observations for a comparison.")
                    continue
                results["range"]=results.condition+" · n="+results.observations.astype(str)
                fig=px.line(results,x="range",y=["average","typical"],markers=True,
                     color_discrete_sequence=[SECONDARY,PRIMARY],labels={"range":label,"value":"Additional delay (min)","variable":"Statistic"})
                fig.add_hline(y=0,line_dash="dash",line_color="#888")
                fig.update_layout(height=340)
                show(fig)
        st.caption("Categories with fewer than 10 observations are omitted; averages can be affected by large delays.")
        st.subheader("Same-route wet versus dry comparison")
        matched=matched_summary(segments)
        if matched.empty:
            st.info("No comparable groups with at least five wet and five dry observations in both conditions.")
        else:
            chart=px.bar(matched,x="difference",y="train_code",orientation="h",hover_data=["groups"],
                         labels={"difference":"Typical wet − dry additional delay (min)","train_code":"Train"},
                         color_discrete_sequence=[PRIMARY])
            chart.add_vline(x=0,line_dash="dash")
            show(chart)
            st.dataframe(matched.round(2),hide_index=True,width="stretch")
        st.caption("Groups match train, route, segment, month and weekday/weekend. Descriptive only: route and calendar matching cannot remove every operational confounder.")
    else:
        st.subheader("Coverage and analysis exclusions")
        cols=st.columns(4)
        cols[0].metric("Passenger-stop rows",f"{len(stops):,}")
        cols[1].metric("Valid inter-stop segments",f"{len(segments):,}")
        cols[2].metric("Incomplete or invalid segments",f"{excluded:,}")
        cols[3].metric("Completed destination arrivals",f"{len(end):,}")
        quality=subset.groupby("train_code").agg(movements=("service_id","size"),
                    actual_arrivals=("actual_arrival","count"),actual_departures=("actual_departure","count"),
                    arrival_weather=("arrival_weather_id","count"),departure_weather=("departure_weather_id","count")).reset_index()
        for c in ["actual_arrivals","actual_departures","arrival_weather","departure_weather"]:
            quality[c]=100*quality[c]/quality.movements
        show(px.bar(quality,x="train_code",y=["actual_arrivals","actual_departures","arrival_weather","departure_weather"],
                    barmode="group",labels={"train_code":"Train","value":"Available (% of movement rows)","variable":"Field"}))
        st.caption("Counts include operational timing points and endpoint fields where arrivals/departures may not apply. NULL is not interpreted as zero.")
        st.dataframe(quality.round(2),hide_index=True,width="stretch")
        rejection=DATA/"report_rejected_2026-06-17_to_2026-12-16_selected.csv"
        if rejection.exists():
            st.subheader("Rejected journeys — original full-cohort report")
            st.dataframe(pd.read_csv(rejection),hide_index=True,width="stretch")
        st.markdown("""**Limitations**
- Original source chronology warnings were retained; invalid or missing segment durations are excluded only from segment analysis.
- Unmapped railway locations and missing observations remain unaltered.
- Weather is historical model data matched to scheduled hours, not necessarily actual travel-time exposure.
- Signals, congestion, other trains, and other operational causes are not measured.
- These results describe historical associations for selected services; no prediction or causal claim is made.""")
        st.download_button("Download filtered movement data (CSV)",subset.to_csv(index=False).encode("utf-8"),"rail_weather_filtered.csv","text/csv")

import re
import requests
import streamlit as st
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from html import escape

IE = ZoneInfo("Europe/Dublin")
RAIL = "https://api.irishrail.ie/realtime/realtime.asmx/"
VARS = ["temperature_2m","rain","relative_humidity_2m","wind_speed_10m","wind_gusts_10m","snowfall"]
HUBS = {"connolly","heuston","dublin connolly","dublin heuston"}

def rail(method, **params):
    response = requests.get(RAIL+method, params=params, timeout=(5,18))
    response.raise_for_status()
    root = ET.fromstring(response.content)
    if not root.tag.split("}")[-1].startswith("ArrayOf"):
        raise ValueError("Unexpected Irish Rail response")
    return [{v.tag.split("}")[-1].lower():(v.text or "").strip() for v in row} for row in root]

def coords(row, prefix):
    try:
        lat,lon = (float(row[prefix+k]) for k in ("latitude","longitude"))
        if 50 < lat < 56 and -12 < lon < -4:
            return lat,lon
    except (ValueError,KeyError,TypeError):
        pass
    return None

@st.cache_data(ttl=86400,show_spinner=False)
def stations():
    return {r["stationcode"].upper():coords(r,"station") for r in rail("getAllStationsXML")}

def parse_train(r):
    if r.get("trainstatus")!="R":
        return
    msg=r.get("publicmessage","").replace("\\n","\n")
    match=re.search(r"\b\d{1,2}:\d{2}\s*[-–—]?\s*(.+?)\s+to\s+([^\n(]+)",msg,re.I)
    if not match:
        return
    a,b=[s.strip() for s in match.groups()]
    if not {a.casefold(),b.casefold()} & HUBS:
        return
    code=r["traincode"].upper()
    return dict(Train=code,Origin=a,Destination=b,Date=r["traindate"],
                Update=" ".join(msg.split()),point=coords(r,"train"))

def fetch_running():
    result={}
    for row in rail("getCurrentTrainsXML"):
        train=parse_train(row)
        if train:
            result[(train["Train"],train["Date"])]=train
    return result,datetime.now(IE)

@st.cache_data(ttl=55,show_spinner=False)
def running():
    return fetch_running()

def train_map(rows, key):
    import plotly.express as px
    points=[dict(Train=t["Train"],lat=t["point"][0],lon=t["point"][1],
                 Route=t["Origin"]+" → "+t["Destination"],Update=t["Update"])
            for t in rows if t["point"]]
    if not points:
        st.info("No usable position reported.")
        return
    fig=px.scatter_map(pd.DataFrame(points),lat="lat",lon="lon",hover_name="Train",
                       hover_data={"Route":True,"Update":True,"lat":False,"lon":False},
                       map_style="open-street-map",zoom=7 if len(points)>1 else 10,
                       color_discrete_sequence=["#087F78"])
    fig.update_traces(marker_size=15)
    fig.update_layout(height=390,margin=dict(l=0,r=0,t=0,b=0))
    st.plotly_chart(fig,key=key,width="stretch")

@st.fragment(run_every="60s")
def board():
    try:
        trains,stamp=running()
    except Exception as exc:
        st.warning(f"Live feed unavailable ({type(exc).__name__}). Retrying in 60 seconds.")
        return
    st.caption(f"Updated {stamp:%H:%M:%S} Irish time · Every minute · Only confirmed Heuston or Connolly endpoints")
    if not trains:
        st.info("No matching running services could be identified in this update.")
        return
    st.subheader(f"{len(trains)} running services")
    train_map(trains.values(),"fleet")
    st.dataframe(pd.DataFrame(trains.values()).drop(columns="point"),hide_index=True,width="stretch")

def upcoming(rows):
    ordered=sorted(rows,key=lambda x:int(x["locationorder"]))
    nxt=next((i for i,r in enumerate(ordered) if r.get("stoptype")=="N"),None)
    if nxt is None:
        passed=[i for i,r in enumerate(ordered) if r.get("departure") or r.get("arrival") or r.get("stoptype")=="C"]
        if not passed:
            raise ValueError("Cannot establish journey progress")
        nxt=max(passed)+1
    return [r for r in ordered[nxt:] if r.get("locationtype") in ("S","D")]

def eta(row, now):
    for field in ("expectedarrival","scheduledarrival"):
        val=row.get(field,"")
        if not val:
            continue
        try:
            t=datetime.strptime(val,"%H:%M:%S" if val.count(":")==2 else "%H:%M").time()
        except ValueError:
            continue
        local=datetime.combine(now.date(),t)
        if local < now.replace(tzinfo=None)-timedelta(hours=12):
            local+=timedelta(days=1)
        utc=pd.Timestamp(local).tz_localize("Europe/Dublin",ambiguous="NaT",nonexistent="NaT").tz_convert("UTC")
        if pd.notna(utc):
            return utc, "Expected" if field.startswith("expected") else "Scheduled"
    return None,"Unavailable"

@st.cache_data(ttl=900,show_spinner=False)
def forecast(points):
    args={"latitude":",".join(str(p[0]) for p in points),"longitude":",".join(str(p[1]) for p in points),
          "timezone":"GMT","current":",".join(VARS),"hourly":",".join(VARS),"forecast_days":2}
    response=requests.get("https://api.open-meteo.com/v1/forecast",params=args,timeout=(5,25))
    response.raise_for_status()
    data=response.json()
    if isinstance(data,dict):
        data=[data]
    if len(data)!=len(points):
        raise ValueError("Weather count mismatch")
    return dict(zip(points,data)),datetime.now(IE)

def measurements(data, timestamp=None):
    if not data:
        return {}
    if timestamp is None:
        data=data.get("current",{})
    else:
        hours=data.get("hourly",{})
        start=timestamp.floor("h")
        data={}
        for var in VARS:
            # Accumulations and peak gusts describe the preceding hour.
            hour=start+pd.Timedelta(hours=int(var in ("rain","snowfall","wind_gusts_10m")))
            try:
                i=hours["time"].index(hour.strftime("%Y-%m-%dT%H:%M"))
                data[var]=hours[var][i]
            except (ValueError,KeyError,IndexError):
                data[var]=None
    return {spec[0]:data.get(var) for spec,var in zip(FACTORS.values(),VARS)}

def snapshot(key):
    trains,now=fetch_running()
    if key not in trains:
        raise ValueError("Service is no longer listed as running. Refresh the list.")
    train=trains[key]
    rows=rail("getTrainMovementsXML",TrainId=key[0],TrainDate=key[1])
    if not rows or any(r.get("traincode","").upper()!=key[0] for r in rows):
        raise ValueError("No matching movements returned.")
    remaining=upcoming(rows)
    lookup=stations()
    items=[(r,lookup.get(r["locationcode"].upper()),*eta(r,now)) for r in remaining]
    points=tuple(dict.fromkeys(p for p in [train["point"]]+[i[1] for i in items] if p))
    weather,stamp=forecast(points) if points else ({},None)
    table=[]
    for row,point,when,basis in items:
        values=measurements(weather.get(point),when) if when is not None else {}
        table.append({"Station":row.get("locationfullname") or row["locationcode"],
                      "Irish time":when.tz_convert("Europe/Dublin").strftime("%d %b %H:%M") if when is not None else "—",
                      "Time basis":basis,**values})
    current=weather.get(train["point"])
    return train,now,stamp,measurements(current),table

def details():
    if st.button("Refresh running train list"):
        running.clear()
    trains,_=running()
    if not trains:
        st.info("No matching running services available.")
        return
    key=st.selectbox("Running train",sorted(trains),format_func=lambda k:
        f"{k[0]} · {trains[k]['Origin']} → {trains[k]['Destination']}")
    if st.button("Get train & weather details",type="primary"):
        st.session_state.pop("snapshot",None)
        with st.spinner("Checking the journey and weather ahead…"):
            st.session_state.snapshot=(key,snapshot(key))
    saved=st.session_state.get("snapshot")
    if not saved or saved[0]!=key:
        return
    train,now,stamp,current,table=saved[1]
    st.caption(f"Train snapshot {now:%d %b %H:%M:%S} Irish time · Click again to update")
    st.write(train["Update"])
    train_map([train],"chosen")
    st.subheader("Weather at last reported position")
    if stamp:
        st.caption(f"Open-Meteo data fetched {stamp:%H:%M} Irish time · Cached for up to 15 minutes")
    if current:
        for i,(label,v) in enumerate(current.items()):
            if i%3==0:
                cols=st.columns(3)
            cols[i%3].metric(label,"—" if v is None else f"{v:.2f}")
    else:
        st.info("Current weather unavailable.")
    if not table:
        st.info("No remaining passenger stops reported.")
        return
    first=table[0]
    st.subheader(f"Next stop · {first['Station']} · {first['Irish time']}")
    st.markdown('<style>@keyframes railpulse{50%{opacity:.45}}</style><div style="font-size:20px;animation:railpulse 2s infinite">🚆 ━━━━━ → '+escape(first["Station"])+'</div>',unsafe_allow_html=True)
    st.dataframe(pd.DataFrame(table),hide_index=True,width="stretch")
    st.caption("Hourly forecasts use the expected arrival where available, otherwise the schedule. Missing coordinates or times leave gaps. The train symbol indicates direction only.")

def main():
    st.set_page_config(page_title="Irish Rail | Journeys & weather",layout="wide")
    st.title("Irish Rail · Journeys & weather")
    live,hist,about=st.tabs(["Live tracker","Historical analysis","About the project"],on_change="rerun")
    if live.open:
        with live:
            fleet,detail=st.tabs(["Running trains","Train & weather forecast"],on_change="rerun")
            if fleet.open:
                with fleet:
                    board()
            if detail.open:
                with detail:
                    try:
                        details()
                    except Exception as exc:
                        st.warning(f"Could not retrieve this snapshot ({type(exc).__name__}). Refresh the train list and try again.")
            st.caption("Irish Rail reports estimated positions and times. Services with unclear endpoints are omitted. Map markers update with feed reports.")
    if hist.open:
        with hist:
            st.caption("Eight selected trains · 17 June – 16 December 2026")
            history()
    if about.open:
        with about:
            st.header("Where do trains lose or recover time?")
            st.write("We compare scheduled and recorded train journeys with local weather. A train can arrive late at one station and recover time before the next.")
            st.subheader("From source to analysis")
            st.write("Irish Rail movements → validate the route and convert times to UTC → load into Oracle → link hourly Open-Meteo weather → explore delays.")
            st.write("The six-month import accepted 1,295 services and 41,112 movements. Six journeys failed route checks. Timing points are retained in storage. Passenger stops are used for journey comparisons.")
            st.subheader("Reading the charts")
            st.write("Positive minutes mean late arrival or time lost. Negative minutes mean early arrival or time recovered. Typical is the middle value. Average includes every recorded delay.")
            st.write("Historical weather uses scheduled hours. Live forecasts use expected times where available. Neither establishes that weather caused a delay. A future study could also examine signalling and congestion.")
    st.caption("Sources · [Irish Rail](https://api.irishrail.ie/realtime/) · [Open-Meteo](https://open-meteo.com/) · Times on the live tracker are Irish local time.")

if __name__=="__main__":
    main()
