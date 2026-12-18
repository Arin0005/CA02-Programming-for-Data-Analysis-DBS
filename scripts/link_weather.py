"""
link_weather.py - STEP 4 of the manual train pipeline (also used by load_trains.py).

Fills TRAIN_MOVEMENTS.ArrivalWeatherID / DepartureWeatherID:
  LocationCode = WEATHER_LOCATIONS.StationCode
  weather hour = scheduled UTC time truncated to the hour
Arrival and departure are matched separately. Actual/expected times are NOT used.
Unmatched rows stay NULL, and a stale reference is cleared when its scheduled time
or weather record is no longer available.

Scope
  unmatched (default)  only rows with a scheduled time but no reference yet
  all                  recompute every row in range (this also clears stale references)

Safe by default: without --commit it only PREVIEWS (read-only queries).
With --commit it makes the change, shows the result and asks you to type COMMIT.

Examples
  python scripts/link_weather.py --start 2026-12-07 --end 2026-12-07
  python scripts/link_weather.py --scope all --start 2026-12-07 --end 2026-12-12 --commit
"""

import argparse
import sys
from datetime import date

from database import get_connection

# (reference column, scheduled column)
KINDS = [("ArrivalWeatherID", "ScheduledArrival"), ("DepartureWeatherID", "ScheduledDeparture")]

WEATHER_LOOKUP = """(SELECT w.WeatherID
         FROM WEATHER w
         JOIN WEATHER_LOCATIONS l ON l.WeatherLocationID = w.WeatherLocationID
        WHERE l.StationCode = m.LocationCode
          AND w.WeatherTimestamp = TRUNC(m.{sched}, 'HH24'))"""


def scopes(service_ids=None, start=None, end=None):
    """Yields (SQL condition, binds). Service ids are split so IN lists stay small."""
    if service_ids is not None:
        ids = list(service_ids)
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            marks = ",".join(f":s{j}" for j in range(len(chunk)))
            yield f"m.ServiceID IN ({marks})", {f"s{j}": v for j, v in enumerate(chunk)}
    elif start is not None and end is not None:
        yield ("m.ServiceID IN (SELECT ServiceID FROM TRAIN_SERVICES "
               "WHERE TrainDate BETWEEN :d1 AND :d2)"), {"d1": start, "d2": end}
    else:
        yield "1 = 1", {}


def count_links(cursor, service_ids=None, start=None, end=None):
    """(rows, arrival links, departure links) in scope."""
    totals = [0, 0, 0]
    for condition, binds in scopes(service_ids, start, end):
        cursor.execute("SELECT COUNT(*), COUNT(m.ArrivalWeatherID), COUNT(m.DepartureWeatherID) "
                       f"FROM TRAIN_MOVEMENTS m WHERE {condition}", binds)
        for i, value in enumerate(cursor.fetchone()):
            totals[i] += value
    return tuple(totals)


def preview_links(cursor, only_unmatched, service_ids=None, start=None, end=None):
    """Read-only: how many rows would be linked. Returns {'ArrivalWeatherID': n, ...}."""
    result = {}
    for ref, sched in KINDS:
        total = 0
        for condition, binds in scopes(service_ids, start, end):
            extra = f"AND m.{ref} IS NULL AND m.{sched} IS NOT NULL" if only_unmatched else ""
            cursor.execute(
                f"SELECT COUNT(*) FROM TRAIN_MOVEMENTS m WHERE {condition} {extra} "
                f"AND {WEATHER_LOOKUP.format(sched=sched)} IS NOT NULL", binds)
            total += cursor.fetchone()[0]
        result[ref] = total
    return result


def refresh_links(cursor, only_unmatched=False, service_ids=None, start=None, end=None):
    """
    Updates the references. Does NOT commit - the caller decides.
    only_unmatched=False recomputes every row in scope (clears stale references).
    Returns {'ArrivalWeatherID': rows_touched, 'DepartureWeatherID': rows_touched}.
    """
    touched = {}
    for ref, sched in KINDS:
        touched[ref] = 0
        for condition, binds in scopes(service_ids, start, end):
            extra = f"AND m.{ref} IS NULL AND m.{sched} IS NOT NULL" if only_unmatched else ""
            cursor.execute(
                f"UPDATE TRAIN_MOVEMENTS m SET m.{ref} = {WEATHER_LOOKUP.format(sched=sched)} "
                f"WHERE {condition} {extra}", binds)
            touched[ref] += cursor.rowcount
    return touched


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--start", help="first TrainDate (YYYY-MM-DD)")
    parser.add_argument("--end", help="last TrainDate (YYYY-MM-DD)")
    parser.add_argument("--scope", choices=["unmatched", "all"], default="unmatched")
    parser.add_argument("--commit", action="store_true", help="make the change (asks for confirmation)")
    args = parser.parse_args(argv)
    if bool(args.start) != bool(args.end):
        parser.error("give both --start and --end, or neither")
    try:
        args.first = date.fromisoformat(args.start) if args.start else None
        args.last = date.fromisoformat(args.end) if args.end else None
    except ValueError:
        parser.error("dates must look like 2026-12-07")
    return args


def main(argv=None):
    args = parse_args(argv)
    only_unmatched = args.scope == "unmatched"
    where = f"train dates {args.start} to {args.end}" if args.first else "ALL train dates"
    print(f"Scope: {args.scope} | {where} | mode: {'COMMIT' if args.commit else 'preview only'}")

    connection = get_connection()
    try:
        cursor = connection.cursor()
        if not args.commit:
            cursor.execute("SET TRANSACTION READ ONLY")   # must be the first statement
        rows, arr_before, dep_before = count_links(cursor, None, args.first, args.last)
        print(f"Movements in range: {rows} | arrival links: {arr_before} | departure links: {dep_before}")
        if not args.commit:
            found = preview_links(cursor, only_unmatched, None, args.first, args.last)
            print("Rows that WOULD be linked:", found)
            connection.rollback()
            print("Preview only - nothing was changed. Add --commit to apply.")
            return 0

        touched = refresh_links(cursor, only_unmatched, None, args.first, args.last)
        _, arr_after, dep_after = count_links(cursor, None, args.first, args.last)
        print("Rows updated:", touched)
        print(f"Arrival links {arr_before} -> {arr_after} | departure links {dep_before} -> {dep_after}")
        answer = input("Type COMMIT to save (anything else rolls back): ")
        if answer.strip() == "COMMIT":
            connection.commit()
            print("Committed.")
        else:
            connection.rollback()
            print("Rolled back - nothing saved.")
        return 0
    except Exception as error:
        connection.rollback()
        print("FAILED, rolled back:", error)
        return 1
    finally:
        connection.close()


if __name__ == "__main__":
    sys.exit(main())
