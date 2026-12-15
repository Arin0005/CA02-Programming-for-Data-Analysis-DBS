from datetime import datetime
from database import get_connection
from collect_weather import RECOVER_SQL

connection = get_connection()
cursor = connection.cursor()

try:
    # Record original database counts
    cursor.execute("SELECT COUNT(*) FROM WEATHER")
    original_weather_count = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM WEATHER_LOCATIONS")
    original_location_count = cursor.fetchone()[0]

    # Create a temporary test location
    cursor.execute("""
        INSERT INTO WEATHER_LOCATIONS (
            StationCode,
            StationName,
            StationLatitude,
            StationLongitude,
            WeatherLatitude,
            WeatherLongitude,
            Elevation
        )
        VALUES (
            'ZZRECOVERY',
            'Recovery Test Station',
            53.35, -6.26,
            53.35, -6.26,
            10
        )
    """)

    cursor.execute("""
        SELECT WeatherLocationID
        FROM WEATHER_LOCATIONS
        WHERE StationCode = 'ZZRECOVERY'
    """)

    location_id = cursor.fetchone()[0]

    # Three test timestamps
    complete_time = datetime(2026, 12, 1, 0)
    partial_time = datetime(2026, 12, 1, 1)
    missing_time = datetime(2026, 12, 1, 2)

    insert_sql = """
        INSERT INTO WEATHER (
            WeatherLocationID,
            WeatherTimestamp,
            Temperature,
            Rainfall,
            Humidity,
            WindSpeed,
            WindGust,
            Snowfall
        )
        VALUES (:1, :2, :3, :4, :5, :6, :7, :8)
    """

    # Complete record
    cursor.execute(insert_sql, (
        location_id, complete_time,
        10, 2, 80, 15, 25, 0
    ))

    # Partially missing record
    cursor.execute(insert_sql, (
        location_id, partial_time,
        11, None, 85, None, 30, None
    ))

    # Third record is intentionally not inserted

    def get_record(timestamp):
        cursor.execute("""
            SELECT WeatherID, Temperature, Rainfall,
                   Humidity, WindSpeed, WindGust, Snowfall
            FROM WEATHER
            WHERE WeatherLocationID = :1
            AND WeatherTimestamp = :2
        """, (location_id, timestamp))

        return cursor.fetchone()

    complete_before = get_record(complete_time)
    partial_before = get_record(partial_time)

    assert get_record(missing_time) is None

    # Execute the actual production recovery SQL
    recovery_records = [
        (location_id, complete_time, 20, 5, 90, 40, 50, 1),
        (location_id, partial_time, 20, 5, 90, 40, 50, 1),
        (location_id, missing_time, 20, 5, 90, 40, 50, 1)
    ]

    cursor.executemany(RECOVER_SQL, recovery_records)

    complete_after = get_record(complete_time)
    partial_after = get_record(partial_time)
    missing_after = get_record(missing_time)

    # Test 1: Complete record remains unchanged
    assert complete_before == complete_after
    print("TEST 1 PASSED: Complete record unchanged")

    # Test 2: Only missing measurements are filled
    assert partial_after[1:] == (11, 5, 85, 40, 30, 1)
    print("TEST 2 PASSED: Only NULL measurements repaired")

    # Test 3: Missing record is inserted
    assert missing_after is not None
    assert missing_after[1:] == (20, 5, 90, 40, 50, 1)
    print("TEST 3 PASSED: Missing record inserted")

    # Test 4: Existing WeatherIDs remain unchanged
    assert complete_before[0] == complete_after[0]
    assert partial_before[0] == partial_after[0]
    print("TEST 4 PASSED: Existing WeatherIDs preserved")

    print("\nALL RECOVERY TESTS PASSED")

finally:
    # Never permanently store test data
    connection.rollback()
    print("\nRollback completed")

    cursor.execute("SELECT COUNT(*) FROM WEATHER")
    final_weather_count = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM WEATHER_LOCATIONS")
    final_location_count = cursor.fetchone()[0]

    print("WEATHER before:", original_weather_count)
    print("WEATHER after: ", final_weather_count)

    print("WEATHER_LOCATIONS before:", original_location_count)
    print("WEATHER_LOCATIONS after: ", final_location_count)

    cursor.close()
    connection.close()

    assert original_weather_count == final_weather_count
    assert original_location_count == final_location_count

    print("\nDatabase record counts unchanged.")