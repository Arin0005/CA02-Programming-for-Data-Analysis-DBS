"""Read-only export of the exact accepted six-month train cohort for Colab."""
import csv
from pathlib import Path
from database import get_connection

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "data/trains/transformed/train_movements_2026-06-17_to_2026-12-16_selected.csv"
OUTPUT = ROOT / "data/trains/transformed/rail_weather_eda.csv"
CODES = ("P222", "A205", "A212", "D910", "D810", "A714", "A213", "A111")

SQL = """
SELECT s.ServiceID AS service_id, s.TrainCode AS train_code,
       TO_CHAR(s.TrainDate,'YYYY-MM-DD') AS train_date,
       s.Origin, s.Destination, m.LocationOrder AS location_order,
       m.LocationCode AS location_code, m.LocationName AS location_name,
       m.LocationType AS location_type,
       m.ScheduledArrival AS scheduled_arrival, m.ScheduledDeparture AS scheduled_departure,
       m.ExpectedArrival AS expected_arrival, m.ExpectedDeparture AS expected_departure,
       m.ActualArrival AS actual_arrival, m.ActualDeparture AS actual_departure,
       m.ArrivalWeatherID AS arrival_weather_id, m.DepartureWeatherID AS departure_weather_id,
       a.Temperature AS arrival_temperature, a.Rainfall AS arrival_rainfall,
       a.Humidity AS arrival_humidity, a.WindSpeed AS arrival_wind_speed,
       a.WindGust AS arrival_wind_gust, a.Snowfall AS arrival_snowfall,
       d.Temperature AS departure_temperature, d.Rainfall AS departure_rainfall,
       d.Humidity AS departure_humidity, d.WindSpeed AS departure_wind_speed,
       d.WindGust AS departure_wind_gust, d.Snowfall AS departure_snowfall
FROM TRAIN_SERVICES s
JOIN TRAIN_MOVEMENTS m ON m.ServiceID = s.ServiceID
LEFT JOIN WEATHER a ON a.WeatherID = m.ArrivalWeatherID
LEFT JOIN WEATHER d ON d.WeatherID = m.DepartureWeatherID
WHERE s.TrainDate >= DATE '2026-06-17'
  AND s.TrainDate < DATE '2026-12-17'
  AND s.TrainCode IN ('P222','A205','A212','D910','D810','A714','A213','A111')
ORDER BY s.TrainCode,s.TrainDate,s.ServiceID,m.LocationOrder
"""

def main():
    if not SOURCE.is_file():
        raise FileNotFoundError(f"Accepted transformed dataset not found: {SOURCE}")
    # Restrict to the approved historical services, not the earlier test imports.
    with SOURCE.open(newline="", encoding="utf-8-sig") as file:
        accepted = {(r["TrainCode"].strip().upper(), r["TrainDate"].strip()[:10],
                     r["Origin"].strip(), r["Destination"].strip(),
                     int(r["LocationOrder"])) for r in csv.DictReader(file)}
    if not accepted:
        raise ValueError("No accepted movements found in the transformed file.")
    conn = get_connection()
    temporary = OUTPUT.with_suffix(".tmp")
    try:
        conn.autocommit = False
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(SQL)
            headers = [c[0].lower() for c in cur.description]
            idx = {c: i for i,c in enumerate(headers)}
            seen, service_ids = set(), set()
            with temporary.open("w", newline="", encoding="utf-8") as file:
                writer = csv.writer(file)
                writer.writerow(headers)
                for batch in iter(lambda: cur.fetchmany(2000), []):
                    for row in batch:
                        key = (str(row[idx["train_code"]]).strip().upper(),
                               row[idx["train_date"]], str(row[idx["origin"]]).strip(),
                               str(row[idx["destination"]]).strip(), int(row[idx["location_order"]]))
                        if key not in accepted:
                            continue
                        if key in seen:
                            raise ValueError(f"Duplicate movement identity in Oracle: {key}")
                        writer.writerow(row)
                        seen.add(key)
                        service_ids.add(row[idx["service_id"]])
            if seen != accepted:
                raise ValueError(f"Oracle export incomplete: {len(seen)} of {len(accepted)} approved movement keys.")
        conn.rollback()
        temporary.replace(OUTPUT)
        print(f"Exported {len(seen):,} movements across {len(service_ids):,} services.")
        print(f"CSV: {OUTPUT}")
        print("Read-only export: Oracle data unchanged.")
    finally:
        conn.close()
        if temporary.exists():
            temporary.unlink()

if __name__ == "__main__":
    main()
