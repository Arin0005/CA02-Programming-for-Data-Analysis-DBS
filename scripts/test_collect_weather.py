"""
test_collect_weather.py - standalone tests for collect_weather.py.

  python scripts/test_collect_weather.py            OFFLINE: fake objects only.
                                                    No Oracle, no internet.
  python scripts/test_collect_weather.py --oracle   Also runs one test on the real
                                                    Oracle DB inside a transaction
                                                    that is ALWAYS rolled back
                                                    (uses a fake station ZZTEST).
                                                    Identity counters may skip numbers.
"""
import sys
import types
import unittest
from datetime import datetime

import numpy as np
import pandas as pd
import requests

import collect_weather as cw

cw.sleep = lambda seconds: None     # never really wait in tests


# ---- fake Open-Meteo objects ------------------------------------------------
class FakeVar:
    def __init__(self, values): self.values = values
    def ValuesAsNumpy(self): return np.array(self.values, dtype="float32")


class FakeHourly:
    def __init__(self, day="2026-11-01", hours=24, interval=3600, nan_at=None, short=False):
        t0 = int(pd.Timestamp(day, tz="UTC").timestamp())
        self.t0, self.n, self.interval = t0, hours, interval
        n = hours - 1 if short else hours
        vals = [float(i) for i in range(n)]
        if nan_at is not None:
            vals[nan_at] = float("nan")
        self.vars = [FakeVar(vals) for _ in range(6)]
    def Time(self): return self.t0
    def TimeEnd(self): return self.t0 + self.n * self.interval
    def Interval(self): return self.interval
    def Variables(self, j): return self.vars[j]


class FakeResponse:
    def __init__(self, lat, lon, **kw):
        self.lat, self.lon, self.kw = lat, lon, kw
    def Latitude(self): return self.lat + 0.01
    def Longitude(self): return self.lon + 0.01
    def Elevation(self): return 20.0
    def Hourly(self): return FakeHourly(**self.kw)


def stations_df():
    return pd.DataFrame({
        "StationCode": ["AAA", "BBB", "CCC"],
        "StationDesc": ["A", "B", "C"],
        "StationLatitude": [53.35, 53.35, 53.4],       # AAA and BBB share coordinates
        "StationLongitude": [-6.25, -6.25, -6.3]})


# ---- fake Oracle -------------------------------------------------------------
class FakeCursor:
    def __init__(self, existing=None):
        self.existing = existing or {}
        self.many = []
    def execute(self, sql, **kw): self.last = sql
    def fetchall(self): return list(self.existing.values())
    def executemany(self, sql, records):
        self.many.append((sql, records))
        if "WEATHER_LOCATIONS" in sql:
            for i, r in enumerate(records, start=100 + len(self.existing)):
                self.existing[r[0]] = (i, r[0], r[2], r[3], r[4], r[5], r[6])


class OfflineTests(unittest.TestCase):
    def test_station_validation(self):
        raw = pd.DataFrame({
            "StationCode": [" AAA ", "BBB", "BBB", None, "ZERO", "NAN", "FAR", "OK2", "OK3"],
            "StationDesc": list("abcdefghi"),
            "StationLatitude": [53.0, 53.1, 53.2, 53.0, 0, "x", 95, 52.0, 52.0],
            "StationLongitude": [-6.0, -6.1, -6.2, -6.0, -6, -6, -6, -7.0, -7.0]})
        valid, warnings, errors = cw.validate_stations(raw)
        self.assertEqual(sorted(valid["StationCode"]), ["AAA", "OK2", "OK3"])  # shared coords kept
        self.assertEqual(len(errors), 2)           # missing code + duplicate code
        self.assertTrue(warnings)

    def test_build_and_validate_ok(self):
        b = stations_df()
        frame, problems = cw.build_frames(
            b, [FakeResponse(r.StationLatitude, r.StationLongitude) for r in b.itertuples()])
        self.assertEqual(problems, [])
        clean, warn, expected = cw.validate_weather(frame, b["StationCode"].tolist(), "2026-11-01", "2026-11-01")
        self.assertEqual((len(clean), expected, warn), (72, 72, []))

    def test_bad_responses(self):
        b = stations_df()
        resp = [FakeResponse(53.35, -6.25, interval=1800),         # wrong interval
                FakeResponse(53.35, -6.25, nan_at=3),               # one missing value
                FakeResponse(53.4, -6.3, short=True)]               # too few values
        frame, problems = cw.build_frames(b, resp)
        self.assertEqual(len(problems), 2)
        clean, warn, expected = cw.validate_weather(frame, b["StationCode"].tolist(), "2026-11-01", "2026-11-01")
        self.assertEqual(len(clean), 23)        # NaN row left out, never zero-filled
        self.assertEqual(expected, 72)
        with self.assertRaises(ValueError):
            cw.build_frames(b, resp[:2])         # response count mismatch

    def test_duplicates_and_wrong_dates(self):
        b = stations_df().iloc[:1]
        frame, _ = cw.build_frames(b, [FakeResponse(53.35, -6.25)])
        doubled = pd.concat([frame, frame.iloc[:2]], ignore_index=True)
        clean, warn, _ = cw.validate_weather(doubled, ["AAA"], "2026-11-01", "2026-11-01")
        self.assertEqual(len(clean), 24)
        clean, warn, _ = cw.validate_weather(frame, ["AAA"], "2026-11-02", "2026-11-02")
        self.assertEqual(len(clean), 0)

    def test_locations_and_records(self):
        b = stations_df()
        frame, _ = cw.build_frames(
            b, [FakeResponse(r.StationLatitude, r.StationLongitude) for r in b.itertuples()])
        cur = FakeCursor()
        mapping, conflicts, inserted = cw.sync_locations(cur, frame.drop_duplicates("StationCode"))
        self.assertEqual((len(mapping), conflicts, inserted), (3, [], 3))
        # second run: nothing inserted, IDs kept
        mapping2, conflicts2, inserted2 = cw.sync_locations(cur, frame.drop_duplicates("StationCode"))
        self.assertEqual((mapping2, conflicts2, inserted2), (mapping, [], 0))
        # conflicting stored location -> reported and excluded
        cur.existing["AAA"] = (100, "AAA", 10.0, 10.0, 10.0, 10.0, 5.0)
        mapping3, conflicts3, _ = cw.sync_locations(cur, frame.drop_duplicates("StationCode"))
        self.assertNotIn("AAA", mapping3)
        self.assertEqual(len(conflicts3), 1)
        # records: native types, naive UTC datetimes, unmapped station skipped
        recs = cw.make_weather_records(frame, mapping3)
        self.assertEqual(len(recs), 48)
        first = recs[0]
        self.assertIs(type(first[0]), int)
        self.assertIs(type(first[2]), float)
        self.assertEqual(first[1], datetime(2026, 11, 1, 0, 0))
        self.assertIsNone(first[1].tzinfo)
        self.assertEqual(len(first), 8)

    def test_windows_and_gaps(self):
        self.assertEqual(list(cw.date_windows("2026-11-01", "2026-11-10", 7)),
                         [("2026-11-01", "2026-11-07"), ("2026-11-08", "2026-11-10")])
        full = [(1, datetime(2026, 11, 1, h)) for h in range(24)]
        partial = [(2, datetime(2026, 11, 1, h)) for h in range(23)]

        class GapCursor(FakeCursor):
            def execute(self, sql, **kw): self.last = sql
            def fetchall(self):
                if "FROM WEATHER_LOCATIONS" in self.last:
                    return [(1, "AAA", 1, 1, 1, 1, 1), (2, "BBB", 1, 1, 1, 1, 1)]
                return full + partial
        gaps = cw.find_gaps(GapCursor(), ["AAA", "BBB", "CCC"], "2026-11-01", "2026-11-01")
        self.assertEqual(gaps, {"2026-11-01": ["BBB", "CCC"]})   # BBB incomplete, CCC absent

    def test_retries_stop(self):
        calls = []
        def always_fail():
            calls.append(1); raise RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            cw.with_retries(always_fail, "x", tries=3)
        self.assertEqual(len(calls), 3)

    def test_arguments(self):
        with self.assertRaises(SystemExit):
            cw.parse_args(["daily", "--date", "2099-01-01"])
        with self.assertRaises(SystemExit):
            cw.parse_args(["historical", "--start", "2026-11-05", "--end", "2026-11-01"])


# =====================  NEW tests for the corrections  =====================
class FakeHttpError(Exception):
    """Looks like a requests HTTPError: has .response.status_code and .headers."""
    def __init__(self, status, headers=None, text="error"):
        super().__init__(text)
        self.response = types.SimpleNamespace(status_code=status, headers=headers or {})


class OpenMeteoRequestsError(Exception):
    """Same class name as the real library's error (the code matches on the name)."""


class FakeConnection:
    def __init__(self, cursor=None):
        self.cur = cursor or FakeCursor()
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
    def cursor(self): return self.cur
    def commit(self): self.commits += 1
    def rollback(self): self.rollbacks += 1
    def close(self): self.closed = True


class FailingCursor(FakeCursor):
    """Locations work, weather writes fail."""
    def executemany(self, sql, records):
        if "WEATHER_LOCATIONS" not in sql:
            raise RuntimeError("boom ORA-12345")
        super().executemany(sql, records)


class RecoverCursor(FakeCursor):
    """Knows no stored weather rows, so every station-day is a gap."""
    def fetchall(self):
        if "FROM WEATHER_LOCATIONS" in self.last:
            return super().fetchall()
        return []


class FakeClient:
    def __init__(self, day="2026-12-01", **kw):
        self.day, self.kw, self.calls = day, kw, 0
    def weather_api(self, url, params):
        self.calls += 1
        return [FakeResponse(a, b, day=self.day, **self.kw)
                for a, b in zip(params["latitude"], params["longitude"])]


class FlakyClient(FakeClient):
    """Batches of exactly one station fail; bigger batches work."""
    def weather_api(self, url, params):
        if len(params["latitude"]) == 1:
            self.calls += 1
            raise RuntimeError("service down")
        return super().weather_api(url, params)


class BadParameterClient:
    def __init__(self): self.calls = 0
    def weather_api(self, url, params):
        self.calls += 1
        raise FakeHttpError(400, text="bad parameter")


class NanElevationResponse(FakeResponse):
    def Elevation(self): return float("nan")


def run_main(argv, stations, client=None, connection=None):
    """Runs cw.main() with fake station list, fake Open-Meteo client and fake Oracle."""
    saved = (cw.fetch_stations, cw.get_db_connection, sys.modules.get("openmeteo_requests"))
    cw.fetch_stations = lambda: (stations, [], [])
    cw.get_db_connection = lambda: connection
    sys.modules["openmeteo_requests"] = types.SimpleNamespace(Client=lambda: client)
    try:
        return cw.main(argv)
    finally:
        cw.fetch_stations, cw.get_db_connection = saved[0], saved[1]
        if saved[2] is None:
            sys.modules.pop("openmeteo_requests", None)
        else:
            sys.modules["openmeteo_requests"] = saved[2]


def weather_frame(code="AAA", lat=53.35, lon=-6.25, day="2026-11-01"):
    b = pd.DataFrame({"StationCode": [code], "StationDesc": ["x"],
                      "StationLatitude": [lat], "StationLongitude": [lon]})
    frame, problems = cw.build_frames(b, [FakeResponse(lat, lon, day=day)])
    assert problems == []
    return frame


class CorrectionTests(unittest.TestCase):
    # ---- 5. retry rules ----
    def test_error_classification(self):
        for error in (FakeHttpError(503), FakeHttpError(429), FakeHttpError(408),
                      requests.exceptions.Timeout(), requests.exceptions.ConnectionError(),
                      TimeoutError(), OpenMeteoRequestsError("Minutely API request limit exceeded.")):
            self.assertTrue(cw.is_temporary(error), repr(error))
        for error in (FakeHttpError(400), FakeHttpError(404), ValueError("x"), ImportError("lxml"),
                      KeyError("k"), requests.exceptions.SSLError(),
                      OpenMeteoRequestsError("Parameter 'x' is invalid"),
                      OpenMeteoRequestsError("Daily API request limit exceeded. Try tomorrow.")):
            self.assertFalse(cw.is_temporary(error), repr(error))

    def test_permanent_error_is_not_retried(self):
        calls = []
        def action():
            calls.append(1)
            raise FakeHttpError(400)
        with self.assertRaises(cw.PermanentError):
            cw.with_retries(action, "x", tries=4)
        self.assertEqual(len(calls), 1)

    def test_retry_after_is_respected(self):
        waits = []
        cw.sleep = waits.append
        try:
            state = {"n": 0}
            def action():
                state["n"] += 1
                if state["n"] == 1:
                    raise FakeHttpError(429, {"Retry-After": "7"})
                return "ok"
            self.assertEqual(cw.with_retries(action, "x"), "ok")
            self.assertEqual(waits, [7.0])

            waits.clear(); state["n"] = 0
            def huge():
                state["n"] += 1
                if state["n"] == 1:
                    raise FakeHttpError(503, {"Retry-After": "99999"})
                return "ok"
            cw.with_retries(huge, "x")
            self.assertEqual(waits, [cw.MAX_RETRY_WAIT])

            waits.clear(); state["n"] = 0
            def unreadable():
                state["n"] += 1
                if state["n"] == 1:
                    raise FakeHttpError(429, {"Retry-After": "soon"})
                return "ok"
            cw.with_retries(unreadable, "x")
            self.assertEqual(waits, [65])        # falls back to the rate-limit wait
        finally:
            cw.sleep = lambda seconds: None

    # ---- 6. --pause ----
    def test_pause_validation(self):
        for bad in ("-1", "nan", "inf", "abc"):
            with self.assertRaises(SystemExit):
                cw.parse_args(["daily", "--date", "2026-11-01", f"--pause={bad}"])
        self.assertEqual(cw.parse_args(["daily", "--date", "2026-11-01", "--pause", "0"]).pause, 0.0)

    # ---- 4. empty station list ----
    def test_empty_station_list_fails(self):
        code = run_main(["daily", "--date", "2026-12-01", "--dry-run"],
                        stations_df().iloc[0:0], FakeClient())
        self.assertEqual(code, 1)

    # ---- 7. finite values, duplicates, exact coverage ----
    def test_non_finite_elevation_rejected(self):
        b = stations_df().iloc[:1]
        frame, problems = cw.build_frames(b, [NanElevationResponse(53.35, -6.25)])
        self.assertEqual(len(problems), 1)
        self.assertTrue(frame.empty)

    def test_conflicting_duplicates_are_flagged(self):
        frame = weather_frame()
        changed = frame.iloc[:2].copy()
        changed["Temperature"] = changed["Temperature"] + 5.0
        both = pd.concat([frame, changed], ignore_index=True)
        clean, warnings, errors, expected = cw.check_weather(both, ["AAA"], "2026-11-01", "2026-11-01")
        self.assertEqual(len(clean), 22)                       # the 2 disputed hours are left out
        self.assertTrue(any("disagree" in e for e in errors))

    def test_exact_coverage_is_enforced(self):
        frame = weather_frame().drop(index=5)
        clean, warnings, errors, expected = cw.check_weather(
            frame, ["AAA", "BBB"], "2026-11-01", "2026-11-01")
        self.assertEqual(expected, 48)
        self.assertTrue(any("AAA (23/24)" in e and "BBB (0/24)" in e for e in errors))
        # rows for stations nobody asked for are dropped
        clean, warnings, errors, _ = cw.check_weather(weather_frame(), ["BBB"], "2026-11-01", "2026-11-01")
        self.assertEqual(len(clean), 0)

    # ---- 2. location tolerances ----
    def test_location_tolerances_and_messages(self):
        loc = weather_frame().drop_duplicates("StationCode")
        cur = FakeCursor()
        cw.sync_locations(cur, loc)                            # inserts the station
        def conflicts_for(column, delta):
            changed = loc.copy()
            changed[column] = changed[column] + delta
            return cw.sync_locations(cur, changed)[1]
        self.assertEqual(conflicts_for("WeatherLatitude", 1e-7), [])
        self.assertEqual(conflicts_for("Elevation", 0.005), [])
        bad = conflicts_for("WeatherLatitude", 1e-5)
        self.assertEqual(len(bad), 1)
        self.assertIn("WeatherLatitude: stored=", bad[0])
        self.assertIn("returned=", bad[0])
        self.assertEqual(len(conflicts_for("Elevation", 0.02)), 1)
        self.assertEqual(len(conflicts_for("StationLatitude", 1e-5)), 1)
        self.assertEqual(len(cur.many), 1)                     # nothing was overwritten or re-inserted

    # ---- 3. recovery never updates complete rows ----
    def test_recover_sql_is_repair_only(self):
        for column in cw.DB_COLUMNS:
            self.assertIn(f"t.{column} = NVL(t.{column}, s.{column})", cw.RECOVER_SQL)
        self.assertIn("WHERE (t.Temperature IS NULL", cw.RECOVER_SQL)
        self.assertNotIn("NVL", cw.WEATHER_SQL)

    def test_write_weather_picks_the_right_sql(self):
        frame = weather_frame()
        for repair, expected_sql in ((True, cw.RECOVER_SQL), (False, cw.WEATHER_SQL)):
            conn = FakeConnection()
            written, errors = cw.write_weather(conn, frame, {"AAA": 1}, repair_only=repair)
            self.assertEqual((written, errors), (24, []))
            self.assertEqual(conn.cur.many[0][0], expected_sql)

    def test_recover_mode_uses_repair_sql_only(self):
        conn = FakeConnection(RecoverCursor())
        code = run_main(["recover", "--start", "2026-12-01", "--end", "2026-12-01"],
                        stations_df(), FakeClient(), conn)
        self.assertEqual(code, 0)
        weather_sqls = [s for s, _ in conn.cur.many if "WEATHER_LOCATIONS" not in s]
        self.assertTrue(weather_sqls)
        self.assertTrue(all(s == cw.RECOVER_SQL for s in weather_sqls))

    # ---- 8. SUCCESS only when everything was processed ----
    def test_success_paths(self):
        self.assertEqual(run_main(["daily", "--date", "2026-12-01", "--dry-run"],
                                  stations_df(), FakeClient()), 0)
        conn = FakeConnection()
        self.assertEqual(run_main(["daily", "--date", "2026-12-01"], stations_df(), FakeClient(), conn), 0)
        self.assertTrue(any(s == cw.WEATHER_SQL for s, _ in conn.cur.many))
        self.assertTrue(conn.closed)

    def test_oracle_write_failure_is_not_success(self):
        conn = FakeConnection(FailingCursor())
        code = run_main(["daily", "--date", "2026-12-01"], stations_df(), FakeClient(), conn)
        self.assertEqual(code, 1)
        self.assertGreaterEqual(conn.rollbacks, 1)

    def test_partial_run_keeps_good_batches_but_fails(self):
        conn = FakeConnection()
        code = run_main(["daily", "--date", "2026-12-01", "--station-batch", "2"],
                        stations_df(), FlakyClient(), conn)      # batches: 2 stations, then 1 station (fails)
        self.assertEqual(code, 1)
        rows = sum(len(r) for s, r in conn.cur.many if s == cw.WEATHER_SQL)
        self.assertEqual(rows, 48)                               # first batch was kept

    def test_permanent_error_stops_the_run(self):
        client = BadParameterClient()
        code = run_main(["daily", "--date", "2026-12-01", "--dry-run", "--station-batch", "1"],
                        stations_df(), client)
        self.assertEqual(code, 1)
        self.assertEqual(client.calls, 1)                        # no retries, no further batches


def oracle_test():
    """Real DB, one transaction, always rolled back."""
    conn = cw.get_db_connection()
    try:
        cur = conn.cursor()
        before = {}
        for t in ("WEATHER_LOCATIONS", "WEATHER"):
            cur.execute(f"SELECT COUNT(*) FROM {t}")
            before[t] = cur.fetchone()[0]
        loc = pd.DataFrame([{"StationCode": "ZZTEST", "StationName": "Test", "StationLatitude": 53.1,
                             "StationLongitude": -6.1, "WeatherLatitude": 53.1, "WeatherLongitude": -6.1,
                             "Elevation": 10.0}])
        mapping, conflicts, inserted = cw.sync_locations(cur, loc)
        assert inserted == 1 and not conflicts and "ZZTEST" in mapping, (mapping, conflicts)
        frame = pd.DataFrame({"StationCode": "ZZTEST",
                              "WeatherTimestamp": pd.date_range("2026-11-01", periods=3, freq=pd.Timedelta(hours=1), tz="UTC"),
                              **{c: [1.0, 2.0, 3.0] for c in cw.DB_COLUMNS}})
        records = cw.make_weather_records(frame, mapping)
        for run in (1, 2):                       # second run must not create duplicates
            cur.executemany(cw.WEATHER_SQL, records)
        cur.execute("SELECT COUNT(*) FROM WEATHER WHERE WeatherLocationID = :1", [mapping["ZZTEST"]])
        assert cur.fetchone()[0] == 3
        # NEW: the recovery MERGE must leave complete rows exactly as they were
        other = cw.make_weather_records(frame.assign(**{c: 9.0 for c in cw.DB_COLUMNS}), mapping)
        cur.executemany(cw.RECOVER_SQL, other)
        cur.execute("SELECT Temperature FROM WEATHER WHERE WeatherLocationID = :1 ORDER BY WeatherTimestamp",
                    [mapping["ZZTEST"]])
        assert [float(r[0]) for r in cur.fetchall()] == [1.0, 2.0, 3.0], "recovery changed a complete row"
        print("Oracle test passed (no duplicates; recovery leaves complete rows unchanged).")
    finally:
        conn.rollback()
        cur = conn.cursor()
        for t, n in before.items():
            cur.execute(f"SELECT COUNT(*) FROM {t}")
            print(f"{t}: {cur.fetchone()[0]} rows after rollback (was {n})")
        conn.close()


if __name__ == "__main__":
    run_oracle = "--oracle" in sys.argv
    if run_oracle:
        sys.argv.remove("--oracle")
    result = unittest.main(exit=False, verbosity=2).result
    if run_oracle and result.wasSuccessful():
        oracle_test()
    sys.exit(0 if result.wasSuccessful() else 1)