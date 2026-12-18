"""
collect_train_movements.py - Step 1 of the manual train ETL pipeline.

Collects historical Irish Rail movements for the eight selected train codes
by default. Use --trains to select other codes, or --all-trains to explicitly
read the entire master list. The master list is never changed.

Keeps services starting or ending at Dublin Connolly or Dublin Heuston,
excluding Heuston-Tralee in either direction. Saves the complete returned
stop list, including timing points and cancelled locations.

Raw CSV snapshots: data/trains/raw/<date>/<code>_<timestamp>.csv
Progress: data/trains/progress.csv

OK: snapshot saved; EMPTY: API returned no data (not proof of no service);
EXCLUDED: route outside scope; FAILED: request or XML error.
Re-run the same command to resume. Use --retry-empty for empty responses
or --refresh to deliberately re-download all selected requests.

This script does not connect to Oracle or modify train_ids.csv.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
import threading
import argparse
import csv
import math
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import pandas as pd
import requests

ROOT = Path(__file__).resolve().parent.parent
MASTER_FILE = ROOT / "data" / "train_ids.csv"
TRAIN_DIR = ROOT / "data" / "trains"
RAW_DIR = TRAIN_DIR / "raw"
PROGRESS_FILE = TRAIN_DIR / "progress.csv"

MOVEMENTS_URL = "https://api.irishrail.ie/realtime/realtime.asmx/getTrainMovementsXML"
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
DUBLIN_NAMES = {"dublin heuston", "dublin connolly"}
SELECTED_TRAINS = ("P222", "A205", "A212", "D910", "D810", "A714", "A213", "A111")

XML_COLUMNS = ["TrainCode", "TrainDate", "TrainOrigin", "TrainDestination",
               "LocationCode", "LocationFullName", "LocationOrder", "LocationType",
               "StopType", "ScheduledArrival", "ScheduledDeparture",
               "ExpectedArrival", "ExpectedDeparture", "Arrival", "Departure",
               "AutoArrival", "AutoDepart"]
REQUIRED_XML = ["TrainCode", "TrainDate", "TrainOrigin", "TrainDestination",
                "LocationCode", "LocationOrder", "LocationType"]
RAW_COLUMNS = ["RequestedTrainCode", "RequestedDate", "CollectedAtUTC"] + XML_COLUMNS
PROGRESS_COLUMNS = ["TrainCode", "TrainDate", "Status", "Rows", "Detail",
                    "UpdatedAtUTC", "Snapshot"]
MAX_RETRY_AFTER = 900
RATE_LOCK = threading.Lock()
RATE_UNTIL = 0.0
RATE_STOP = threading.Event()

def wait_for_rate_gate():
    while True:
        if RATE_STOP.is_set():
            raise RateLimited("Shared rate-limit stop")
        with RATE_LOCK:
            remaining = RATE_UNTIL - time.monotonic()
        if remaining <= 0:
            return
        RATE_STOP.wait(min(remaining, 1.0))

def pause_all(seconds):
    global RATE_UNTIL
    with RATE_LOCK:
        RATE_UNTIL = max(RATE_UNTIL, time.monotonic() + seconds)


# Helpers shared with transform_movements.py
def normalise_code(value):
    return str(value).strip().upper()


def clean_text(value):
    return " ".join(str(value).split())


def api_date(day):
    return f"{day.day:02d} {MONTHS[day.month - 1]} {day.year}"


def parse_api_date(text):
    text = str(text).strip()
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    try:
        d, m, y = text.split()
        return date(int(y), MONTHS.index(m.title()) + 1, int(d))
    except (ValueError, TypeError):
        return None


def route_eligibility(origin, destination):
    o, d = clean_text(origin).lower(), clean_text(destination).lower()
    if o not in DUBLIN_NAMES and d not in DUBLIN_NAMES:
        return False, "does not start or end at Dublin Connolly/Heuston"
    if {o, d} == {"dublin heuston", "tralee"}:
        return False, "Heuston-Tralee excluded for now"
    return True, ""


def local_name(tag):
    return tag.split("}")[-1]


def now_text():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def non_negative_float(text):
    value = float(text)
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("must be a finite number, 0 or more")
    return value


def positive_int(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def read_train_codes():
    if not MASTER_FILE.exists():
        raise SystemExit(f"Master list not found: {MASTER_FILE}")
    df = pd.read_csv(MASTER_FILE, dtype=str, keep_default_na=False)
    column = next((c for c in df.columns
                   if c.strip().lower() in ("traincode", "trainid", "train_code", "train_id")), None)
    if column is None:
        raise SystemExit(f"No train code column in {MASTER_FILE}. Columns: {list(df.columns)}")
    codes = [normalise_code(c) for c in df[column] if str(c).strip()]
    if not codes or any(not re.fullmatch(r"[A-Z0-9]+", c) for c in codes):
        raise SystemExit("Master list has no train codes or contains invalid codes.")
    return list(dict.fromkeys(codes))


class FetchFailed(Exception):
    pass


class RateLimited(FetchFailed):
    """HTTP 429 that is still blocking after the allowed retries."""


def retry_after_seconds(response):
    value = response.headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
        except Exception:
            return None


def request_movements(session, code, day, tries=3, timeout=(10, 30)):
    """Returns the XML bytes, or raises FetchFailed / RateLimited."""
    last = "unknown problem"
    for attempt in range(1, tries + 1):
        wait = 5 * attempt
        wait_for_rate_gate()
        try:
            response = session.get(MOVEMENTS_URL,
                                   params={"TrainId": code, "TrainDate": api_date(day)},
                                   timeout=timeout)
        except (requests.Timeout, requests.ConnectionError) as error:
            last = f"network error: {error}"
        else:
            if response.status_code == 200:
                return response.content
            if response.status_code == 429:
                wait = retry_after_seconds(response)
                if wait is None:
                    wait = 60 * attempt
                if wait > MAX_RETRY_AFTER:
                    RATE_STOP.set()
                    raise RateLimited(f"HTTP 429, Retry-After {wait:.0f}s is too long to wait")
                pause_all(wait)
                if attempt == tries:
                    RATE_STOP.set()
                    raise RateLimited(f"HTTP 429 after {tries} attempts")
                last = "HTTP 429 (rate limited)"
            elif response.status_code == 408 or response.status_code >= 500:
                last = f"HTTP {response.status_code}"
            else:
                raise FetchFailed(f"HTTP {response.status_code}")   # permanent: no retry
        if attempt < tries:
            print(f"    {code} {day}: {last}; waiting {wait:.0f}s then retrying")
            time.sleep(wait)
    raise FetchFailed(f"{last} after {tries} attempts")


def parse_movements_xml(content):
    """List of row dicts; [] = the API returned no data. ValueError if malformed."""
    try:
        root = ET.fromstring(content)
    except ET.ParseError as error:
        raise ValueError(f"malformed XML: {error}")
    if local_name(root.tag) != "ArrayOfObjTrainMovements":
        raise ValueError(f"unexpected root element <{local_name(root.tag)}>")
    rows = []
    for element in root:
        if local_name(element.tag) != "objTrainMovements":
            raise ValueError(f"unexpected element <{local_name(element.tag)}>")
        row = {local_name(child.tag): (child.text or "").strip() for child in element}
        missing = [name for name in REQUIRED_XML if name not in row]
        if missing:
            raise ValueError(f"row lacks fields {missing}")
        rows.append(row)
    return rows


# ---------------------------------------------------- progress and raw files
def read_progress():
    """{(code, ISO date): (status, snapshot)}. Last valid line wins; damaged lines are skipped."""
    latest = {}
    if PROGRESS_FILE.exists():
        with open(PROGRESS_FILE, newline="", encoding="utf-8") as handle:
            reader = csv.reader(handle)
            header = next(reader, None)
            if header is not None and header != PROGRESS_COLUMNS:
                raise SystemExit("Old or incompatible progress.csv format. Back up the old raw folder and progress.csv before using this version.")
            for row in reader:
                if len(row) == len(PROGRESS_COLUMNS) and row[0] != "TrainCode":
                    latest[(row[0], row[1])] = (row[2], row[6])
    return latest


def log_progress(code, day, status, rows=0, detail="", snapshot=""):
    PROGRESS_FILE.parent.mkdir(parents=True, exist_ok=True)
    is_new = not PROGRESS_FILE.exists() or PROGRESS_FILE.stat().st_size == 0
    needs_break = False
    if not is_new:                                  # an interrupted write may lack its newline
        with open(PROGRESS_FILE, "rb") as check:
            check.seek(-1, os.SEEK_END)
            needs_break = check.read(1) != b"\n"
    with open(PROGRESS_FILE, "a", newline="", encoding="utf-8") as handle:
        if needs_break:
            handle.write("\n")
        writer = csv.writer(handle)
        if is_new:
            writer.writerow(PROGRESS_COLUMNS)
        writer.writerow([code, day.isoformat(), status, rows, detail, now_text(), snapshot])
        handle.flush()
        os.fsync(handle.fileno())


def save_raw(rows, code, day):
    """
    Every collection is its own file, written as .tmp and then renamed, so a crash never
    leaves a half-written snapshot and earlier snapshots are kept for inspection.
    Returns the path relative to data/trains/raw.
    """
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    folder = RAW_DIR / day.isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^A-Z0-9]", "_", code)
    final, temporary = folder / f"{name}_{stamp}.csv", folder / f"{name}_{stamp}.tmp"
    records = [{**{c: row.get(c, "") for c in XML_COLUMNS},
                "RequestedTrainCode": code, "RequestedDate": day.isoformat(),
                "CollectedAtUTC": now_text()} for row in rows]
    pd.DataFrame(records, columns=RAW_COLUMNS).to_csv(temporary, index=False)
    os.replace(temporary, final)
    return f"{day.isoformat()}/{final.name}"


def is_done(progress, code, day):
    """Done = EMPTY/EXCLUDED, or OK with its snapshot file still present."""
    entry = progress.get((code, day.isoformat()))
    if entry is None:
        return False
    status, snapshot = entry
    if status == "OK":
        return bool(snapshot) and (RAW_DIR / snapshot).exists()
    return status in ("EMPTY", "EXCLUDED")


def collect_one(session, code, day):
    """Returns (status, rows_saved, detail, snapshot). RateLimited is NOT caught here."""
    try:
        rows = parse_movements_xml(request_movements(session, code, day))
    except RateLimited:
        raise
    except FetchFailed as error:
        return "FAILED", 0, f"REQUEST: {error}", ""
    except ValueError as error:
        return "FAILED", 0, f"MALFORMED: {error}", ""
    if not rows:
        return "EMPTY", 0, "API returned no data (not proof the train did not run)", ""
    origin, destination = rows[0]["TrainOrigin"], rows[0]["TrainDestination"]
    eligible, reason = route_eligibility(origin, destination)
    if not eligible:
        return "EXCLUDED", 0, f"{origin} -> {destination}: {reason}", ""
    return "OK", len(rows), f"{origin} -> {destination}", save_raw(rows, code, day)


# ------------------------------------------------------------------- main
def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--date", help="one service date, YYYY-MM-DD")
    parser.add_argument("--start", help="first date of a range")
    parser.add_argument("--end", help="last date of a range")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--trains", nargs="+", metavar="CODE",
                           help="only these train codes (defaults to the eight selected codes)")
    selection.add_argument("--all-trains", action="store_true",
                           help="explicitly use all codes from train_ids.csv")
    parser.add_argument("--retry-empty", action="store_true",
                        help="retry EMPTY results without re-fetching successful snapshots")
    parser.add_argument("--batch-size", type=positive_int, default=100)
    parser.add_argument("--delay", type=non_negative_float, default=1.0)
    parser.add_argument("--batch-pause", type=non_negative_float, default=5.0)
    parser.add_argument("--workers", type=positive_int, default=10)
    parser.add_argument("--limit", type=positive_int)
    parser.add_argument("--refresh", action="store_true",
                        help="download again even if already done")
    args = parser.parse_args(argv)
    if args.workers > 10:
        parser.error("--workers must not exceed 10")
    if args.trains:
        args.trains = list(dict.fromkeys(normalise_code(c) for c in args.trains if c.strip()))
        if not args.trains or not all(re.fullmatch(r"[A-Z0-9]+", c) for c in args.trains):
            parser.error("--trains needs plain train codes such as P222 A205")
    try:
        if args.date and not (args.start or args.end):
            args.start = args.end = args.date
        elif args.start and args.end and not args.date:
            pass
        else:
            parser.error("give --date, or both --start and --end")
        first, last = date.fromisoformat(args.start), date.fromisoformat(args.end)
    except ValueError:
        parser.error("dates must look like 2026-12-07")
    if first > last:
        parser.error("--start must not be after --end")
    if last > date.today():
        parser.error("dates in the future cannot be collected")
    args.days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    return args


def main(argv=None):
    args = parse_args(argv)
    codes = read_train_codes() if args.all_trains else (args.trains or list(SELECTED_TRAINS))
    progress = read_progress()

    todo = [(code, day) for day in args.days for code in codes
            if args.refresh or not is_done(progress, code, day)
            or (args.retry_empty and progress.get((code, day.isoformat()), ("", ""))[0] == "EMPTY")]
    already = len(codes) * len(args.days) - len(todo)
    if args.limit:
        todo = todo[:args.limit]
    print(f"{len(codes)} unique train codes x {len(args.days)} day(s). "
          f"{already} already done, {len(todo)} request(s) to make.")

    counts, failed = {}, []
    RATE_STOP.clear()
    global RATE_UNTIL
    RATE_UNTIL = 0.0

    def worker(code, day):
        # Sessions are not shared across threads. Only the main thread logs progress.
        with requests.Session() as session:
            return collect_one(session, code, day)

    try:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for start in range(0, len(todo), args.batch_size):
                batch = todo[start:start + args.batch_size]
                print(f"Batch {start // args.batch_size + 1}: {len(batch)} request(s)")
                for offset in range(0, len(batch), args.workers):
                    wave = batch[offset:offset + args.workers]
                    futures = {pool.submit(worker, code, day): (code, day) for code, day in wave}
                    for future in as_completed(futures):
                        code, day = futures[future]
                        try:
                            status, rows, detail, snapshot = future.result()
                        except RateLimited as error:
                            RATE_STOP.set()
                            status, rows, detail, snapshot = "FAILED", 0, f"RATE LIMITED: {error}", ""
                        except Exception as error:
                            status, rows, detail, snapshot = "FAILED", 0, f"WORKER: {error}", ""
                        log_progress(code, day, status, rows, detail, snapshot)
                        counts[status] = counts.get(status, 0) + 1
                        print(f"  {code} {day}: {status} | rows: {rows} | {detail}")
                        if status == "FAILED":
                            failed.append((code, day, detail))
                    if RATE_STOP.is_set():
                        print("Rate limit stop. Progress saved; wait before resuming.")
                        return 3
                    if offset + args.workers < len(batch):
                        time.sleep(args.delay)
                if start + args.batch_size < len(todo):
                    time.sleep(args.batch_pause)
    except KeyboardInterrupt:
        print("Interrupted. Completed logged requests are saved; resume with the same command.")
        return 130

    print("\n=== Summary ===")
    for status in ("OK", "EMPTY", "EXCLUDED", "FAILED"):
        print(f"{status:9}: {counts.get(status, 0)}")
    if failed:
        print("Failed requests are retried the next time you run this command.")
    print("Raw snapshots:", RAW_DIR)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
