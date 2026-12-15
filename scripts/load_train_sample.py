import pandas as pd
from pathlib import Path
from database import get_connection

# CSV file location
file = (
    Path(__file__).resolve().parents[1]
    / "test_output"
    / "final_train_movements.csv"
)

df = pd.read_csv(file)

# Standardise train codes and dates
df["TrainCode"] = df["TrainCode"].str.strip().str.upper()
df["TrainDate"] = pd.to_datetime(
    df["TrainDate"],
    format="%d %b %Y"
)

service_columns = [
    "TrainCode",
    "TrainDate",
    "TrainOrigin",
    "TrainDestination"
]

services = df[service_columns].drop_duplicates()

# Convert pandas timestamps into Oracle-compatible values
def convert_timestamp(value):
    if pd.isna(value):
        return None

    return pd.Timestamp(value).to_pydatetime()


def convert_text(value):
    if pd.isna(value):
        return None

    return str(value).strip()


print("Train services:", len(services))
print("Train movements:", len(df))

connection = get_connection()
cursor = connection.cursor()

connection.autocommit = False

service_ids = {}

try:

    # Existing database counts
    cursor.execute("SELECT COUNT(*) FROM TRAIN_SERVICES")
    initial_services = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM TRAIN_MOVEMENTS")
    initial_movements = cursor.fetchone()[0]

    print("\nInitial services:", initial_services)
    print("Initial movements:", initial_movements)

    if initial_services != 0 or initial_movements != 0:
        raise ValueError(
            "Train tables are not empty. Test stopped."
        )

    # ======================================
    # INSERT TRAIN SERVICES
    # ======================================

    print("\nInserting train services...", flush=True)

    for row in services.itertuples(index=False):

        generated_id = cursor.var(int)

        cursor.execute("""
            INSERT INTO TRAIN_SERVICES (
                TrainCode,
                TrainDate,
                Origin,
                Destination,
                CollectionStatus
            )
            VALUES (
                :1, :2, :3, :4, 'PENDING'
            )
            RETURNING ServiceID INTO :5
        """, [
            row.TrainCode,
            row.TrainDate.to_pydatetime(),
            row.TrainOrigin,
            row.TrainDestination,
            generated_id
        ])

        service_id = generated_id.getvalue()[0]

        key = (
            row.TrainCode,
            row.TrainDate,
            row.TrainOrigin,
            row.TrainDestination
        )

        service_ids[key] = int(service_id)

    print("Generated ServiceIDs:", len(service_ids))

    # ======================================
    # PREPARE TRAIN MOVEMENTS
    # ======================================

    print("\nPreparing movements...", flush=True)

    movement_records = []

    for row in df.itertuples(index=False):

        key = (
            row.TrainCode,
            row.TrainDate,
            row.TrainOrigin,
            row.TrainDestination
        )

        movement_records.append((
            service_ids[key],
            int(row.LocationOrder),
            convert_text(row.LocationCode),
            convert_text(row.LocationFullName),
            convert_text(row.LocationType),
            convert_timestamp(
                row.ScheduledArrivalTimestampUTC
            ),
            convert_timestamp(
                row.ScheduledDepartureTimestampUTC
            ),
            convert_timestamp(
                row.ExpectedArrivalTimestampUTC
            ),
            convert_timestamp(
                row.ExpectedDepartureTimestampUTC
            ),
            convert_timestamp(
                row.ActualArrivalTimestampUTC
            ),
            convert_timestamp(
                row.ActualDepartureTimestampUTC
            )
        ))

    # ======================================
    # INSERT TRAIN MOVEMENTS
    # ======================================

    print("\nInserting train movements...", flush=True)

    cursor.executemany("""
        INSERT INTO TRAIN_MOVEMENTS (
            ServiceID,
            LocationOrder,
            LocationCode,
            LocationName,
            LocationType,
            ScheduledArrival,
            ScheduledDeparture,
            ExpectedArrival,
            ExpectedDeparture,
            ActualArrival,
            ActualDeparture
        )
        VALUES (
            :1, :2, :3, :4, :5, :6,
            :7, :8, :9, :10, :11
        )
    """, movement_records)

    print("Inserted movements:", cursor.rowcount)

    # Mark successfully collected services
    cursor.executemany("""
        UPDATE TRAIN_SERVICES
        SET CollectionStatus = 'COMPLETED'
        WHERE ServiceID = :1
    """, [(sid,) for sid in service_ids.values()])

    # ======================================
    # VALIDATION
    # ======================================

    cursor.execute("SELECT COUNT(*) FROM TRAIN_SERVICES")
    service_count = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM TRAIN_MOVEMENTS")
    movement_count = cursor.fetchone()[0]

    cursor.execute("""
        SELECT COUNT(*)
        FROM TRAIN_MOVEMENTS m
        LEFT JOIN TRAIN_SERVICES s
            ON m.ServiceID = s.ServiceID
        WHERE s.ServiceID IS NULL
    """)

    orphan_count = cursor.fetchone()[0]

    cursor.execute("""
        SELECT COUNT(*)
        FROM (
            SELECT ServiceID, LocationOrder
            FROM TRAIN_MOVEMENTS
            GROUP BY ServiceID, LocationOrder
            HAVING COUNT(*) > 1
        )
    """)

    duplicate_count = cursor.fetchone()[0]

    print("\n=== VALIDATION RESULTS ===")
    print("Train services:", service_count)
    print("Train movements:", movement_count)
    print("Orphan movements:", orphan_count)
    print("Duplicate movements:", duplicate_count)

    assert service_count == len(services)
    assert movement_count == len(df)
    assert orphan_count == 0
    assert duplicate_count == 0

    connection.commit()

    print("\nALL VALIDATION TESTS PASSED")
    print("Train data permanently saved to Oracle.")

finally:

    # Always undo test inserts
    connection.rollback()

    print("\nFinal database verification:")

    cursor.execute("SELECT COUNT(*) FROM TRAIN_SERVICES")
    print("Final train services:", cursor.fetchone()[0])

    cursor.execute("SELECT COUNT(*) FROM TRAIN_MOVEMENTS")
    print("Final train movements:", cursor.fetchone()[0])

    cursor.close()
    connection.close()