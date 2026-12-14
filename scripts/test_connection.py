from database import get_connection

with get_connection() as connection:

    print("Oracle connection successful!")

    with connection.cursor() as cursor:

        tables = [
            "TRAIN_SERVICES",
            "TRAIN_MOVEMENTS",
            "WEATHER_LOCATIONS",
            "WEATHER"
        ]

        for table in tables:

            cursor.execute(f"SELECT COUNT(*) FROM {table}")

            print(f"{table}: {cursor.fetchone()[0]} rows")