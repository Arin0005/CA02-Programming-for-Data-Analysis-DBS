from database import get_connection

connection = get_connection()
cursor = connection.cursor()


def compare_routes(existing, incoming):

    existing_map = {
        row[0]: (row[1], row[2])
        for row in existing
    }

    incoming_map = {
        row[0]: (row[1], row[2])
        for row in incoming
    }

    issues = []

    # Check duplicate location orders
    if len(incoming_map) != len(incoming):
        issues.append("Duplicate LocationOrder detected")

    # Check missing locations
    for order in sorted(existing_map.keys() - incoming_map.keys()):

        issues.append(
            f"Missing location: Order {order}, "
            f"{existing_map[order][0]}"
        )

    # Check additional locations
    for order in sorted(incoming_map.keys() - existing_map.keys()):

        issues.append(
            f"Additional location: Order {order}, "
            f"{incoming_map[order][0]}"
        )

    # Compare locations at matching orders
    for order in sorted(existing_map.keys() & incoming_map.keys()):

        old_code, old_type = existing_map[order]
        new_code, new_type = incoming_map[order]

        if old_code != new_code:

            issues.append(
                f"Location changed at order {order}: "
                f"{old_code} -> {new_code}"
            )

        if old_type != new_type:

            issues.append(
                f"LocationType changed at order {order}: "
                f"{old_type} -> {new_type}"
            )

    return issues


def run_test(name, existing, incoming, expected_safe):

    issues = compare_routes(existing, incoming)

    safe = len(issues) == 0

    print("\n" + "=" * 60)
    print(name)
    print("Existing movements:", len(existing))
    print("Incoming movements:", len(incoming))

    if safe:
        print("Decision: SAFE TO MERGE")
    else:
        print("Decision: MANUAL REVIEW REQUIRED")

        for issue in issues:
            print(" -", issue)

    assert safe == expected_safe

    print("TEST PASSED")


try:

    # Select an existing journey
    cursor.execute("""
        SELECT
            ServiceID,
            TrainCode,
            TrainDate,
            Origin,
            Destination
        FROM TRAIN_SERVICES
        WHERE CollectionStatus = 'COMPLETED'
          AND ServiceID IN (
              SELECT ServiceID
              FROM TRAIN_MOVEMENTS
              GROUP BY ServiceID
              HAVING COUNT(*) >= 5
          )
        ORDER BY ServiceID
        FETCH FIRST 1 ROW ONLY
    """)

    service = cursor.fetchone()

    if service is None:
        raise ValueError("No suitable train service found.")

    service_id = service[0]

    print("Selected ServiceID:", service_id)
    print("TrainCode:", service[1])
    print("TrainDate:", service[2])
    print("Origin:", service[3])
    print("Destination:", service[4])

    cursor.execute("""
        SELECT
            LocationOrder,
            LocationCode,
            LocationType
        FROM TRAIN_MOVEMENTS
        WHERE ServiceID = :1
        ORDER BY LocationOrder
    """, (service_id,))

    existing = cursor.fetchall()

    print("\nOriginal route:")

    for row in existing:
        print(row)

    # ======================================
    # TEST 1: IDENTICAL ROUTE
    # ======================================

    incoming = existing.copy()

    run_test(
        "TEST 1: Identical route",
        existing,
        incoming,
        True
    )

    # ======================================
    # TEST 2: MISSING LOCATION
    # ======================================

    incoming = existing.copy()
    incoming.pop(2)

    run_test(
        "TEST 2: Missing location",
        existing,
        incoming,
        False
    )

    # ======================================
    # TEST 3: ADDITIONAL LOCATION
    # ======================================

    incoming = existing.copy()

    incoming.append((
        max(row[0] for row in existing) + 1,
        "TESTLOCATION",
        "T"
    ))

    run_test(
        "TEST 3: Additional location",
        existing,
        incoming,
        False
    )

    # ======================================
    # TEST 4: DIFFERENT LOCATION CODE
    # ======================================

    incoming = existing.copy()

    order, code, location_type = incoming[2]

    incoming[2] = (
        order,
        "CHANGEDCODE",
        location_type
    )

    run_test(
        "TEST 4: Location code changed",
        existing,
        incoming,
        False
    )

    # ======================================
    # TEST 5: LOCATION TYPE CHANGED
    # ======================================

    incoming = existing.copy()

    order, code, location_type = incoming[2]

    incoming[2] = (
        order,
        code,
        "S" if location_type == "T" else "T"
    )

    run_test(
        "TEST 5: Location type changed",
        existing,
        incoming,
        False
    )

    # ======================================
    # TEST 6: DUPLICATE LOCATION ORDER
    # ======================================

    incoming = existing.copy()
    incoming.append(existing[2])

    run_test(
        "TEST 6: Duplicate location order",
        existing,
        incoming,
        False
    )

    print("\nALL SIX ROUTE STRUCTURE TESTS PASSED")

finally:

    cursor.close()
    connection.close()

    print("\nNo database records modified.")