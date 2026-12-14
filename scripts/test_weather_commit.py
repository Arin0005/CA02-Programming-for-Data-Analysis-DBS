import pandas as pd
from database import get_connection

locations = pd.read_csv(r"C:\Users\Arin Thamke\Downloads\test_weather_locations.csv")
weather = pd.read_csv(r"C:\Users\Arin Thamke\Downloads\test_weather_records.csv")

# Convert timestamps to UTC without timezone information
weather["WeatherTimestamp"] = pd.to_datetime(
    weather["WeatherTimestamp"], utc=True
).dt.tz_localize(None)

with get_connection() as connection:

    with connection.cursor() as cursor:

        # 1. Insert weather locations
        location_sql = """
            INSERT INTO WEATHER_LOCATIONS (
                StationCode,
                StationName,
                StationLatitude,
                StationLongitude,
                WeatherLatitude,
                WeatherLongitude,
                Elevation
            )
            VALUES (:1, :2, :3, :4, :5, :6, :7)
        """

        cursor.executemany(
            location_sql,
            list(locations.itertuples(
                index=False, name=None
            ))
        )

        print("Locations inserted:", cursor.rowcount)

        # 2. Retrieve generated location IDs
        cursor.execute("""
            SELECT StationCode, WeatherLocationID
            FROM WEATHER_LOCATIONS
        """)

        location_mapping = dict(cursor.fetchall())

        print("\nLocation mapping:")
        print(location_mapping)

        # 3. Prepare hourly weather records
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

        # 4. Insert hourly weather
        weather_sql = """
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

        cursor.executemany(weather_sql, records)

        print("\nWeather records inserted:",
              cursor.rowcount)

        # 5. Validate the relationship
        cursor.execute("""
            SELECT
                l.StationCode,
                COUNT(w.WeatherID),
                MIN(w.WeatherTimestamp),
                MAX(w.WeatherTimestamp)
            FROM WEATHER_LOCATIONS l
            JOIN WEATHER w
                ON l.WeatherLocationID = w.WeatherLocationID
            GROUP BY l.StationCode
            ORDER BY l.StationCode
        """)

        print("\nWeather records per station:")

        for row in cursor:
            print(row)

        # 6. Display sample database records
        cursor.execute("""
            SELECT *
            FROM WEATHER
            ORDER BY WeatherID
            FETCH FIRST 5 ROWS ONLY
        """)

        print("\nSample weather records:")

        for row in cursor:
            print(row)

        # 7. Roll back the test
        connection.commit()

        print("\nWeather data committed successfully.")

        for table in ["WEATHER_LOCATIONS", "WEATHER"]:

            cursor.execute(f"SELECT COUNT(*) FROM {table}")

            print(f"{table}: {cursor.fetchone()[0]} rows")