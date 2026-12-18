"""
transform_movements.py - STEP 2 of the manual train pipeline. NO database access.

Reads the raw files from collect_train_movements.py, validates every service,
turns clock times into full UTC timestamps and writes four CSV files to
data/trains/transformed/ for you to inspect:

  train_movements_<tag>.csv      only the fields Oracle needs (valid services only)
  report_validation_<tag>.csv    one line per service: OK / WARNINGS / REJECTED
  report_rejected_<tag>.csv      services with BLOCKING structural errors (not in the output)
  report_inconsistencies_<tag>.csv  odd timings that are REPORTED ONLY (never corrected)

Blocking errors (service rejected): wrong train code or date, missing or
inconsistent origin/destination, bad or duplicate LocationOrder, missing
LocationCode, unknown LocationType, first/last stop not matching the origin /
destination, unreadable time values.
Non-blocking warnings (service kept): ambiguous or non-existent daylight-saving
times (left NULL for review), times with no scheduled reference, and retained cancelled locations.

Time rules
  * Scheduled times are walked in stop order; a big backwards jump (> 12 h)
    means the journey crossed midnight and the date moves on one day.
  * Expected and actual times take their date from the matching scheduled time
    (nearest clock match within +/- 12 h). Nothing is swapped or corrected.
  * 00:00:00 is a placeholder (-> NULL) only for scheduled/expected arrival times at the first stop
    and departure times at the last stop. Elsewhere midnight is a real time.
  * Dublin local time -> UTC (daylight saving handled by zoneinfo).

Examples
  python scripts/transform_movements.py --date 2026-12-07
  python scripts/transform_movements.py --start 2026-12-01 --end 2026-12-07
"""

import argparse
import sys
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd

from collect_train_movements import (RAW_DIR, TRAIN_DIR, clean_text, normalise_code,
                                     parse_api_date, read_progress, route_eligibility)

OUT_DIR = TRAIN_DIR / "transformed"
DUBLIN = ZoneInfo("Europe/Dublin")
LOCATION_TYPES = {"O", "S", "T", "D", "C"}
# raw XML field -> output name
TIME_FIELDS = [("ScheduledArrival", "ScheduledArrival"), ("ScheduledDeparture", "ScheduledDeparture"),
               ("ExpectedArrival", "ExpectedArrival"), ("ExpectedDeparture", "ExpectedDeparture"),
               ("Arrival", "ActualArrival"), ("Departure", "ActualDeparture")]
TIME_NAMES = [out for _, out in TIME_FIELDS]
OUTPUT_COLUMNS = ["TrainCode", "TrainDate", "Origin", "Destination", "LocationOrder",
                  "LocationCode", "LocationName", "LocationType"] + TIME_NAMES


# ---------------------------------------------------------------- time helpers
def parse_clock(text):
    """'HH:MM:SS' -> seconds since midnight; blank -> None; anything else -> ValueError."""
    text = text.strip()
    if not text:
        return None
    try:
        parts = [int(p) for p in text.split(":")]
        if len(parts) == 2:
            parts.append(0)
        hours, minutes, seconds = parts
        if len(parts) != 3 or not (0 <= hours < 24 and 0 <= minutes < 60 and 0 <= seconds < 60):
            raise ValueError
    except ValueError:
        raise ValueError(f"unreadable time value {text!r}")
    return hours * 3600 + minutes * 60 + seconds


def to_utc(local):
    """Dublin local naive datetime -> (naive UTC datetime, None) or (None, problem)."""
    first = local.replace(tzinfo=DUBLIN, fold=0)
    second = local.replace(tzinfo=DUBLIN, fold=1)
    if first.utcoffset() != second.utcoffset():
        return None, "ambiguous or non-existent local time (daylight-saving change)"
    return first.astimezone(timezone.utc).replace(tzinfo=None), None


def format_time(value):
    return "" if value is None else value.strftime("%Y-%m-%d %H:%M:%S")


def resolve_local_times(stops, day, warnings):
    """Gives every clock time a full LOCAL datetime (stop['local'][name])."""
    midnight = datetime.combine(day, datetime.min.time())
    offset = timedelta(0)
    previous = None
    for stop in stops:                      # 1. scheduled times, walking the journey
        stop["local"] = {}
        for name in ("ScheduledArrival", "ScheduledDeparture"):
            seconds = stop["clock"][name]
            if seconds is None:
                stop["local"][name] = None
                continue
            moment = midnight + offset + timedelta(seconds=seconds)
            if previous is not None and moment < previous:
                if previous - moment > timedelta(hours=12):      # crossed midnight
                    offset += timedelta(days=1)
                    moment += timedelta(days=1)
                else:
                    warnings.append(f"order {stop['order']}: {name} is earlier than the previous scheduled time")
            stop["local"][name] = moment
            previous = moment

    # 2. expected / actual times
    for stop in stops:
        for name in ("ExpectedArrival", "ActualArrival", "ExpectedDeparture", "ActualDeparture"):
            seconds = stop["clock"][name]
            if seconds is None:
                stop["local"][name] = None
                continue
            primary, other = (("ScheduledArrival", "ScheduledDeparture") if "Arrival" in name
                              else ("ScheduledDeparture", "ScheduledArrival"))
            reference = stop["local"][primary]
            if reference is None and stop["local"][other] is not None:
                reference = stop["local"][other]
                warnings.append(f"order {stop['order']}: {name} dated from {other} (no {primary})")
            if reference is None:
                stop["local"][name] = None
                warnings.append(f"order {stop['order']}: {name} has no scheduled reference - left NULL")
                continue
            ref_seconds = reference.hour * 3600 + reference.minute * 60 + reference.second
            difference = (seconds - ref_seconds + 43200) % 86400 - 43200   # -12h .. +12h
            stop["local"][name] = reference + timedelta(seconds=difference)


def find_inconsistencies(stops):
    """REPORT ONLY. Returns (order, field, type, detail) tuples."""
    found = []
    for stop in stops:
        for kind in ("Scheduled", "Expected", "Actual"):
            arrival, departure = stop["utc"][kind + "Arrival"], stop["utc"][kind + "Departure"]
            if arrival and departure and arrival > departure:
                found.append((stop["order"], kind, "ARRIVAL_AFTER_DEPARTURE", f"{arrival} > {departure}"))
    for kind in ("Scheduled", "Expected", "Actual"):
        previous = None
        for stop in stops:
            for name in (kind + "Arrival", kind + "Departure"):
                value = stop["utc"][name]
                if value is None:
                    continue
                if previous is not None and value < previous[1]:
                    found.append((stop["order"], name, kind.upper() + "_OUT_OF_ORDER",
                                  f"{value} is earlier than {previous[0]} {previous[1]}"))
                previous = (f"{name}@{stop['order']}", value)
    for stop in stops:
        for kind in ("Expected", "Actual"):
            for side in ("Arrival", "Departure"):
                value, scheduled = stop["utc"][kind + side], stop["utc"]["Scheduled" + side]
                if value and scheduled and abs(value - scheduled) > timedelta(hours=6):
                    found.append((stop["order"], kind + side, "DEVIATION_OVER_6H", f"{value} vs {scheduled}"))
    return found


# ------------------------------------------------------- one service
AFTER_D_TYPES = {"C"}   # only cancelled stops may follow the reported D (change here to relax)


def check_structure(ordered, origin, destination, errors):
    """One O first, one reported D, only C after D (partial cancellations keep their full route)."""
    types = [r["LocationType"].upper() for r in ordered]
    if types.count("O") != 1 or types[0] != "O":
        errors.append("needs exactly one type O, as the first location")
    if types.count("D") != 1:
        errors.append("needs exactly one type D")
        return
    d_index = types.index("D")
    if "C" in types[:d_index]:
        errors.append("type C appears before the reported D")
    if any(t not in AFTER_D_TYPES for t in types[d_index + 1:]):
        errors.append("only type C may follow the reported D")
    if ordered[0]["LocationFullName"].lower() != origin.lower():
        errors.append(f"first location {ordered[0]['LocationFullName']!r} does not match TrainOrigin {origin!r}")
    d_name = ordered[-1]["LocationFullName"]
    if d_name.lower() != destination.lower():
        errors.append(f"final scheduled location {d_name!r} does not match TrainDestination {destination!r}")


def transform_service(code, day, raw_rows):
    """Returns a dict: rows, errors (blocking), warnings, issues, origin, destination."""
    result = {"rows": [], "errors": [], "warnings": [], "issues": [], "origin": "", "destination": ""}
    errors, warnings = result["errors"], result["warnings"]
    if len(raw_rows) < 2:
        errors.append("journey has fewer than two locations")
        return result
    rows = [{k: clean_text(v) for k, v in r.items()} for r in raw_rows]

    if {normalise_code(r["TrainCode"]) for r in rows} != {code}:
        errors.append(f"returned TrainCode differs from requested {code}")
    if {parse_api_date(r["TrainDate"]) for r in rows} != {day}:
        errors.append("returned TrainDate differs from the requested date")
    origins, destinations = {r["TrainOrigin"] for r in rows}, {r["TrainDestination"] for r in rows}
    if len(origins) != 1 or len(destinations) != 1 or "" in origins or "" in destinations:
        errors.append("TrainOrigin/TrainDestination missing or inconsistent")

    by_order = {}
    for r in rows:
        try:
            order = int(r["LocationOrder"])
        except ValueError:
            errors.append(f"bad LocationOrder {r['LocationOrder']!r}")
            continue
        r["_order"] = order
        if order in by_order:
            errors.append(f"duplicate location order {order}")
        else:
            by_order[order] = r
    for order, r in by_order.items():
        if not r["LocationCode"]:
            errors.append(f"location order {order} has no LocationCode")
        if r["LocationType"].upper() not in LOCATION_TYPES:
            errors.append(f"location order {order}: unknown LocationType {r['LocationType']!r}")
    if by_order and sorted(by_order) != list(range(1, len(by_order) + 1)):
        errors.append("LocationOrder must be positive, contiguous and start at 1")
    if errors:
        return result

    ordered = [by_order[o] for o in sorted(by_order)]
    origin, destination = origins.pop(), destinations.pop()
    result["origin"], result["destination"] = origin, destination
    eligible, reason = route_eligibility(origin, destination)
    if not eligible:
        errors.append(f"route not eligible: {reason}")
    check_structure(ordered, origin, destination, errors)
    if any(r["LocationType"].upper() == "C" for r in ordered):
        warnings.append("cancelled locations retained for review")

    stops = []
    try:
        for r in ordered:
            stops.append({"order": r["_order"], "code": normalise_code(r["LocationCode"]),
                          "name": r["LocationFullName"] or None, "type": r["LocationType"].upper(),
                          "clock": {out: parse_clock(r[raw]) for raw, out in TIME_FIELDS}})
    except ValueError as error:
        errors.append(str(error))
    if errors:
        return result

    # 00:00:00 placeholders: SCHEDULED/EXPECTED only (actual times are never removed)
    for name in ("ScheduledArrival", "ExpectedArrival"):
        if stops[0]["clock"][name] == 0:
            stops[0]["clock"][name] = None
    for name in ("ScheduledDeparture", "ExpectedDeparture"):
        if stops[-1]["clock"][name] == 0:
            stops[-1]["clock"][name] = None

    resolve_local_times(stops, day, warnings)
    for stop in stops:
        stop["utc"] = {}
        for name in TIME_NAMES:
            local = stop["local"][name]
            if local is None:
                stop["utc"][name] = None
                continue
            utc, problem = to_utc(local)
            stop["utc"][name] = utc
            if problem:
                warnings.append(f"order {stop['order']}: {name} {local} - {problem}; left NULL for review")

    for order, field, kind, detail in find_inconsistencies(stops):
        result["issues"].append({"TrainCode": code, "TrainDate": day.isoformat(),
                                 "LocationOrder": order, "Field": field, "Type": kind, "Detail": detail})
    for stop in stops:
        result["rows"].append({
            "TrainCode": code, "TrainDate": day.isoformat(), "Origin": origin, "Destination": destination,
            "LocationOrder": stop["order"], "LocationCode": stop["code"], "LocationName": stop["name"] or "",
            "LocationType": stop["type"],                       # FIX: was missing
            **{name: format_time(stop["utc"][name]) for name in TIME_NAMES}})
    return result


# ------------------------------------------------------------------ main
def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--date")
    parser.add_argument("--start")
    parser.add_argument("--end")
    parser.add_argument("--trains", nargs="+")
    args = parser.parse_args(argv)
    try:
        if args.date and not (args.start or args.end):
            args.start = args.end = args.date
        elif not (args.start and args.end and not args.date):
            parser.error("give --date, or both --start and --end")
        first, last = date.fromisoformat(args.start), date.fromisoformat(args.end)
    except ValueError:
        parser.error("dates must look like 2026-12-07")
    if first > last:
        parser.error("--start must not be after --end")
    args.days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    args.tag = args.start if args.start == args.end else f"{args.start}_to_{args.end}"
    args.trains = {normalise_code(c) for c in args.trains} if args.trains else None
    if args.trains:
        args.tag += "_selected"
    return args


def load_raw(days, trains=None):
    """Reads the snapshot named by each service's LATEST progress line. Returns (frame, notes)."""
    wanted, frames, notes = set(days), [], []
    for (code, day_text), (status, snapshot) in sorted(read_progress().items()):
        try:
            day = date.fromisoformat(day_text)
        except ValueError:
            continue
        if day not in wanted or (trains and code not in trains):
            continue
        if status == "OK" and snapshot and (RAW_DIR / snapshot).exists():
            frames.append(pd.read_csv(RAW_DIR / snapshot, dtype=str, keep_default_na=False))
        elif status == "OK":
            notes.append(f"{code} {day_text}: snapshot file missing")
        else:
            older = list((RAW_DIR / day_text).glob(f"{code}_*.csv"))
            notes.append(f"{code} {day_text}: latest status {status}"
                         + (f" - {len(older)} older snapshot(s) ignored" if older else ""))
    return (pd.concat(frames, ignore_index=True) if frames else None), notes


def main(argv=None):
    args = parse_args(argv)
    raw, notes = load_raw(args.days, args.trains)
    for note in notes[:20]:
        print("Skipped:", note)
    print(f"Non-OK or missing snapshots: {len(notes)}")
    if raw is None or raw.empty:
        print("Nothing to transform. Run collect_train_movements.py first.")
        return 1

    out_rows, validation, rejected, inconsistencies = [], [], [], []
    for (requested_code, requested_day), group in raw.groupby(["RequestedTrainCode", "RequestedDate"]):
        code, day = normalise_code(requested_code), date.fromisoformat(requested_day)
        result = transform_service(code, day, group.to_dict("records"))
        status = "REJECTED" if result["errors"] else ("WARNINGS" if result["warnings"] else "OK")
        validation.append({"TrainCode": code, "TrainDate": day.isoformat(), "Origin": result["origin"],
                           "Destination": result["destination"], "Status": status, "RawRows": len(group),
                           "OutputRows": len(result["rows"]),
                           "Errors": "; ".join(result["errors"]), "Warnings": "; ".join(result["warnings"])})
        if result["errors"]:
            rejected.append({"TrainCode": code, "TrainDate": day.isoformat(),
                             "Reason": "; ".join(result["errors"]), "RawRows": len(group)})
        else:
            out_rows += result["rows"]
            inconsistencies += result["issues"]

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    files = {
        f"train_movements_{args.tag}.csv": pd.DataFrame(out_rows, columns=OUTPUT_COLUMNS),
        f"report_validation_{args.tag}.csv": pd.DataFrame(validation),
        f"report_rejected_{args.tag}.csv": pd.DataFrame(rejected, columns=["TrainCode", "TrainDate", "Reason", "RawRows"]),
        f"report_inconsistencies_{args.tag}.csv": pd.DataFrame(
            inconsistencies, columns=["TrainCode", "TrainDate", "LocationOrder", "Field", "Type", "Detail"]),
    }
    for name, frame in files.items():
        frame.to_csv(OUT_DIR / name, index=False)

    counts = pd.Series([v["Status"] for v in validation]).value_counts()
    print(f"Services: {len(validation)} | OK {counts.get('OK', 0)} | "
          f"WARNINGS {counts.get('WARNINGS', 0)} | REJECTED {counts.get('REJECTED', 0)}")
    print(f"Raw movement rows read: {len(raw)}")
    print(f"Movement rows written: {len(out_rows)} | inconsistencies reported: {len(inconsistencies)}")
    print("Files written to", OUT_DIR)
    print("Inspect the reports. When happy, preview the load with:")
    print(f"  python scripts/load_trains.py --file data/trains/transformed/train_movements_{args.tag}.csv")
    return 1 if rejected else 0


if __name__ == "__main__":
    sys.exit(main())
