import pandas as pd
from database import get_connection

locations = pd.read_csv(r"C:\Users\Arin Thamke\Downloads\test_weather_locations.csv")

sql = """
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
        :1, :2, :3, :4, :5, :6, :7
    )
"""

records = list(
    locations.itertuples(index=False, name=None)
)

with get_connection() as connection:

    with connection.cursor() as cursor:

        cursor.executemany(sql, records)

        print("Inserted rows:", cursor.rowcount)

        cursor.execute("""
            SELECT
                WeatherLocationID,
                StationCode,
                StationName,
                WeatherLatitude,
                WeatherLongitude,
                Elevation
            FROM WEATHER_LOCATIONS
            WHERE StationCode IN ('CNLLY', 'HSTON')
            ORDER BY WeatherLocationID
        """)

        print("\nWeather location records:")

        for row in cursor:
            print(row)

        # Undo test insertion
        connection.rollback()

        print("\nTest transaction rolled back.")

        cursor.execute("""
            SELECT COUNT(*) FROM WEATHER_LOCATIONS
        """)

        print("Rows remaining:", cursor.fetchone()[0])