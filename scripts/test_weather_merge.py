import pandas as pd
from database import get_connection

locations = pd.read_csv(r"C:\Users\Arin Thamke\Downloads\test_weather_locations.csv")
weather = pd.read_csv(r"C:\Users\Arin Thamke\Downloads\test_weather_records.csv")

weather["WeatherTimestamp"] = pd.to_datetime(
    weather["WeatherTimestamp"], utc=True
).dt.tz_localize(None)


# Weather location MERGE
location_sql = """
    MERGE INTO WEATHER_LOCATIONS t
    USING (
        SELECT
            :1 AS StationCode,
            :2 AS StationName,
            :3 AS StationLatitude,
            :4 AS StationLongitude,
            :5 AS WeatherLatitude,
            :6 AS WeatherLongitude,
            :7 AS Elevation
        FROM dual
    ) s
    ON (t.StationCode = s.StationCode)

    WHEN NOT MATCHED THEN
        INSERT (
            StationCode,
            StationName,
            StationLatitude,
            StationLongitude,
            WeatherLatitude,
            WeatherLongitude,
            Elevation
        )
        VALUES (
            s.StationCode,
            s.StationName,
            s.StationLatitude,
            s.StationLongitude,
            s.WeatherLatitude,
            s.WeatherLongitude,
            s.Elevation
        )
"""


# Hourly weather MERGE
weather_sql = """
    MERGE INTO WEATHER t
    USING (
        SELECT
            :1 AS WeatherLocationID,
            :2 AS WeatherTimestamp,
            :3 AS Temperature,
            :4 AS Rainfall,
            :5 AS Humidity,
            :6 AS WindSpeed,
            :7 AS WindGust,
            :8 AS Snowfall
        FROM dual
    ) s

    ON (
        t.WeatherLocationID = s.WeatherLocationID
        AND t.WeatherTimestamp = s.WeatherTimestamp
    )

    WHEN MATCHED THEN
        UPDATE SET
            t.Temperature = s.Temperature,
            t.Rainfall = s.Rainfall,
            t.Humidity = s.Humidity,
            t.WindSpeed = s.WindSpeed,
            t.WindGust = s.WindGust,
            t.Snowfall = s.Snowfall

    WHEN NOT MATCHED THEN
        INSERT (
            WeatherLocationID,
            WeatherTimestamp,
            Temperature,
            Rainfall,
            Humidity,
            WindSpeed,
            WindGust,
            Snowfall
        )
        VALUES (
            s.WeatherLocationID,
            s.WeatherTimestamp,
            s.Temperature,
            s.Rainfall,
            s.Humidity,
            s.WindSpeed,
            s.WindGust,
            s.Snowfall
        )
"""


location_records = list(
    locations.itertuples(index=False, name=None)
)


def show_counts(cursor):

    for table in ["WEATHER_LOCATIONS", "WEATHER"]:

        cursor.execute(f"SELECT COUNT(*) FROM {table}")

        print(f"{table}: {cursor.fetchone()[0]} rows")


with get_connection() as connection:

    with connection.cursor() as cursor:

        # TEST 1: Initial insertion

        print("\nTEST 1: Initial insertion")

        cursor.executemany(location_sql, location_records)

        cursor.execute("""
            SELECT StationCode, WeatherLocationID
            FROM WEATHER_LOCATIONS
        """)

        location_mapping = dict(cursor.fetchall())

        records = []

        for row in weather.itertuples(index=False):

            records.append((
                location_mapping[row.StationCode],
                row.WeatherTimestamp.to_pydatetime(),
                float(row.temperature_2m),
                float(row.rain),
                float(row.relative_humidity_2m),
                float(row.wind_speed_10m),
                float(row.wind_gusts_10m),
                float(row.snowfall)
            ))

        cursor.executemany(weather_sql, records)

        show_counts(cursor)


        # TEST 2: Repeat the same insertion

        print("\nTEST 2: Duplicate prevention")

        cursor.executemany(location_sql, location_records)
        cursor.executemany(weather_sql, records)

        show_counts(cursor)


        # TEST 3: Update an existing record

        print("\nTEST 3: Updating existing weather")

        original_record = records[0]

        location_id = original_record[0]
        timestamp = original_record[1]

        check_sql = """
            SELECT WeatherID, Temperature
            FROM WEATHER
            WHERE WeatherLocationID = :1
            AND WeatherTimestamp = :2
        """

        cursor.execute(
            check_sql, (location_id, timestamp)
        )

        before = cursor.fetchone()

        print("Before update:", before)

        # Temporarily change temperature
        updated_record = list(original_record)
        updated_record[2] += 1.0

        cursor.execute(weather_sql, updated_record)

        cursor.execute(
            check_sql, (location_id, timestamp)
        )

        after = cursor.fetchone()

        print("After update:", after)

        print("WeatherID unchanged:",
              before[0] == after[0])

        print("Temperature updated:",
              abs(float(after[1]) -
                  float(before[1]) - 1.0) < 0.000001)

        show_counts(cursor)


        # TEST 4: Check for duplicates

        print("\nTEST 4: Duplicate record validation")

        cursor.execute("""
            SELECT COUNT(*)
            FROM (
                SELECT WeatherLocationID, WeatherTimestamp
                FROM WEATHER
                GROUP BY WeatherLocationID, WeatherTimestamp
                HAVING COUNT(*) > 1
            )
        """)

        print("Duplicate weather groups:",
              cursor.fetchone()[0])


        # Rollback all testing changes

        connection.rollback()

        print("\nTEST 5: After rollback")

        show_counts(cursor)