from database import get_connection
from datetime import timedelta

connection = get_connection()
connection.autocommit = False
cursor = connection.cursor()

# Refresh weather references for one movement
refresh_sql = """
UPDATE TRAIN_MOVEMENTS m
SET
    ArrivalWeatherID = (
        SELECT w.WeatherID
        FROM WEATHER w
        JOIN WEATHER_LOCATIONS wl
            ON w.WeatherLocationID = wl.WeatherLocationID
        WHERE wl.StationCode = m.LocationCode
          AND w.WeatherTimestamp =
              CAST(
                  TRUNC(m.ScheduledArrival, 'HH24')
                  AS TIMESTAMP
              )
    ),
    DepartureWeatherID = (
        SELECT w.WeatherID
        FROM WEATHER w
        JOIN WEATHER_LOCATIONS wl
            ON w.WeatherLocationID = wl.WeatherLocationID
        WHERE wl.StationCode = m.LocationCode
          AND w.WeatherTimestamp =
              CAST(
                  TRUNC(m.ScheduledDeparture, 'HH24')
                  AS TIMESTAMP
              )
    )
WHERE m.ServiceID = :1
  AND m.LocationOrder = :2
"""


def get_movement():

    cursor.execute("""
        SELECT
            ScheduledArrival,
            ScheduledDeparture,
            ArrivalWeatherID,
            DepartureWeatherID
        FROM TRAIN_MOVEMENTS
        WHERE ServiceID = :1
          AND LocationOrder = :2
    """, (service_id, location_order))

    return cursor.fetchone()


def get_weather_id(timestamp):

    if timestamp is None:
        return None

    weather_hour = timestamp.replace(
        minute=0,
        second=0,
        microsecond=0
    )

    cursor.execute("""
        SELECT w.WeatherID
        FROM WEATHER w
        JOIN WEATHER_LOCATIONS wl
            ON w.WeatherLocationID = wl.WeatherLocationID
        WHERE wl.StationCode = :1
          AND w.WeatherTimestamp = :2
    """, (location_code, weather_hour))

    result = cursor.fetchone()

    return result[0] if result else None


def update_times(arrival, departure):

    cursor.execute("""
        UPDATE TRAIN_MOVEMENTS
        SET ScheduledArrival = :1,
            ScheduledDeparture = :2
        WHERE ServiceID = :3
          AND LocationOrder = :4
    """, (
        arrival,
        departure,
        service_id,
        location_order
    ))


def refresh_weather():

    cursor.execute(
        refresh_sql,
        (service_id, location_order)
    )


try:

    # Select a passenger stop with both weather links
    cursor.execute("""
        SELECT
            ServiceID,
            LocationOrder,
            LocationCode,
            LocationName
        FROM TRAIN_MOVEMENTS
        WHERE LocationType = 'S'
          AND ArrivalWeatherID IS NOT NULL
          AND DepartureWeatherID IS NOT NULL
        ORDER BY ServiceID, LocationOrder
        FETCH FIRST 1 ROW ONLY
    """)

    selected = cursor.fetchone()

    if selected is None:
        raise ValueError("No suitable movement found.")

    service_id = selected[0]
    location_order = selected[1]
    location_code = selected[2]
    location_name = selected[3]

    original = get_movement()

    print("Selected ServiceID:", service_id)
    print("Location:", location_name)
    print("Original scheduled arrival:", original[0])
    print("Original scheduled departure:", original[1])
    print("Original ArrivalWeatherID:", original[2])
    print("Original DepartureWeatherID:", original[3])

    # ======================================
    # TEST 1: UNCHANGED TIMESTAMPS
    # ======================================

    refresh_weather()

    assert get_movement() == original

    print("\nTEST 1 PASSED")
    print("Unchanged timestamps preserved weather IDs.")

    # ======================================
    # TEST 2: CHANGE ARRIVAL HOUR
    # ======================================

    new_arrival = original[0] + timedelta(hours=1)
    new_departure = original[1] + timedelta(hours=1)

    expected_arrival_id = get_weather_id(new_arrival)
    expected_departure_id = get_weather_id(new_departure)

    assert expected_arrival_id is not None
    assert expected_departure_id is not None

    update_times(new_arrival, new_departure)

    refresh_weather()

    result = get_movement()

    assert result[2] == expected_arrival_id
    assert result[3] == expected_departure_id

    assert result[2] != original[2]
    assert result[3] != original[3]

    print("\nTEST 2 PASSED")
    print("New arrival:", result[0])
    print("New departure:", result[1])
    print("New ArrivalWeatherID:", result[2])
    print("New DepartureWeatherID:", result[3])

    # ======================================
    # TEST 3: MISSING ARRIVAL TIMESTAMP
    # ======================================

    update_times(None, new_departure)

    refresh_weather()

    result = get_movement()

    assert result[2] is None
    assert result[3] == expected_departure_id

    print("\nTEST 3 PASSED")
    print("Missing arrival cleared its weather reference.")
    print("Departure weather reference preserved.")

    # ======================================
    # TEST 4: WEATHER NOT AVAILABLE
    # ======================================

    unavailable_arrival = original[0] - timedelta(days=365)
    unavailable_departure = original[1] - timedelta(days=365)

    assert get_weather_id(unavailable_arrival) is None
    assert get_weather_id(unavailable_departure) is None

    update_times(
        unavailable_arrival,
        unavailable_departure
    )

    refresh_weather()

    result = get_movement()

    assert result[2] is None
    assert result[3] is None

    print("\nTEST 4 PASSED")
    print("Unavailable weather did not retain outdated IDs.")

    # ======================================
    # TEST 5: RESTORE WEATHER REFERENCES
    # ======================================

    update_times(original[0], original[1])

    refresh_weather()

    assert get_movement() == original

    print("\nTEST 5 PASSED")
    print("Original weather references recovered.")

    print("\nALL FIVE WEATHER REFRESH TESTS PASSED")

finally:

    connection.rollback()

    print("\nTransaction rolled back.")

    if "original" in locals():

        restored = get_movement()

        assert restored == original

        print("Original timestamps restored:", True)
        print("Original weather references restored:", True)

    cursor.close()
    connection.close()