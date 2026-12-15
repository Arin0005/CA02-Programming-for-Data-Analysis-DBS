from database import get_connection
from datetime import timedelta

connection = get_connection()
connection.autocommit = False
cursor = connection.cursor()

try:

    # Select an existing passenger stop with actual times
    cursor.execute("""
        SELECT
            ServiceID,
            LocationOrder,
            LocationName,
            ActualArrival,
            ActualDeparture
        FROM TRAIN_MOVEMENTS
        WHERE LocationType = 'S'
          AND ActualArrival IS NOT NULL
          AND ActualDeparture IS NOT NULL
        FETCH FIRST 1 ROW ONLY
    """)

    original = cursor.fetchone()

    if original is None:
        raise ValueError("No suitable movement found.")

    service_id = original[0]
    location_order = original[1]
    location_name = original[2]
    original_arrival = original[3]
    original_departure = original[4]

    print("Selected ServiceID:", service_id)
    print("Location:", location_name)
    print("Original arrival:", original_arrival)
    print("Original departure:", original_departure)

    merge_sql = """
        MERGE INTO TRAIN_MOVEMENTS t
        USING (
            SELECT
                :1 AS ServiceID,
                :2 AS LocationOrder,
                CAST(:3 AS TIMESTAMP) AS ActualArrival,
                CAST(:4 AS TIMESTAMP) AS ActualDeparture
            FROM DUAL
        ) s
        ON (
            t.ServiceID = s.ServiceID
            AND t.LocationOrder = s.LocationOrder
        )
        WHEN MATCHED THEN
            UPDATE SET
                t.ActualArrival = COALESCE(
                    s.ActualArrival,
                    t.ActualArrival
                ),
                t.ActualDeparture = COALESCE(
                    s.ActualDeparture,
                    t.ActualDeparture
                )
    """

    def get_times():

        cursor.execute("""
            SELECT ActualArrival, ActualDeparture
            FROM TRAIN_MOVEMENTS
            WHERE ServiceID = :1
              AND LocationOrder = :2
        """, (service_id, location_order))

        return cursor.fetchone()

    # ======================================
    # TEST 1: INCOMING NULL VALUES
    # ======================================

    cursor.execute(merge_sql, (
        service_id,
        location_order,
        None,
        None
    ))

    result = get_times()

    assert result[0] == original_arrival
    assert result[1] == original_departure

    print("\nTEST 1 PASSED")
    print("Incoming NULL values did not erase existing data.")

    # ======================================
    # TEST 2: UPDATE WITH NON-NULL VALUE
    # ======================================

    new_departure = original_departure + timedelta(seconds=60)

    cursor.execute(merge_sql, (
        service_id,
        location_order,
        None,
        new_departure
    ))

    result = get_times()

    assert result[0] == original_arrival
    assert result[1] == new_departure

    print("\nTEST 2 PASSED")
    print("Non-NULL departure updated successfully.")
    print("Existing arrival preserved.")

    # ======================================
    # TEST 3: FILL EXISTING MISSING VALUE
    # ======================================

    # Temporarily create a missing arrival
    cursor.execute("""
        UPDATE TRAIN_MOVEMENTS
        SET ActualArrival = NULL
        WHERE ServiceID = :1
          AND LocationOrder = :2
    """, (service_id, location_order))

    assert get_times()[0] is None

    # Recover the missing arrival
    cursor.execute(merge_sql, (
        service_id,
        location_order,
        original_arrival,
        None
    ))

    result = get_times()

    assert result[0] == original_arrival
    assert result[1] == new_departure

    print("\nTEST 3 PASSED")
    print("Missing arrival recovered successfully.")

    print("\nALL NULL PROTECTION TESTS PASSED")

finally:

    connection.rollback()

    print("\nTransaction rolled back.")

    cursor.execute("""
        SELECT ActualArrival, ActualDeparture
        FROM TRAIN_MOVEMENTS
        WHERE ServiceID = :1
          AND LocationOrder = :2
    """, (service_id, location_order)) if "service_id" in locals() else None

    if "service_id" in locals():
        restored = cursor.fetchone()

        assert restored[0] == original_arrival
        assert restored[1] == original_departure

        print("Original arrival restored:", restored[0])
        print("Original departure restored:", restored[1])

    cursor.close()
    connection.close()