"""
load_trains.py - STEP 3 of the manual train pipeline: load ONE approved CSV into Oracle.

Safe by default
  * Without --commit it only PREVIEWS: it reads Oracle (SELECT only) and shows what
    would be inserted / updated / left alone / blocked. Nothing is written.
  * With --commit it stages the changes in one transaction, validates them, shows
    the result and asks you to type COMMIT. Anything else (or any error) rolls back.

Rules
  * The CSV is validated again before anything is written.
  * Existing ServiceIDs are reused; new ones are only generated for new services.
  * Movements are MERGEd on ServiceID + LocationOrder (no duplicates).
  * Actual times: an incoming NULL never erases an existing actual time; an incoming
    value updates it (a different existing value is reported as a conflict).
    All other columns take the incoming value.
  * BLOCKED (not loaded, never auto-fixed, nothing deleted): a service whose stored route
    has different/missing/extra locations, changed location codes or types, or a
    different route (origin/destination) for the same train code and date.
  * Weather references of the loaded services are refreshed in the same transaction.
  * A service becomes COMPLETED only after its movements were loaded and re-checked.

Examples
  python scripts/load_trains.py --file data/trains/transformed/train_movements_2026-12-07.csv
  python scripts/load_trains.py --file data/trains/transformed/train_movements_2026-12-07.csv --commit
"""

import argparse
import csv
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import oracledb
import pandas as pd

from database import get_connection
from link_weather import refresh_links

ROOT = Path(__file__).resolve().parent.parent
REPORT_DIR = ROOT / "data" / "trains" / "reports"
HISTORY_FILE = REPORT_DIR / "load_history.csv"

LOCATION_TYPES = {"O", "S", "T", "D", "C"}
TS_FIELDS = ["ScheduledArrival", "ScheduledDeparture", "ExpectedArrival", "ExpectedDeparture",
             "ActualArrival", "ActualDeparture"]          # the last two are "actual"
INPUT_COLUMNS = ["TrainCode", "TrainDate", "Origin", "Destination", "LocationOrder",
                 "LocationCode", "LocationName", "LocationType"] + TS_FIELDS

SERVICE_SQL = """
    MERGE INTO TRAIN_SERVICES t
    USING (SELECT :1 AS TrainCode, :2 AS TrainDate, :3 AS Origin, :4 AS Destination FROM dual) s
    ON (t.TrainCode = s.TrainCode AND t.TrainDate = s.TrainDate
        AND t.Origin = s.Origin AND t.Destination = s.Destination)
    WHEN NOT MATCHED THEN INSERT (TrainCode, TrainDate, Origin, Destination, CollectionStatus)
    VALUES (s.TrainCode, s.TrainDate, s.Origin, s.Destination, 'PENDING')
"""

MOVEMENT_SQL = """
    MERGE INTO TRAIN_MOVEMENTS t
    USING (
        SELECT :1 AS ServiceID, :2 AS LocationOrder, :3 AS LocationCode, :4 AS LocationName,
               :5 AS LocationType, :6 AS ScheduledArrival, :7 AS ScheduledDeparture,
               :8 AS ExpectedArrival, :9 AS ExpectedDeparture,
               :10 AS ActualArrival, :11 AS ActualDeparture
        FROM dual
    ) s
    ON (t.ServiceID = s.ServiceID AND t.LocationOrder = s.LocationOrder)
    WHEN MATCHED THEN UPDATE SET
        t.LocationName = s.LocationName,
        t.ScheduledArrival = s.ScheduledArrival, t.ScheduledDeparture = s.ScheduledDeparture,
        t.ExpectedArrival = s.ExpectedArrival, t.ExpectedDeparture = s.ExpectedDeparture,
        t.ActualArrival = COALESCE(s.ActualArrival, t.ActualArrival),
        t.ActualDeparture = COALESCE(s.ActualDeparture, t.ActualDeparture)
    WHEN NOT MATCHED THEN INSERT (
        ServiceID, LocationOrder, LocationCode, LocationName, LocationType,
        ScheduledArrival, ScheduledDeparture, ExpectedArrival, ExpectedDeparture,
        ActualArrival, ActualDeparture)
    VALUES (
        s.ServiceID, s.LocationOrder, s.LocationCode, s.LocationName, s.LocationType,
        s.ScheduledArrival, s.ScheduledDeparture, s.ExpectedArrival, s.ExpectedDeparture,
        s.ActualArrival, s.ActualDeparture)
"""


# --fill-missing-only: existing non-NULL values are never changed
MOVEMENT_FILL_SQL = (
    MOVEMENT_SQL.split("WHEN MATCHED")[0]
    + """WHEN MATCHED THEN UPDATE SET
        t.LocationName = COALESCE(t.LocationName, s.LocationName),
        t.ScheduledArrival = COALESCE(t.ScheduledArrival, s.ScheduledArrival),
        t.ScheduledDeparture = COALESCE(t.ScheduledDeparture, s.ScheduledDeparture),
        t.ExpectedArrival = COALESCE(t.ExpectedArrival, s.ExpectedArrival),
        t.ExpectedDeparture = COALESCE(t.ExpectedDeparture, s.ExpectedDeparture),
        t.ActualArrival = COALESCE(t.ActualArrival, s.ActualArrival),
        t.ActualDeparture = COALESCE(t.ActualDeparture, s.ActualDeparture)
    WHEN NOT MATCHED"""
    + MOVEMENT_SQL.split("WHEN NOT MATCHED")[1]
)


def journey_problems(rows, origin, destination):
    """Independent structure check of one incoming journey (new services included)."""
    rows = sorted(rows, key=lambda r: r["order"])
    problems = []
    if [r["order"] for r in rows] != list(range(1, len(rows) + 1)):
        problems.append("LocationOrder must be contiguous and start at 1")
    if len(rows) < 2:
        problems.append("journey has fewer than 2 locations")
    types = [r["type"] for r in rows]
    if types.count("O") != 1 or types[0] != "O":
        problems.append("needs exactly one type O, as the first location")
    if types.count("D") != 1:
        problems.append("needs exactly one type D")
    else:
        d_index = types.index("D")
        if "C" in types[:d_index]:
            problems.append("type C before the reported D")
        if any(t != "C" for t in types[d_index + 1:]):
            problems.append("only type C may follow the reported D")
        d_name = rows[-1]["name"]
        if not d_name or d_name.lower() != destination.lower():
            problems.append(f"final scheduled location {d_name!r} does not match Destination {destination!r}")
    if rows and rows[0]["name"] and rows[0]["name"].lower() != origin.lower():
        problems.append(f"first location {rows[0]['name']!r} does not match Origin {origin!r}")
    return problems

# ------------------------------------------------------- read + validate CSV
def parse_row(rec):
    """One CSV line -> row dict, or ValueError."""
    order = int(rec["LocationOrder"])
    code = rec["LocationCode"].strip().upper()
    kind = rec["LocationType"].strip().upper()
    if not code:
        raise ValueError("empty LocationCode")
    if kind not in LOCATION_TYPES:
        raise ValueError(f"unknown LocationType {kind!r}")
    stamps = []
    for field in TS_FIELDS:
        text = rec[field].strip()
        stamps.append(datetime.strptime(text, "%Y-%m-%d %H:%M:%S") if text else None)
    return {"order": order, "code": code, "name": rec["LocationName"].strip() or None,
            "type": kind, "ts": stamps}


def read_input(path):
    """Returns (services {key: rows}, rejected [(label, reason, row_count)], total_rows)."""
    df = pd.read_csv(path, dtype=str, keep_default_na=False)
    missing = [c for c in INPUT_COLUMNS if c not in df.columns]
    if missing:
        raise SystemExit(f"CSV lacks columns: {missing}")
    services, bad, counts, stray = {}, {}, {}, []
    for line, rec in enumerate(df.to_dict("records"), start=2):
        key = None
        try:
            key = (rec["TrainCode"].strip().upper(), date.fromisoformat(rec["TrainDate"].strip()),
                   rec["Origin"].strip(), rec["Destination"].strip())
            if not key[0] or not key[2] or not key[3]:
                raise ValueError("empty TrainCode/Origin/Destination")
            counts[key] = counts.get(key, 0) + 1
            services.setdefault(key, []).append(parse_row(rec))
        except ValueError as error:
            if key is None or not key[0] or not key[2] or not key[3]:
                stray.append((f"line {line}", str(error), 1))
            else:
                bad.setdefault(key, []).append(f"line {line}: {error}")
    rejected = list(stray)
    for key in list(services):
        orders = [r["order"] for r in services[key]]
        reasons = list(bad.get(key, []))
        if len(orders) != len(set(orders)):
            reasons.append("duplicate LocationOrder")
        else:
            reasons += journey_problems(services[key], key[2], key[3])
        if reasons:
            rejected.append((f"{key[0]} {key[1]}", "; ".join(reasons), counts.get(key, 0)))
            del services[key]
    for key in bad:                      # services whose rows were ALL bad
        if key not in services and not any(r[0] == f"{key[0]} {key[1]}" for r in rejected):
            rejected.append((f"{key[0]} {key[1]}", "; ".join(bad[key]), counts.get(key, 0)))
    return services, rejected, len(df)


# --------------------------------------------------------------- read Oracle
def fetch_services(cursor, first_day, last_day):
    """{(code, date): [(ServiceID, Origin, Destination, Status), ...]}"""
    cursor.execute("""SELECT ServiceID, TrainCode, TrainDate, Origin, Destination, CollectionStatus
                      FROM TRAIN_SERVICES WHERE TrainDate BETWEEN :a AND :b""",
                   a=first_day, b=last_day)
    found = {}
    for sid, code, day, origin, dest, status in cursor.fetchall():
        day = day.date() if isinstance(day, datetime) else day
        found.setdefault((str(code).strip().upper(), day), []).append((int(sid), origin, dest, status))
    return found


def fetch_movements(cursor, service_ids):
    """{ServiceID: {LocationOrder: db row tuple}}"""
    found = {}
    ids = list(service_ids)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        marks = ",".join(f":{j + 1}" for j in range(len(chunk)))
        cursor.execute(
            "SELECT ServiceID, LocationOrder, LocationCode, LocationName, LocationType, "
            "ScheduledArrival, ScheduledDeparture, ExpectedArrival, ExpectedDeparture, "
            f"ActualArrival, ActualDeparture FROM TRAIN_MOVEMENTS WHERE ServiceID IN ({marks})", chunk)
        for row in cursor.fetchall():
            found.setdefault(int(row[0]), {})[int(row[1])] = row
    return found


# ------------------------------------------------------------- compare / plan
def compare_structure(db_rows, incoming):
    """Route-structure problems between stored and incoming movements."""
    problems = []
    missing = sorted(set(db_rows) - set(incoming))
    extra = sorted(set(incoming) - set(db_rows))
    if missing:
        problems.append(f"stored locations missing from the file (orders {missing})")
    if extra:
        problems.append(f"file has additional locations (orders {extra})")
    for order in sorted(set(db_rows) & set(incoming)):
        if db_rows[order][2] != incoming[order]["code"]:
            problems.append(f"order {order}: location code {db_rows[order][2]} -> {incoming[order]['code']}")
        if db_rows[order][4] != incoming[order]["type"]:
            problems.append(f"order {order}: location type {db_rows[order][4]} -> {incoming[order]['type']}")
    return problems


def compare_row(db_row, row, fill_only=False):
    """Returns (changed, conflicts). Conflict = both values present and different."""
    pairs = [("LocationName", db_row[3] or None, row["name"])] + \
            [(f, db_row[5 + i], row["ts"][i]) for i, f in enumerate(TS_FIELDS)]
    changed, conflicts = False, []
    for field, old, new in pairs:
        if fill_only:                                   # only fill NULLs, report differences
            if old is None and new is not None:
                changed = True
            elif old is not None and new is not None and new != old:
                conflicts.append((field, old, new))
        elif field.startswith("Actual"):                # incoming NULL never erases an actual time
            if new is not None and new != old:
                changed = True
                if old is not None:
                    conflicts.append((field, old, new))
        elif new != old:                                # name / scheduled / expected: take incoming
            changed = True
    return changed, conflicts


def build_plan(services, existing, moves, fill_only=False):
    """Returns (plan items, blocked [(key, reason)], conflicts [(key, order, field, old, new)])."""
    routes_in_file = {}
    for code, day, origin, dest in services:
        routes_in_file.setdefault((code, day), set()).add((origin, dest))
    plan, blocked, conflicts = [], [], []
    for key in sorted(services):
        code, day, origin, dest = key
        if len(routes_in_file[(code, day)]) > 1:
            blocked.append((key, "file holds different routes for this train code and date"))
            continue
        stored = existing.get((code, day), [])
        different = [e for e in stored if (e[1], e[2]) != (origin, dest)]
        if different:
            blocked.append((key, f"ServiceID {different[0][0]} already has route "
                                 f"{different[0][1]} -> {different[0][2]} for this date"))
            continue
        same = [e for e in stored if (e[1], e[2]) == (origin, dest)]
        item = {"key": key, "rows": {r["order"]: r for r in services[key]},
                "service_id": same[0][0] if same else None, "status": same[0][3] if same else None,
                "new_rows": [], "changed_rows": [], "unchanged": 0}
        db_rows = moves.get(item["service_id"], {}) if same else {}
        if db_rows:
            problems = compare_structure(db_rows, item["rows"])
            if problems:
                blocked.append((key, "route structure changed: " + "; ".join(problems)))
                continue
        for order, row in item["rows"].items():
            if order not in db_rows:
                item["new_rows"].append(row)
                continue
            changed, row_conflicts = compare_row(db_rows[order], row, fill_only)
            if changed:
                item["changed_rows"].append(row)
            else:
                item["unchanged"] += 1
            conflicts += [(key, order, f, o, n) for f, o, n in row_conflicts]
        plan.append(item)
    return plan, blocked, conflicts


# -------------------------------------------------------------------- write
def movement_record(service_id, row):
    return (service_id, row["order"], row["code"], row["name"], row["type"], *row["ts"])


def verify_links(cursor, service_ids):
    """Number of wrong or missing weather references among these services (should be 0)."""
    bad = 0
    ids = list(service_ids)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        marks = ",".join(f":{j + 1}" for j in range(len(chunk)))
        for ref, sched in (("ArrivalWeatherID", "ScheduledArrival"),
                           ("DepartureWeatherID", "ScheduledDeparture")):
            hour = ("SELECT 1 FROM WEATHER w JOIN WEATHER_LOCATIONS l "
                    "ON l.WeatherLocationID = w.WeatherLocationID "
                    f"WHERE l.StationCode = m.LocationCode AND w.WeatherTimestamp = TRUNC(m.{sched}, 'HH24')")
            cursor.execute(
                f"SELECT COUNT(*) FROM TRAIN_MOVEMENTS m WHERE m.ServiceID IN ({marks}) AND ("
                f"(m.{ref} IS NOT NULL AND NOT EXISTS (SELECT 1 FROM WEATHER w JOIN WEATHER_LOCATIONS l "
                f"ON l.WeatherLocationID = w.WeatherLocationID WHERE w.WeatherID = m.{ref} "
                f"AND l.StationCode = m.LocationCode AND w.WeatherTimestamp = TRUNC(m.{sched}, 'HH24'))) "
                f"OR (m.{ref} IS NULL AND m.{sched} IS NOT NULL AND EXISTS ({hour})))", chunk)
            bad += cursor.fetchone()[0]
    return bad


def stage_changes(cursor, plan, moves_before, fill_only=False):
    """Writes inside the open transaction (no commit). Raises if any re-check fails."""
    new_items = [i for i in plan if i["service_id"] is None]
    if new_items:
        cursor.executemany(SERVICE_SQL, [i["key"] for i in new_items])
        days = [i["key"][1] for i in plan]
        stored = fetch_services(cursor, min(days), max(days))
        for item in new_items:
            code, day, origin, dest = item["key"]
            match = [e for e in stored.get((code, day), []) if (e[1], e[2]) == (origin, dest)]
            if len(match) != 1:
                raise RuntimeError(f"could not find the new service {item['key']}")
            item["service_id"] = match[0][0]

    records = [movement_record(i["service_id"], r) for i in plan for r in i["new_rows"] + i["changed_rows"]]
    if records:
        cursor.setinputsizes(oracledb.DB_TYPE_NUMBER, oracledb.DB_TYPE_NUMBER,
                             oracledb.DB_TYPE_VARCHAR, oracledb.DB_TYPE_VARCHAR, oracledb.DB_TYPE_VARCHAR,
                             *[oracledb.DB_TYPE_TIMESTAMP] * 6)
        cursor.executemany(MOVEMENT_FILL_SQL if fill_only else MOVEMENT_SQL, records)

    after = fetch_movements(cursor, [i["service_id"] for i in plan])
    problems = []
    for item in plan:
        stored_rows = after.get(item["service_id"], {})
        before = moves_before.get(item["service_id"], {})
        label = f"{item['key'][0]} {item['key'][1]}"
        if set(stored_rows) != set(item["rows"]):
            problems.append(f"{label}: stored locations differ from the file")
            continue
        for order, row in item["rows"].items():
            db, old_row = stored_rows[order], before.get(order)
            if db[2] != row["code"] or db[4] != row["type"]:
                problems.append(f"{label} order {order}: code/type mismatch")
            fields = [("LocationName", 3, row["name"], False)] + \
                     [(f, 5 + i, row["ts"][i], i >= 4) for i, f in enumerate(TS_FIELDS)]
            for field, col, new, null_protected in fields:
                old = old_row[col] if old_row else None
                if col == 3:
                    old = old or None
                if fill_only:
                    want = old if old is not None else new
                elif null_protected and new is None:
                    want = old
                else:
                    want = new
                got = (db[col] or None) if col == 3 else db[col]
                if got != want:
                    problems.append(f"{label} order {order}: {field} mismatch")
    if problems:
        raise RuntimeError("re-check failed: " + "; ".join(problems[:5]))

    touched_ids = [i["service_id"] for i in plan if i["new_rows"] or i["changed_rows"]]
    links = refresh_links(cursor, only_unmatched=False, service_ids=touched_ids) if touched_ids else {}
    if touched_ids:                      # verify BEFORE anything is committed
        wrong = verify_links(cursor, touched_ids)
        if wrong:
            raise RuntimeError(f"weather reference check failed for {wrong} movement(s)")
    to_complete = [(i["service_id"],) for i in plan
                   if i["status"] != "COMPLETED" or i["new_rows"] or i["changed_rows"]]
    if to_complete:
        cursor.executemany("UPDATE TRAIN_SERVICES SET CollectionStatus = 'COMPLETED' WHERE ServiceID = :1",
                           to_complete)
    return links


# ------------------------------------------------------------------ reports
def summarise(plan, blocked, rejected, services, total_rows):
    s = {"services_inserted": sum(1 for i in plan if i["service_id"] is None),
         "services_updated": sum(1 for i in plan if i["service_id"] is not None and (i["new_rows"] or i["changed_rows"])),
         "services_unchanged": sum(1 for i in plan if i["service_id"] is not None and not (i["new_rows"] or i["changed_rows"])),
         "services_blocked": len(blocked), "services_rejected": len(rejected),
         "movements_inserted": sum(len(i["new_rows"]) for i in plan),
         "movements_updated": sum(len(i["changed_rows"]) for i in plan if i["service_id"] is not None),
         "movements_unchanged": sum(i["unchanged"] for i in plan),
         "movements_skipped": sum(len(services[k]) for k, _ in blocked),
         "movements_rejected": sum(r[2] for r in rejected)}
    return s


def write_reports(stem, blocked, rejected, conflicts):
    lines = ([("BLOCKED", f"{k[0]} {k[1]}", reason) for k, reason in blocked]
             + [("REJECTED", label, reason) for label, reason, _ in rejected]
             + [("CONFLICT", f"{k[0]} {k[1]} order {o}", f"{f}: stored {old} -> incoming {new}")
                for k, o, f, old, new in conflicts])
    if not lines:
        return None
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = REPORT_DIR / f"load_issues_{stem}.csv"
    pd.DataFrame(lines, columns=["Type", "Service", "Detail"]).to_csv(path, index=False)
    return path


def append_history(file_name, mode, stats):
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    is_new = not HISTORY_FILE.exists()
    with open(HISTORY_FILE, "a", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        if is_new:
            writer.writerow(["WhenUTC", "File", "Mode"] + list(stats))
        writer.writerow([datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), file_name, mode] + list(stats.values()))


# --------------------------------------------------------------------- main
def safe_history(file_name, mode, stats, committed=False):
    try:
        append_history(file_name, mode, stats)
    except OSError as error:
        note = " (the Oracle data WAS committed)" if committed else ""
        print(f"WARNING: could not write the local history file{note}: {error}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--file", required=True, help="the approved transformed CSV")
    parser.add_argument("--commit", action="store_true", help="write to Oracle (asks for confirmation)")
    parser.add_argument("--fill-missing-only", action="store_true",
                        help="historical mode: only fill NULLs; existing non-NULL values are kept "
                             "and differing values are reported as conflicts")
    args = parser.parse_args(argv)
    path = Path(args.file)
    if not path.exists():
        print("File not found:", path)
        return 1
    mode = "fill-missing-only" if args.fill_missing_only else "normal"

    services, rejected, total_rows = read_input(path)
    print(f"File: {path.name} | rows: {total_rows} | valid services: {len(services)} | rejected: {len(rejected)}")
    if not services:
        print("Nothing valid to load.")
        return 1

    connection = get_connection()
    connection.autocommit = False                    # explicit: nothing saves without COMMIT
    committed = False
    try:
        cursor = connection.cursor()
        if not args.commit:
            cursor.execute("SET TRANSACTION READ ONLY")      # preview can never write
        days = [k[1] for k in services]
        existing = fetch_services(cursor, min(days), max(days))
        moves = fetch_movements(cursor, [e[0] for entries in existing.values() for e in entries])
        plan, blocked, conflicts = build_plan(services, existing, moves, args.fill_missing_only)
        stats = summarise(plan, blocked, rejected, services, total_rows)

        print(f"\n=== Plan ({mode}) ===")
        for name, value in stats.items():
            print(f"{name:22}: {value}")
        for key, reason in blocked:
            print(f"BLOCKED  {key[0]} {key[1]}: {reason}")
        for label, reason, _ in rejected:
            print(f"REJECTED {label}: {reason}")
        for key, order, field, old, new in conflicts[:20]:
            print(f"CONFLICT {key[0]} {key[1]} order {order} {field}: stored {old} -> incoming {new}")
        report = write_reports(path.stem, blocked, rejected, conflicts)
        if report:
            print("Issue report:", report)

        if not args.commit:
            connection.rollback()
            safe_history(path.name, f"preview-{mode}", stats)
            print("\nPREVIEW ONLY - nothing was written. Add --commit to load.")
            return 0
        if blocked or rejected:
            connection.rollback()
            print("Commit refused: blocked or rejected services require review.")
            return 1
        if not plan or (stats["movements_inserted"] + stats["movements_updated"] == 0
                        and all(i["status"] == "COMPLETED" for i in plan)):
            connection.rollback()
            print("\nNothing to change.")
            safe_history(path.name, f"nothing-to-do-{mode}", stats)
            return 0

        moves_before = {sid: dict(rows) for sid, rows in moves.items()}
        links = stage_changes(cursor, plan, moves_before, args.fill_missing_only)
        print("\nStaged, re-checked and weather references verified (not saved yet).")
        print("Weather references refreshed:", links)
        answer = input("Type COMMIT to save to Oracle (anything else rolls back): ")
        if answer.strip() == "COMMIT":
            connection.commit()
            committed = True
            print("Committed to Oracle.")
            safe_history(path.name, f"committed-{mode}", stats, committed=True)
        else:
            connection.rollback()
            print("Rolled back - nothing saved.")
            safe_history(path.name, f"rolled-back-{mode}", stats)
        return 0
    except Exception as error:
        if committed:
            print("WARNING: an error happened AFTER the commit. The data IS saved in Oracle:", error)
            return 1
        connection.rollback()
        print("FAILED - rolled back, nothing was saved:", error)
        return 1
    finally:
        connection.close()


if __name__ == "__main__":
    sys.exit(main())
