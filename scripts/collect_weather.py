"""
collect_weather.py - collects hourly weather from Open-Meteo for every valid
Irish Rail station and stores it directly in Oracle (no CSV files).

Modes:
  daily       previous UTC day (or --date) for all valid stations
  historical  a date range (--start/--end). Never started automatically.
  recover     finds missing/incomplete station-hours in Oracle for a date
              range and re-downloads only those station-days. It only INSERTS
              missing rows and fills NULL columns; complete rows are not touched.

--dry-run: STILL calls the Irish Rail and Open-Meteo APIs and validates the
data, but never writes to Oracle. (recover + --dry-run also READS Oracle with
SELECT to find the gaps.)

Run only ONE writing job at a time (overlapping runs may hit unique-key errors).
Open-Meteo may count one request as several quota units (locations x days), so
tune --station-batch and --days-per-request to your own limits.
"""

import argparse
import math
import sys
import time
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from io import BytesIO

import numpy as np
import pandas as pd
import requests

STATIONS_URL = "https://api.irishrail.ie/realtime/realtime.asmx/getAllStationsXML"
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
MODEL = "ecmwf_ifs"

# Open-Meteo variable names, in request order, and the matching WEATHER columns.
VARIABLES = ["temperature_2m", "rain", "relative_humidity_2m",
             "wind_speed_10m", "wind_gusts_10m", "snowfall"]
DB_COLUMNS = ["Temperature", "Rainfall", "Humidity", "WindSpeed", "WindGust", "Snowfall"]

# Tolerances used when comparing stored location numbers with new ones.
# CHANGED: much tighter than before. If your Oracle columns store fewer decimals
# than 6, a harmless rounding difference shows up as a conflict (the message
# prints both numbers) and you can raise the value here.
STATION_TOL = 1e-6   # degrees, Irish Rail coordinates
GRID_TOL = 1e-6      # degrees, Open-Meteo grid point
ELEV_TOL = 0.01      # metres
EPSILON = 1e-9       # guards against float noise at the edge of a tolerance

LOCATION_FIELDS = [("StationLatitude", STATION_TOL), ("StationLongitude", STATION_TOL),
                   ("WeatherLatitude", GRID_TOL), ("WeatherLongitude", GRID_TOL),
                   ("Elevation", ELEV_TOL)]

ROWS_PER_COMMIT = 5000
TEMPORARY_STATUS = {408, 429, 500, 502, 503, 504}
MAX_RETRY_WAIT = 600  # seconds; upper limit when obeying Retry-After
sleep = time.sleep    # a variable so the tests can replace it


# ------------------------------------------------------- retry handling
class PermanentError(RuntimeError):
    """A problem that retrying cannot fix (bad parameters, missing package, 4xx...)."""


def status_code_of(error):
    code = getattr(getattr(error, "response", None), "status_code", None)
    return code if isinstance(code, int) else None


def retry_after_seconds(error):
    """Seconds from a Retry-After header (number or HTTP date), or None."""
    headers = getattr(getattr(error, "response", None), "headers", None)
    if not headers:
        return None
    try:
        value = headers.get("Retry-After")
    except Exception:
        return None
    if value is None:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            when = parsedate_to_datetime(str(value))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            seconds = (when - datetime.now(timezone.utc)).total_seconds()
        except Exception:
            return None
    if not math.isfinite(seconds):
        return None
    return max(0.0, seconds)


def is_rate_limited(error):
    if status_code_of(error) == 429:
        return True
    text = str(error).lower()
    return any(word in text for word in
               ("limit exceeded", "too many requests", "rate limit", "request limit"))


def is_temporary(error):
    """True if trying again could help."""
    if isinstance(error, PermanentError):
        return False
    # Missing packages and bad values are programming/configuration problems.
    if isinstance(error, (ImportError, ValueError, TypeError, KeyError, AttributeError)):
        return False
    if isinstance(error, requests.exceptions.SSLError):
        return False
    if isinstance(error, (requests.exceptions.Timeout, requests.exceptions.ConnectionError,
                          TimeoutError, ConnectionError)):
        return True
    if is_rate_limited(error):
        return "daily" not in str(error).lower()   # a daily limit will not clear in minutes
    status = status_code_of(error)
    if status is not None:
        return status in TEMPORARY_STATUS
    if type(error).__name__ == "OpenMeteoRequestsError":
        return False                                # e.g. invalid request parameters
    return True                                     # unknown errors: a few bounded retries


def with_retries(action, label, tries=4):
    """Run action(). Retry temporary failures a few times; fail at once on permanent ones."""
    last = None
    for attempt in range(tries):
        try:
            return action()
        except Exception as error:
            last = error
            if not is_temporary(error):
                raise PermanentError(f"{label} failed, not retrying: {error}") from error
            if attempt == tries - 1:
                break
            wait = retry_after_seconds(error)
            if wait is not None:
                wait = min(wait, MAX_RETRY_WAIT)
            elif is_rate_limited(error):
                wait = 65 * (attempt + 1)
            else:
                wait = (5, 30, 90)[min(attempt, 2)]
            print(f"  {label}: attempt {attempt + 1} failed ({error}); waiting {wait}s")
            sleep(wait)
    raise RuntimeError(f"{label} failed after {tries} attempts: {last}") from last


# ---------------------------------------------------------------- helpers
def hours_between(start, end):
    """Every expected hourly UTC timestamp, from start 00:00 to end 23:00."""
    first = pd.Timestamp(start, tz="UTC")
    last = pd.Timestamp(end, tz="UTC") + pd.Timedelta(hours=23)
    return pd.date_range(first, last, freq=pd.Timedelta(hours=1))


def date_windows(start, end, days):
    """Split start..end into (start, end) windows of at most `days` days."""
    current = date.fromisoformat(start)
    last = date.fromisoformat(end)
    while current <= last:
        window_end = min(current + timedelta(days=days - 1), last)
        yield current.isoformat(), window_end.isoformat()
        current = window_end + timedelta(days=1)


# ------------------------------------------------------------- stations
def validate_stations(raw):
    """Returns (valid_stations, warnings, errors). Counts are never hard-coded."""
    errors, warnings = [], []
    needed = ["StationCode", "StationDesc", "StationLatitude", "StationLongitude"]
    missing_cols = [c for c in needed if c not in raw.columns]
    if missing_cols:
        return raw.iloc[0:0], warnings, [f"Station list lacks columns: {missing_cols}"]

    df = raw[needed].copy()
    df["StationCode"] = df["StationCode"].astype("string").str.strip()
    df["StationLatitude"] = pd.to_numeric(df["StationLatitude"], errors="coerce")
    df["StationLongitude"] = pd.to_numeric(df["StationLongitude"], errors="coerce")

    # Missing / empty codes
    no_code = df["StationCode"].isna() | (df["StationCode"] == "")
    if no_code.any():
        errors.append(f"{int(no_code.sum())} station(s) have no StationCode (skipped)")
        df = df[~no_code]

    # Duplicate codes are ambiguous, so every copy is skipped and reported.
    dup = df["StationCode"].duplicated(keep=False)
    if dup.any():
        errors.append("Duplicate StationCode skipped: " + ", ".join(sorted(set(df.loc[dup, "StationCode"]))))
        df = df[~dup]

    # Bad coordinates: missing, not finite, out of range, or exactly 0
    lat, lon = df["StationLatitude"], df["StationLongitude"]
    ok = (np.isfinite(lat) & np.isfinite(lon)
          & lat.between(-90, 90) & lon.between(-180, 180)
          & (lat != 0) & (lon != 0))
    if (~ok).any():
        warnings.append("Skipped (invalid coordinates): " + ", ".join(df.loc[~ok, "StationCode"]))
    # Stations sharing identical coordinates are deliberately KEPT.
    return df[ok].reset_index(drop=True), warnings, errors


def fetch_stations():
    def download():
        response = requests.get(STATIONS_URL, timeout=30)
        response.raise_for_status()
        return pd.read_xml(BytesIO(response.content))   # needs the lxml package
    return validate_stations(with_retries(download, "station list"))


# ------------------------------------------------------------ Open-Meteo
def fetch_batch(client, batch, start, end):
    """One Open-Meteo request for a batch of stations (list order = response order)."""
    params = {
        "latitude": batch["StationLatitude"].tolist(),
        "longitude": batch["StationLongitude"].tolist(),
        "start_date": start,
        "end_date": end,
        "hourly": VARIABLES,
        "models": MODEL,
        "timezone": "UTC",
    }
    return with_retries(lambda: client.weather_api(ARCHIVE_URL, params=params),
                        f"Open-Meteo {start}..{end}")


def build_frames(batch, responses):
    """Turn responses into one DataFrame. Returns (frame, problems)."""
    batch = batch.reset_index(drop=True)          # positions must match responses
    if len(responses) != len(batch):
        raise ValueError(f"Open-Meteo returned {len(responses)} responses for {len(batch)} stations")
    frames, problems = [], []
    for i, response in enumerate(responses):
        row = batch.iloc[i]
        code = row["StationCode"]
        try:
            lat, lon = float(response.Latitude()), float(response.Longitude())
            elevation = float(response.Elevation())
            # CHANGED: NaN used to slip through the distance check below.
            if not all(np.isfinite([lat, lon, elevation])):
                raise ValueError("returned latitude, longitude or elevation is not finite")
            if abs(lat - row["StationLatitude"]) > 0.5 or abs(lon - row["StationLongitude"]) > 0.5:
                raise ValueError("response location is far from the request")
            hourly = response.Hourly()
            if hourly.Interval() != 3600:
                raise ValueError(f"interval is {hourly.Interval()}s, expected 3600s")
            times = pd.date_range(
                start=pd.to_datetime(hourly.Time(), unit="s", utc=True),
                end=pd.to_datetime(hourly.TimeEnd(), unit="s", utc=True),
                freq=pd.Timedelta(seconds=hourly.Interval()),
                inclusive="left")
            data = {
                "StationCode": code,
                "StationName": row["StationDesc"],
                "StationLatitude": float(row["StationLatitude"]),
                "StationLongitude": float(row["StationLongitude"]),
                "WeatherLatitude": lat,
                "WeatherLongitude": lon,
                "Elevation": elevation,
                "WeatherTimestamp": times,
            }
            for j, column in enumerate(DB_COLUMNS):
                values = np.asarray(hourly.Variables(j).ValuesAsNumpy(), dtype="float64")
                if len(values) != len(times):
                    raise ValueError(f"{column}: {len(values)} values for {len(times)} timestamps")
                data[column] = values
            frames.append(pd.DataFrame(data))
        except Exception as error:
            problems.append(f"{code}: {error}")
    frame = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    return frame, problems


def check_weather(frame, codes, start, end):
    """
    Keeps only complete, expected, non-conflicting rows (missing values are never
    replaced by zero). Returns (clean_frame, warnings, errors, expected_count).
    `errors` are things that make the run incomplete.
    """
    warnings, errors = [], []
    expected = hours_between(start, end)
    expected_count = len(codes) * len(expected)
    if frame.empty:
        return frame, warnings, errors, expected_count

    key = ["StationCode", "WeatherTimestamp"]
    frame = frame.reset_index(drop=True)

    # CHANGED: repeated station-hours. Identical repeats are harmless; repeats that
    # disagree are NOT trusted (the first value is no longer silently accepted).
    repeated = frame.duplicated(key, keep=False)
    if repeated.any():
        distinct = frame[repeated].drop_duplicates(key + DB_COLUMNS)
        clash = distinct[distinct.duplicated(key, keep=False)][key].drop_duplicates()
        if not clash.empty:
            flagged = (frame.merge(clash.assign(_clash=True), on=key, how="left")["_clash"]
                       .eq(True).to_numpy())
            errors.append(f"{int(flagged.sum())} rows share a station-hour but disagree on the "
                          "values; those station-hours were left out")
            frame = frame[~flagged].reset_index(drop=True)
        same = frame.duplicated(key, keep="first")
        if same.any():
            warnings.append(f"{int(same.sum())} identical duplicate rows dropped")
            frame = frame[~same].reset_index(drop=True)

    unknown = ~frame["StationCode"].isin(codes)
    if unknown.any():
        warnings.append(f"{int(unknown.sum())} rows for stations that were not requested dropped")
        frame = frame[~unknown]
    odd = ~frame["WeatherTimestamp"].isin(expected)
    if odd.any():
        warnings.append(f"{int(odd.sum())} rows outside the requested dates dropped")
        frame = frame[~odd]
    bad = ~np.isfinite(frame[DB_COLUMNS].to_numpy(dtype="float64")).all(axis=1)
    if bad.any():
        warnings.append(f"{int(bad.sum())} rows with missing/non-finite values left out")
        frame = frame[~bad]
    frame = frame.reset_index(drop=True)

    # CHANGED: exact coverage - every requested station must have every expected hour.
    counts = frame["StationCode"].value_counts()
    short = [f"{code} ({int(counts.get(code, 0))}/{len(expected)})"
             for code in codes if counts.get(code, 0) != len(expected)]
    if short:
        errors.append(f"{len(short)} station(s) lack exact hourly coverage: "
                      + ", ".join(short[:10]) + (" ..." if len(short) > 10 else ""))
    return frame, warnings, errors, expected_count


def validate_weather(frame, codes, start, end):
    """Older 3-value form of check_weather(), kept so existing tests still work."""
    clean, warnings, errors, expected_count = check_weather(frame, codes, start, end)
    return clean, warnings + errors, expected_count


# ---------------------------------------------------------------- Oracle
LOCATION_SQL = """
    MERGE INTO WEATHER_LOCATIONS t
    USING (
        SELECT :1 AS StationCode, :2 AS StationName,
               :3 AS StationLatitude, :4 AS StationLongitude,
               :5 AS WeatherLatitude, :6 AS WeatherLongitude,
               :7 AS Elevation
        FROM dual
    ) s
    ON (t.StationCode = s.StationCode)
    WHEN NOT MATCHED THEN INSERT (
        StationCode, StationName, StationLatitude, StationLongitude,
        WeatherLatitude, WeatherLongitude, Elevation)
    VALUES (
        s.StationCode, s.StationName, s.StationLatitude, s.StationLongitude,
        s.WeatherLatitude, s.WeatherLongitude, s.Elevation)
"""

# daily / historical: insert new rows, update existing rows with the new valid values.
WEATHER_SQL = """
    MERGE INTO WEATHER t
    USING (
        SELECT :1 AS WeatherLocationID, :2 AS WeatherTimestamp,
               :3 AS Temperature, :4 AS Rainfall, :5 AS Humidity,
               :6 AS WindSpeed, :7 AS WindGust, :8 AS Snowfall
        FROM dual
    ) s
    ON (t.WeatherLocationID = s.WeatherLocationID
        AND t.WeatherTimestamp = s.WeatherTimestamp)
    WHEN MATCHED THEN UPDATE SET
        t.Temperature = s.Temperature, t.Rainfall = s.Rainfall,
        t.Humidity = s.Humidity, t.WindSpeed = s.WindSpeed,
        t.WindGust = s.WindGust, t.Snowfall = s.Snowfall
    WHEN NOT MATCHED THEN INSERT (
        WeatherLocationID, WeatherTimestamp, Temperature, Rainfall,
        Humidity, WindSpeed, WindGust, Snowfall)
    VALUES (
        s.WeatherLocationID, s.WeatherTimestamp, s.Temperature, s.Rainfall,
        s.Humidity, s.WindSpeed, s.WindGust, s.Snowfall)
"""

# NEW - recover mode: insert missing rows; for an existing row, ONLY rows that have
# a NULL are touched, and only their NULL columns are filled (NVL keeps old values).
# Complete rows match the ON clause but fail the WHERE test, so they are not updated.
RECOVER_SQL = """
    MERGE INTO WEATHER t
    USING (
        SELECT :1 AS WeatherLocationID, :2 AS WeatherTimestamp,
               :3 AS Temperature, :4 AS Rainfall, :5 AS Humidity,
               :6 AS WindSpeed, :7 AS WindGust, :8 AS Snowfall
        FROM dual
    ) s
    ON (t.WeatherLocationID = s.WeatherLocationID
        AND t.WeatherTimestamp = s.WeatherTimestamp)
    WHEN MATCHED THEN UPDATE SET
        t.Temperature = NVL(t.Temperature, s.Temperature),
        t.Rainfall = NVL(t.Rainfall, s.Rainfall),
        t.Humidity = NVL(t.Humidity, s.Humidity),
        t.WindSpeed = NVL(t.WindSpeed, s.WindSpeed),
        t.WindGust = NVL(t.WindGust, s.WindGust),
        t.Snowfall = NVL(t.Snowfall, s.Snowfall)
    WHERE (t.Temperature IS NULL OR t.Rainfall IS NULL OR t.Humidity IS NULL
           OR t.WindSpeed IS NULL OR t.WindGust IS NULL OR t.Snowfall IS NULL)
    WHEN NOT MATCHED THEN INSERT (
        WeatherLocationID, WeatherTimestamp, Temperature, Rainfall,
        Humidity, WindSpeed, WindGust, Snowfall)
    VALUES (
        s.WeatherLocationID, s.WeatherTimestamp, s.Temperature, s.Rainfall,
        s.Humidity, s.WindSpeed, s.WindGust, s.Snowfall)
"""


def get_db_connection():
    from database import get_connection      # scripts/database.py (your existing file)
    return get_connection()


def load_locations(cursor):
    cursor.execute("""SELECT WeatherLocationID, StationCode, StationLatitude, StationLongitude,
                             WeatherLatitude, WeatherLongitude, Elevation
                      FROM WEATHER_LOCATIONS""")
    return {row[1]: row for row in cursor.fetchall()}


def close_enough(old, new, tolerance):
    return old is not None and abs(float(old) - float(new)) <= tolerance + EPSILON


def sync_locations(cursor, loc_frame):
    """
    Inserts stations that are not in WEATHER_LOCATIONS yet. Existing rows are
    never changed. If an existing row disagrees with the new numbers it is
    reported as a conflict (stored and returned values are printed) and no
    weather is stored for that station.
    Does NOT commit. Returns (mapping StationCode->ID, conflicts, inserted).
    """
    existing = load_locations(cursor)
    conflicts, new_records, bad = [], [], set()
    for row in loc_frame.itertuples(index=False):
        code = row.StationCode
        if code in existing:
            stored = dict(zip([f for f, _ in LOCATION_FIELDS], existing[code][2:]))
            differences = []
            for field, tolerance in LOCATION_FIELDS:
                returned = getattr(row, field)
                if not close_enough(stored[field], returned, tolerance):
                    differences.append(f"{field}: stored={stored[field]} returned={returned}")
            if differences:
                bad.add(code)
                conflicts.append(f"{code}: stored location differs ({'; '.join(differences)}); "
                                 "existing mapping kept, no weather stored for this station")
        elif all(np.isfinite([row.StationLatitude, row.StationLongitude,
                              row.WeatherLatitude, row.WeatherLongitude, row.Elevation])):
            new_records.append((str(code), str(row.StationName),
                                float(row.StationLatitude), float(row.StationLongitude),
                                float(row.WeatherLatitude), float(row.WeatherLongitude),
                                float(row.Elevation)))
        else:
            bad.add(code)
            conflicts.append(f"{code}: non-finite location values")
    if new_records:
        cursor.executemany(LOCATION_SQL, new_records)
        existing = load_locations(cursor)
    mapping = {code: int(r[0]) for code, r in existing.items() if code not in bad}
    return mapping, conflicts, len(new_records)


def make_weather_records(frame, mapping):
    """Native Python values; UTC timestamps without tzinfo."""
    stamps = frame["WeatherTimestamp"].dt.tz_convert("UTC").dt.tz_localize(None)
    records = []
    columns = [frame[c] for c in DB_COLUMNS]
    for code, stamp, *values in zip(frame["StationCode"], stamps, *columns):
        if code not in mapping:
            continue                              # no safe mapping -> no insert
        records.append((int(mapping[code]), stamp.to_pydatetime(), *[float(v) for v in values]))
    return records


def write_weather(connection, frame, mapping, repair_only=False):
    """MERGE in chunks; commit each good chunk, roll back a bad one.
    repair_only=True uses RECOVER_SQL (never updates complete rows).
    Returns (rows_processed, error_messages)."""
    sql = RECOVER_SQL if repair_only else WEATHER_SQL
    records = make_weather_records(frame, mapping)
    written, errors = 0, []
    cursor = connection.cursor()
    for i in range(0, len(records), ROWS_PER_COMMIT):
        chunk = records[i:i + ROWS_PER_COMMIT]
        for attempt in (1, 2):
            try:
                cursor.executemany(sql, chunk)
                connection.commit()
                written += len(chunk)
                break
            except Exception as error:
                connection.rollback()
                if attempt == 1 and "ORA-00001" in str(error):
                    sleep(2)                      # another job inserted the same key: retry once
                    continue
                errors.append(f"Oracle write failed for {len(chunk)} rows: {error}")
                break
    return written, errors


def find_gaps(cursor, codes, start, end):
    """Returns {day: [station codes with missing or incomplete hours]}."""
    id_to_code = {int(r[0]): code for code, r in load_locations(cursor).items()}
    first = datetime.fromisoformat(start)
    after = datetime.fromisoformat(end) + timedelta(days=1)
    cursor.execute(
        """SELECT WeatherLocationID, WeatherTimestamp FROM WEATHER
           WHERE WeatherTimestamp >= :a AND WeatherTimestamp < :b
             AND Temperature IS NOT NULL AND Rainfall IS NOT NULL
             AND Humidity IS NOT NULL AND WindSpeed IS NOT NULL
             AND WindGust IS NOT NULL AND Snowfall IS NOT NULL""",
        a=first, b=after)
    have = {(id_to_code.get(int(r[0])), r[1]) for r in cursor.fetchall()}
    gaps = {}
    for day_start, _ in date_windows(start, end, 1):
        base = datetime.fromisoformat(day_start)
        hours = [base + timedelta(hours=h) for h in range(24)]
        for code in codes:
            if any((code, h) not in have for h in hours):
                gaps.setdefault(day_start, []).append(code)
    return gaps


# ------------------------------------------------------------ main logic
def process_task(client, connection, batch, start, end, dry_run, totals, repair_only=False):
    """Fetch, validate and (unless dry_run) store one batch.
    Returns True only if every expected record of this batch was processed.
    A PermanentError is re-raised so the whole run stops."""
    codes = batch["StationCode"].tolist()
    label = f"{start}..{end} ({len(codes)} stations)"
    failures_before = len(totals["failures"])
    try:
        responses = fetch_batch(client, batch, start, end)
        frame, problems = build_frames(batch, responses)
    except PermanentError:
        raise
    except Exception as error:
        totals["expected"] += len(codes) * len(hours_between(start, end))
        totals["failures"].append(f"{label}: {error}")
        return False

    clean, warnings, errors, expected = check_weather(frame, codes, start, end)
    totals["expected"] += expected
    totals["warnings"] += [f"{label}: {w}" for w in warnings]
    totals["failures"] += [f"{label}: {p}" for p in problems + errors]
    totals["valid"] += len(clean)

    if not clean.empty and not dry_run:
        try:
            loc_frame = clean.drop_duplicates("StationCode")
            cursor = connection.cursor()
            mapping, conflicts, inserted = sync_locations(cursor, loc_frame)
            connection.commit()
            totals["new_locations"] += inserted
            totals["failures"] += [f"{label}: {c}" for c in conflicts]
            written, write_errors = write_weather(connection, clean, mapping, repair_only)
            totals["written"] += written
            totals["failures"] += [f"{label}: {e}" for e in write_errors]
        except Exception as error:
            try:
                connection.rollback()
            except Exception:
                pass
            totals["failures"].append(f"{label}: database error: {error}")
    return len(clean) == expected and len(totals["failures"]) == failures_before


def non_negative_finite(text):
    """argparse type for --pause: a finite number, 0 or more."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number")
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("must be a finite number, 0 or more")
    return value


def parse_args(argv):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dry-run", action="store_true",
                        help="call the APIs and validate, but never write to Oracle")
    common.add_argument("--station-batch", type=int, default=25,
                        help="stations per Open-Meteo request (default 25)")
    common.add_argument("--days-per-request", type=int, default=7,
                        help="days per request in historical mode (default 7)")
    common.add_argument("--pause", type=non_negative_finite, default=2.0,
                        help="seconds to wait between requests (default 2)")
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="mode", required=True)
    daily = sub.add_parser("daily", parents=[common], help="one UTC day (default: yesterday)")
    daily.add_argument("--date", help="YYYY-MM-DD")
    for name in ("historical", "recover"):
        p = sub.add_parser(name, parents=[common])
        p.add_argument("--start", required=True, help="YYYY-MM-DD")
        p.add_argument("--end", required=True, help="YYYY-MM-DD")
    args = parser.parse_args(argv)

    yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    if args.mode == "daily":
        args.start = args.end = args.date or yesterday
    try:
        date.fromisoformat(args.start)
        date.fromisoformat(args.end)
    except ValueError:
        parser.error("dates must look like 2026-11-01")
    if args.start > args.end:
        parser.error("--start must not be after --end")
    if args.end > yesterday:
        parser.error(f"--end must be {yesterday} or earlier (only complete UTC days)")
    if args.station_batch < 1 or args.days_per_request < 1:
        parser.error("batch sizes must be at least 1")
    return args


def main(argv=None):
    args = parse_args(argv)
    print(f"Mode: {args.mode} | {args.start} to {args.end} | dry-run: {args.dry_run}")

    # CHANGED: a missing package now stops the run straight away.
    try:
        import openmeteo_requests
    except ImportError as error:
        print("FAILED: missing package. Run: pip install openmeteo-requests lxml numpy", error)
        return 1

    try:
        stations, station_warnings, station_errors = fetch_stations()
    except Exception as error:
        print("FAILED: could not get the station list:", error)
        return 1
    # CHANGED: no valid stations is a failure, never a "successful" empty run.
    if stations.empty:
        print("FAILED: the station list contains no valid stations.")
        for text in station_errors + station_warnings:
            print("  note:", text)
        return 1
    print(f"Valid stations: {len(stations)}")
    for text in station_warnings:
        print("  note:", text)
    totals = {"expected": 0, "valid": 0, "written": 0, "new_locations": 0,
              "warnings": [], "failures": list(station_errors)}

    client = openmeteo_requests.Client()
    connection = None
    failed_windows = []
    try:
        if not args.dry_run or args.mode == "recover":
            connection = get_db_connection()

        # Build the list of (batch, start, end) jobs
        jobs = []
        if args.mode == "recover":
            codes = stations["StationCode"].tolist()
            gaps = find_gaps(connection.cursor(), codes, args.start, args.end)
            print(f"Station-days with gaps: {sum(len(v) for v in gaps.values())}")
            for day, missing_codes in gaps.items():
                subset = stations[stations["StationCode"].isin(missing_codes)]
                for i in range(0, len(subset), args.station_batch):
                    jobs.append((subset.iloc[i:i + args.station_batch], day, day))
        else:
            for w_start, w_end in date_windows(args.start, args.end, args.days_per_request):
                for i in range(0, len(stations), args.station_batch):
                    jobs.append((stations.iloc[i:i + args.station_batch], w_start, w_end))

        location_days = sum(len(b) * ((date.fromisoformat(e) - date.fromisoformat(s)).days + 1)
                            for b, s, e in jobs)
        print(f"Planned: {len(jobs)} HTTP request(s), {location_days} location-days. "
              "Open-Meteo may count one request as several quota units, so check your limits.")

        for number, (batch, j_start, j_end) in enumerate(jobs, 1):
            print(f"[{number}/{len(jobs)}] {j_start}..{j_end}, {len(batch)} stations")
            ok = process_task(client, connection, batch, j_start, j_end, args.dry_run,
                              totals, repair_only=(args.mode == "recover"))
            if not ok:
                failed_windows.append((j_start, j_end))
            sleep(args.pause)
    except Exception as error:
        # Batches already committed stay in Oracle; recover mode can fill the rest.
        totals["failures"].append(f"Run stopped early: {error}")
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass

    print("\n=== Summary ===")
    print("Expected records       :", totals["expected"])
    print("Valid records          :", totals["valid"])
    print("Processed in Oracle    :", totals["written"], "(dry-run writes nothing)" if args.dry_run else "")
    print("New locations          :", totals["new_locations"])
    for text in totals["warnings"]:
        print("WARNING:", text)
    for text in totals["failures"]:
        print("PROBLEM:", text)

    # CHANGED: SUCCESS only when everything required was validated AND (if writing) processed.
    complete = (not totals["failures"]
                and totals["valid"] == totals["expected"]
                and (args.dry_run or totals["written"] == totals["expected"]))
    if not complete and not args.dry_run:
        first = min([w[0] for w in failed_windows] or [args.start])
        last = max([w[1] for w in failed_windows] or [args.end])
        print("Good batches were kept. To fill the gaps run:")
        print(f"  python scripts/collect_weather.py recover --start {first} --end {last}")
    if args.dry_run and complete:
        print("RESULT: dry-run complete and valid.")
    print("RESULT:", "SUCCESS" if complete else "INCOMPLETE / FAILED")
    return 0 if complete else 1


if __name__ == "__main__":
    sys.exit(main())
#python scripts/collect_weather.py daily --date 2026-12-01 --dry-run   --> to chekc out and validate first then perform the actual insertation.
#python scripts/collect_weather.py historical --start 2026-11-02 --end 2026-11-08
#python scripts/test_connection.py 