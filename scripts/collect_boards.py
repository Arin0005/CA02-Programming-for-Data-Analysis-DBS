
"""
collect_boards.py - Collect unique train services from
Heuston and Connolly station boards.

A train is identified using three columns:
    1. Traincode
    2. Origin
    3. Destination

If all three columns match:
    Increase TimesSeen by 1.

If any of the three columns differ:
    Add a new row with TimesSeen = 1.

Only trains with Locationtype O or D are collected.

Saved to: data/train_ids.csv

No raw train data is saved or modified.
"""

#This page was originally written by claude and changes have been made by GPT.

import sys
import pandas as pd
from pathlib import Path

from common import (
    DUBLIN_STATIONS,
    BOARD_URL,
    now_utc,
    log_failure,
    fetch_xml
)


# Location of the train IDs CSV file
TRAIN_IDS_FILE = Path("data/train_ids.csv")

# Columns used to identify a unique train service
KEY_COLUMNS = ["Traincode", "Origin", "Destination"]

# All columns required in the CSV file
COLUMNS = ["Traincode", "Origin", "Destination", "TimesSeen"]


def collect_once(when=None):
    """Fetch station boards and update the train IDs CSV."""

    when = when or now_utc()

    added = 0
    updated = 0
    failed = 0

    # Load the existing train IDs file
    if TRAIN_IDS_FILE.exists():
        train_ids = pd.read_csv(
            TRAIN_IDS_FILE,
            dtype={
                "Traincode": str,
                "Origin": str,
                "Destination": str
            },
            keep_default_na=False
        )
    else:
        train_ids = pd.DataFrame(columns=COLUMNS)

    # Track trains already processed during this poll
    seen_this_poll = set()

    # Fetch Heuston and Connolly station boards
    for code in DUBLIN_STATIONS:

        try:
            board = fetch_xml(
                BOARD_URL,
                {"StationCode": code}
            )

        except Exception as error:
            failed += 1
            log_failure("board", code, error, when)
            continue

        for row in board:

            # Skip trains without a train code
            if not row.get("Traincode"):
                continue

            # Only keep trains starting or ending at the station
            if row.get("Locationtype") not in ("O", "D"):
                continue

            # Extract the three identifying values
            traincode = str(row.get("Traincode") or "").strip()
            origin = str(row.get("Origin") or "").strip()
            destination = str(row.get("Destination") or "").strip()

            # Skip incomplete train records
            if not traincode or not origin or not destination:
                continue

            # Create a unique combination
            train_key = (traincode, origin, destination)

            # Avoid counting the same train twice in one poll
            if train_key in seen_this_poll:
                continue

            seen_this_poll.add(train_key)

            # Check whether all three columns match
            match = (
                (train_ids["Traincode"] == traincode)
                & (train_ids["Origin"] == origin)
                & (train_ids["Destination"] == destination)
            )

            if match.any():

                # Existing train: increase TimesSeen
                train_ids.loc[match, "TimesSeen"] = (
                    train_ids.loc[match, "TimesSeen"] + 1
                )

                updated += 1

            else:

                # New combination: add a new row
                new_row = pd.DataFrame([{
                    "Traincode": traincode,
                    "Origin": origin,
                    "Destination": destination,
                    "TimesSeen": 1
                }])

                train_ids = pd.concat(
                    [train_ids, new_row],
                    ignore_index=True
                )

                added += 1

    # Save only if records were added or updated
    if added > 0 or updated > 0:

        TRAIN_IDS_FILE.parent.mkdir(
            parents=True,
            exist_ok=True
        )

        train_ids.to_csv(
            TRAIN_IDS_FILE,
            index=False
        )

    print(f"New train services added: {added}")
    print(f"Existing train services updated: {updated}")
    print(f"Total train services: {len(train_ids)}")

    # Preserve the original function's return format
    return added + updated, failed


def main():

    saved, failed = collect_once()

    print(f"Rows saved: {saved} | stations failed: {failed}")

    # If both station boards failed, mark the run as failed
    if failed == len(DUBLIN_STATIONS):
        sys.exit(1)


if __name__ == "__main__":
    main()
