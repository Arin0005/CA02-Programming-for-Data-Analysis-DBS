from database import get_connection

connection = get_connection()
connection.autocommit = False
cursor = connection.cursor()


def get_counts():

    cursor.execute("SELECT COUNT(*) FROM TRAIN_SERVICES")
    services = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM TRAIN_MOVEMENTS")
    movements = cursor.fetchone()[0]

    return services, movements


# MERGE for train services
service_merge = """
MERGE INTO TRAIN_SERVICES t
USING (
    SELECT
        :1 AS TrainCode,
        :2 AS TrainDate,
        :3 AS Origin,
        :4 AS Destination
    FROM DUAL
) s
ON (
    t.TrainCode = s.TrainCode
    AND t.TrainDate = s.TrainDate
    AND t.Origin = s.Origin
    AND t.Destination = s.Destination
)
WHEN NOT MATCHED THEN
    INSERT (
        TrainCode,
        TrainDate,
        Origin,
        Destination,
        CollectionStatus
    )
    VALUES (
        s.TrainCode,
        s.TrainDate,
        s.Origin,
        s.Destination,
        'PENDING'
    )
"""


# MERGE for train movements
movement_merge = """
MERGE INTO TRAIN_MOVEMENTS t
USING (
    SELECT
        :1 AS ServiceID,
        :2 AS LocationOrder,
        :3 AS LocationCode,
        :4 AS LocationName,
        :5 AS LocationType,
        :6 AS ScheduledArrival,
        :7 AS ScheduledDeparture,
        :8 AS ExpectedArrival,
        :9 AS ExpectedDeparture,
        :10 AS ActualArrival,
        :11 AS ActualDeparture
    FROM DUAL
) s
ON (
    t.ServiceID = s.ServiceID
    AND t.LocationOrder = s.LocationOrder
)

WHEN MATCHED THEN
    UPDATE SET
        t.LocationCode = s.LocationCode,
        t.LocationName = s.LocationName,
        t.LocationType = s.LocationType,
        t.ScheduledArrival = s.ScheduledArrival,
        t.ScheduledDeparture = s.ScheduledDeparture,
        t.ExpectedArrival = s.ExpectedArrival,
        t.ExpectedDeparture = s.ExpectedDeparture,
        t.ActualArrival = s.ActualArrival,
        t.ActualDeparture = s.ActualDeparture

WHEN NOT MATCHED THEN
    INSERT (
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
        s.ServiceID,
        s.LocationOrder,
        s.LocationCode,
        s.LocationName,
        s.LocationType,
        s.ScheduledArrival,
        s.ScheduledDeparture,
        s.ExpectedArrival,
        s.ExpectedDeparture,
        s.ActualArrival,
        s.ActualDeparture
    )
"""


def get_service_id(service):

    cursor.execute("""
        SELECT ServiceID
        FROM TRAIN_SERVICES
        WHERE TrainCode = :1
          AND TrainDate = :2
          AND Origin = :3
          AND Destination = :4
    """, service)

    return cursor.fetchone()[0]


def get_weather_links():

    cursor.execute("""
        SELECT
            ServiceID,
            LocationOrder,
            ArrivalWeatherID,
            DepartureWeatherID
        FROM TRAIN_MOVEMENTS
        ORDER BY ServiceID, LocationOrder
    """)

    return cursor.fetchall()


try:

    initial_counts = get_counts()
    initial_links = get_weather_links()

    print("Initial services:", initial_counts[0])
    print("Initial movements:", initial_counts[1])

    # ======================================
    # TEST 1: EXISTING TRAIN SERVICES
    # ======================================

    cursor.execute("""
        SELECT
            ServiceID,
            TrainCode,
            TrainDate,
            Origin,
            Destination,
            CollectionStatus
        FROM TRAIN_SERVICES
        ORDER BY ServiceID
    """)

    existing_services = cursor.fetchall()

    service_records = [
        row[1:5] for row in existing_services
    ]

    print("\nMerging existing services...", flush=True)

    cursor.executemany(
        service_merge,
        service_records
    )

    assert get_counts() == initial_counts

    # Check that existing IDs and statuses remain unchanged
    cursor.execute("""
        SELECT
            ServiceID,
            TrainCode,
            TrainDate,
            Origin,
            Destination,
            CollectionStatus
        FROM TRAIN_SERVICES
        ORDER BY ServiceID
    """)

    assert cursor.fetchall() == existing_services

    print("TEST 1 PASSED")
    print("No duplicate services created.")
    print("Existing ServiceIDs and statuses preserved.")


    # ======================================
    # TEST 2: EXISTING TRAIN MOVEMENTS
    # ======================================

    cursor.execute("""
        SELECT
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
        FROM TRAIN_MOVEMENTS
        ORDER BY ServiceID, LocationOrder
    """)

    existing_movements = cursor.fetchall()

    print("\nMerging existing movements...", flush=True)

    cursor.executemany(
        movement_merge,
        existing_movements
    )

    assert get_counts() == initial_counts
    assert get_weather_links() == initial_links

    print("TEST 2 PASSED")
    print("No duplicate movements created.")
    print("All existing weather references preserved.")


    # ======================================
    # TEST 3: UPDATE EXISTING MOVEMENT
    # ======================================

    original = existing_movements[0]

    modified = list(original)

    # Temporary change to the location name
    modified[3] = "MERGE_TEST_LOCATION"

    cursor.execute(
        movement_merge,
        modified
    )

    cursor.execute("""
        SELECT LocationName
        FROM TRAIN_MOVEMENTS
        WHERE ServiceID = :1
          AND LocationOrder = :2
    """, (original[0], original[1]))

    assert cursor.fetchone()[0] == "MERGE_TEST_LOCATION"
    assert get_counts() == initial_counts
    assert get_weather_links() == initial_links

    # Restore original movement
    cursor.execute(movement_merge, original)

    print("\nTEST 3 PASSED")
    print("Existing movement updated successfully.")
    print("No additional movement created.")


    # ======================================
    # TEST 4: INSERT NEW TRAIN SERVICE
    # ======================================

    sample = existing_services[0]

    new_service = (
        "ZZMERGE",
        sample[2],
        sample[3],
        sample[4]
    )

    cursor.execute(service_merge, new_service)

    new_id = get_service_id(new_service)

    assert get_counts()[0] == initial_counts[0] + 1

    # Merge the same new service again
    cursor.execute(service_merge, new_service)

    assert get_service_id(new_service) == new_id
    assert get_counts()[0] == initial_counts[0] + 1

    print("\nTEST 4 PASSED")
    print("New ServiceID:", new_id)
    print("Repeated merge reused the same ServiceID.")


    # ======================================
    # TEST 5: INSERT NEW MOVEMENT
    # ======================================

    new_movement = list(original)

    new_movement[0] = new_id
    new_movement[1] = 1

    cursor.execute(movement_merge, new_movement)

    assert get_counts()[1] == initial_counts[1] + 1

    # Merge the same movement again
    cursor.execute(movement_merge, new_movement)

    assert get_counts()[1] == initial_counts[1] + 1

    print("\nTEST 5 PASSED")
    print("New movement inserted successfully.")
    print("Repeated merge created no duplicate.")


    print("\n=== COUNTS BEFORE ROLLBACK ===")

    counts = get_counts()

    print("Train services:", counts[0])
    print("Train movements:", counts[1])

    print("\nALL FIVE MERGE TESTS PASSED")


finally:

    connection.rollback()

    print("\n=== AFTER ROLLBACK ===")

    final_counts = get_counts()

    print("Train services:", final_counts[0])
    print("Train movements:", final_counts[1])

    print(
        "Original counts restored:",
        final_counts == initial_counts
    )

    print(
        "Original weather references preserved:",
        get_weather_links() == initial_links
    )

    cursor.close()
    connection.close()