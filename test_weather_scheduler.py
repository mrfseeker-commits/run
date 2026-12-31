"""Offline regression tests. Never read or write the deployed JSON files."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import requests
import weather_scheduler as w
import weather_plan as plan


def forecast(*dates):
    fields = dict(TMP="2", POP="30", PTY="0", SKY="4", WSD="1.4", REH="90")
    items = [dict(fcstDate=d, fcstTime=t[8:], category=k, fcstValue=v)
             for d in dates for t in w.morning_times(d) for k, v in fields.items()]
    r = Mock(status_code=200, ok=True)
    r.json.return_value = {"response": {"header": {"resultCode": "00"},
                                       "body": {"items": {"item": items}}}}
    return r


def select_hours(response, start, *, ultra=False):
    body = response.json()["response"]["body"]["items"]
    body["item"] = [i for i in body["item"] if i["fcstTime"] >= start]
    if ultra:
        body["item"] = [i for i in body["item"] if i["category"] != "POP"]
        for i in body["item"]:
            if i["category"] == "TMP":
                i.update(category="T1H", fcstValue="-4")
            if i["category"] == "PTY":
                i["fcstValue"] = "3"
    return response


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.kma, self.services = [Path(tmp.name) / x for x in ("k.json", "s.json")]
        self.now = datetime.fromisoformat("2026-12-25T02:45+09:00")
        self.sleep = Mock()
        self.get = Mock()
        self.compare = Mock(side_effect=ValueError("optional provider unavailable"))
        for obj, name, replacement in [
            (w, "OUTPUT_FILE", self.kma), (w, "SERVICE_OUTPUT_FILE", self.services),
            (w, "get_kst_now", lambda: self.now), (w.WeatherFetcher, "SERVICE_KEY", "TEST_SECRET"),
            (w.requests, "get", self.get), (w.time, "sleep", self.sleep),
            (w.NaverCompareFetcher, "fetch_hourly_dates", self.compare)
        ]:
            context = patch.object(obj, name, replacement)
            context.start()
            self.addCleanup(context.stop)

    def simulate(self, *responses):
        self.get.side_effect = responses
        with redirect_stdout(io.StringIO()) as out:
            code = w.main()
        self.assertNotIn("TEST_SECRET", out.getvalue())
        for call in self.get.call_args_list:
            self.assertEqual(call.kwargs["timeout"], (5, 15))
        return code

    def test_timeout_then_same_issue_recovers(self):
        self.assertEqual(self.simulate(requests.ConnectTimeout("TEST_SECRET"),
                                      forecast("20261225", "20261226"), Mock(ok=False, status_code=403)), 0)
        self.assertEqual(self.get.call_args_list[0], self.get.call_args_list[1])
        self.sleep.assert_called_once()
        data = json.loads(self.kma.read_text())
        self.assertEqual(data["rows"], data["forecasts"]["20261225"]["rows"])
        self.assertEqual(len(data["rows"]), 5)
        self.assertEqual(data["rows"][0]["humidity"], 90)
        self.assertEqual(data["issued_at"], "2026-12-25T02:00+09:00")

    def test_persistent_timeout_preserves_both_files(self):
        for p in (self.kma, self.services):
            p.write_bytes(b'{"forecasts":{}}')
        self.assertEqual(self.simulate(*[requests.ConnectTimeout("TEST_SECRET")] * 4), w.KMA_NETWORK_DOWN)
        self.assertEqual(self.get.call_count, 4)
        self.assertEqual(self.sleep.call_count, 2)
        self.compare.assert_called_once()
        for p in (self.kma, self.services):
            self.assertEqual(p.read_bytes(), b'{"forecasts":{}}')

    def test_http_recovery_and_optional_provider_failure(self):
        self.services.write_bytes(b'{}')
        self.assertEqual(self.simulate(Mock(status_code=503, ok=False, headers={}),
                                      forecast("20261225", "20261226"), ValueError()), 0)
        self.compare.assert_called_once()
        self.assertEqual(self.services.read_bytes(), b'{}')
        self.assertTrue(self.kma.exists())

    def test_success_both_bundles_after_seven(self):
        self.now = self.now.replace(hour=7)
        self.compare.side_effect = None
        self.compare.return_value = {
            day: {"target_date": day, "services": [
                {"provider_code": "TWC", "rows": [{"time": "12/25 04:00" if day == "20261225"
                                                    else "12/26 04:00"}]}]}
            for day in ("20261225", "20261226")}
        self.assertEqual(self.simulate(forecast("20261225", "20261226")), 0)
        for path in (self.kma, self.services):
            bundle = json.loads(path.read_text())
            self.assertEqual(bundle["target_date"], "20261226")
            self.assertEqual(sorted(bundle["forecasts"]), ["20261225", "20261226"])
        self.get.assert_called_once()

    def test_access_and_quota_stop(self):
        for status in (401, 403, 429):
            self.get.reset_mock()
            self.assertEqual(self.simulate(Mock(status_code=status, ok=False)), 1)
            self.get.assert_called_once()
        self.sleep.assert_not_called()

    def test_missing_key(self):
        with patch.object(w.WeatherFetcher, "SERVICE_KEY", ""):
            self.assertEqual(self.simulate(), 1)
        self.get.assert_not_called()

    def test_incomplete_today_preserves_fallback_but_flags_missing_05_issue(self):
        self.now = self.now.replace(hour=6)
        self.assertEqual(self.simulate(forecast("20261226"), forecast("20261225"), ValueError()), 1)
        days = json.loads(self.kma.read_text())["forecasts"]
        self.assertEqual(days["20261225"]["issued_at"], "2026-12-25T02:00+09:00")
        self.assertEqual(days["20261226"]["issued_at"], "2026-12-25T05:00+09:00")
        self.sleep.assert_not_called()

    def test_inactive_day_alone_does_not_pass(self):
        self.now = self.now.replace(hour=14)
        self.assertEqual(self.simulate(forecast("20261225"), ValueError()), 1)
        self.assertNotIn("20261226", json.loads(self.kma.read_text())["forecasts"])

    def test_midday_missed_bulletin_is_recovered_once(self):
        self.now = datetime.fromisoformat("2026-12-31T08:17+09:00")
        self.assertEqual(self.simulate(forecast("20270101")), 0)
        self.now = self.now.replace(hour=14, minute=52)
        self.get.reset_mock()
        self.get.side_effect = [forecast("20270101")]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(w.main(), 0)
            self.assertEqual(w.main(), 0)
        self.get.assert_called_once()
        self.assertEqual(self.compare.call_count, 3)  # unavailable, independently retried
        for row in json.loads(self.kma.read_text())["rows"]:
            self.assertEqual(row["pop_issued_at"], "2026-12-31T14:00+09:00")

    def fresh_services(self):
        key = w.forecast_days(self.now)[1]
        day = {"target_date": key, "updated_at": self.now.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
               "services": [{"provider_code": code, "rows": [
                   {"time": f"{key[4:6]}/{key[6:]} {h:02d}:00",
                    "updated_at": self.now.strftime("%Y-%m-%d %H:%M")} for h in range(4, 9)]}
                   for code in w.NaverCompareFetcher.PROVIDER_ORDER]}
        w.save_json(self.services, day)
        return day

    def test_quarter_hour_skips_all_calls_and_writes(self):
        self.now = self.now.replace(hour=14, minute=17)
        self.assertEqual(self.simulate(forecast("20261226")), 0)
        self.fresh_services()
        self.get.reset_mock()
        self.compare.reset_mock()
        with patch.object(w, "save_json") as write:
            for _ in range(3):
                self.now += timedelta(minutes=15)
                self.assertEqual(self.simulate(), 0)
            write.assert_not_called()
        self.get.assert_not_called()
        self.compare.assert_not_called()
        self.now += timedelta(minutes=15)
        self.assertEqual(self.simulate(), 0)
        self.compare.assert_called_once()
        self.get.assert_not_called()

    def test_only_short_refreshes_within_comparison_window(self):
        self.now = self.now.replace(hour=14, minute=9)
        self.fresh_services()
        self.assertEqual(self.simulate(forecast("20261226")), 0)
        self.now = self.now.replace(minute=10)
        self.assertEqual(self.simulate(forecast("20261226")), 0)
        self.assertEqual([c.kwargs["params"]["base_time"] for c in self.get.call_args_list], ["1100", "1400"])
        self.compare.assert_not_called()

    def test_compare_incomplete_bad_clock_and_missing_provider(self):
        key = "20261225"
        d = self.fresh_services()
        self.assertFalse(w.comparison_due(self.now, key, d))
        self.assertTrue(w.comparison_due(self.now, key, {**d, "services": d["services"][:2]}))
        self.assertTrue(w.comparison_due(self.now, key, {**d, "updated_at": "bad"}))
        d["services"][0]["rows"].pop()
        self.assertTrue(w.comparison_due(self.now, key, d))

    def test_midnight_keeps_date_and_seven_advances_it(self):
        for dt, day in [("2026-12-31T23:47", "20270101"), ("2027-01-01T00:02", "20270101"),
                        ("2027-01-01T06:47", "20270101"), ("2027-01-01T07:02", "20270102")]:
            self.assertEqual(w.forecast_days(datetime.fromisoformat(dt + "+09:00"))[1], day)

    def test_preflight_agrees_with_collector_and_retry_scope(self):
        self.now = self.now.replace(hour=14)
        self.assertEqual(self.simulate(forecast("20261226")), 0)
        self.fresh_services()
        read = plan.read_bundle
        def temp_read(path):
            return read(self.kma if path == "weather_data.json" else self.services)
        with patch.object(plan, "read_bundle", temp_read), redirect_stdout(io.StringIO()):
            self.assertFalse(plan.check(self.now))
            self.services.unlink()
            self.assertTrue(plan.check(self.now))
            self.assertFalse(plan.check(self.now, "kma"))
            self.fresh_services()
            self.kma.unlink()
            self.assertTrue(plan.check(self.now))
            self.assertFalse(plan.check(self.now, "comparison"))

    def test_seven_selects_prefetched_morning_without_calling_providers(self):
        self.now = self.now.replace(hour=6, minute=57)
        self.assertEqual(self.simulate(forecast("20261225", "20261226"),
                                       select_hours(forecast("20261225"), "0700", ultra=True)), 0)
        today = self.fresh_services()
        self.now += timedelta(minutes=15)
        tomorrow = self.fresh_services()
        w.save_date_bundle(self.services, {"20261225": today, "20261226": tomorrow}, "20261225")
        self.compare.reset_mock()
        self.get.reset_mock()
        self.assertEqual(self.simulate(), 0)
        for path in (self.kma, self.services):
            self.assertEqual(json.loads(path.read_text())["target_date"], "20261226")
        self.get.assert_not_called()
        self.compare.assert_not_called()

    def test_retry_only_comparison_when_kma_is_fresh(self):
        self.now = self.now.replace(hour=14)
        self.compare.side_effect = requests.ConnectTimeout()
        self.assertEqual(self.simulate(forecast("20261226")), w.COMPARISON_NETWORK_DOWN)
        self.get.reset_mock()
        self.compare.side_effect = None
        self.compare.return_value = {"20261226": self.fresh_services()}
        self.services.unlink()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(w.main(comparison_only=True), 0)
        self.get.assert_not_called()
        self.assertTrue(self.services.exists())

    def test_both_network_failures_retry_both(self):
        self.compare.side_effect = requests.ReadTimeout()
        self.assertEqual(self.simulate(*[requests.ConnectTimeout()] * 4), w.BOTH_NETWORK_DOWN)
        self.assertEqual(self.simulate(Mock(status_code=403, ok=False)), w.COMPARISON_NETWORK_KMA_ERROR)

    def test_retry_ultra_without_repeating_short_or_comparison(self):
        self.assertEqual(self.simulate(forecast("20261225", "20261226"),
                                       requests.ConnectTimeout(), requests.ConnectTimeout()), w.KMA_NETWORK_PARTIAL)
        self.get.reset_mock()
        self.compare.reset_mock()
        self.get.side_effect = [select_hours(forecast("20261225"), "0400", ultra=True)]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(w.main(kma_only=True), 0)
            self.assertEqual(w.main(kma_only=True), 0)
        self.get.assert_called_once()
        self.assertTrue(self.get.call_args.args[0].endswith("getUltraSrtFcst"))
        self.compare.assert_not_called()

    def test_no_previous_request_when_previous_already_cached(self):
        self.now = self.now.replace(hour=11)
        self.assertEqual(self.simulate(forecast("20261226")), 0)
        self.now = self.now.replace(hour=14)
        self.get.reset_mock()
        self.assertEqual(self.simulate(requests.ConnectTimeout(), requests.ConnectTimeout()), w.KMA_NETWORK_DOWN)
        self.assertEqual(self.get.call_count, 2)

    def test_ultra_on_hour_base_does_not_trigger_repeated_requests(self):
        self.now = self.now.replace(hour=5, minute=47)
        ultra = select_hours(forecast("20261225"), "0600", ultra=True)
        for item in ultra.json()["response"]["body"]["items"]["item"]:
            item.update(baseDate="20261225", baseTime="0500", nx=67, ny=101)
        self.assertEqual(self.simulate(forecast("20261225", "20261226"), ultra), 0)
        self.get.reset_mock()
        self.now += timedelta(minutes=15)
        self.assertEqual(self.simulate(), 0)
        self.get.assert_not_called()
        self.now = self.now.replace(minute=47)
        self.assertEqual(self.simulate(select_hours(forecast("20261225"), "0700", ultra=True)), 0)
        self.get.assert_called_once()
        self.assertEqual(self.get.call_args.kwargs["params"]["base_time"], "0630")

    def test_older_short_bulletin_cannot_hide_behind_recent_ultra(self):
        self.now = self.now.replace(hour=5, minute=13)
        slots = {f"0{h}:00": {"issued_at": "2026-12-25T04:30+09:00",
                               "pop_issued_at": "2026-12-25T02:00+09:00"} for h in range(4, 9)}
        self.assertEqual(w.missing_short_hours(self.now, "20261225", slots),
                         ["06:00", "07:00", "08:00"])

    def test_unchanged_bundles_have_no_timestamp_only_write(self):
        self.now = self.now.replace(hour=14)
        self.compare.side_effect = None
        self.compare.return_value = {"20261226": {"target_date": "20261226", "services": [
            {"provider_code": "TWC", "rows": [{"time": "12/26 06:00",
                                               "updated_at": "2026-12-25 14:00"}]}]}}
        self.assertEqual(self.simulate(forecast("20261226")), 0)
        self.compare.return_value["20261226"]["updated_at"] = "2026-12-25 05:50 UTC"
        with patch.object(w, "save_json") as write:
            self.assertEqual(self.simulate(forecast("20261226")), 0)
            write.assert_not_called()

    def test_no_success_for_stale_fallback_after_network_outage(self):
        self.now = self.now.replace(hour=14)
        self.assertEqual(self.simulate(requests.ConnectTimeout(), requests.ConnectTimeout(),
                                       forecast("20261226")), w.KMA_NETWORK_DOWN)
        self.assertEqual(json.loads(self.kma.read_text())["issued_at"], "2026-12-25T11:00+09:00")

    def test_repeated_05_bulletin_can_confirm_only_06_to_08(self):
        self.now = self.now.replace(hour=5, minute=13)
        def latest():
            return select_hours(forecast("20261225", "20261226"), "0600")
        self.assertEqual(self.simulate(latest(), forecast("20261225", "20261226"), ValueError()), 0)
        self.now = self.now.replace(minute=43)
        with patch.object(w, "save_json") as write:
            self.assertEqual(self.simulate(latest(), ValueError()), 0)
            write.assert_not_called()

    def test_incomplete_data_and_older_issue_do_not_replace_cache(self):
        prior = dict(target_date="20261225", issued_at="2026-12-25T02:00+09:00",
                     rows=w.extract_required_hours(forecast("20261225").json()["response"]
                         ["body"]["items"]["item"], w.morning_times("20261225")))
        w.save_json(self.kma, prior)
        bad = forecast("20261225")
        bad.json.return_value["response"]["body"]["items"]["item"][0]["fcstValue"] = "nan"
        self.assertEqual(self.simulate(bad), 0)  # short cache valid, malformed ultra ignored
        self.get.assert_called_once()
        self.assertTrue(self.get.call_args.args[0].endswith("getUltraSrtFcst"))
        self.assertEqual(json.loads(self.kma.read_text()), prior)

    def test_cutover_and_delivery_buffer(self):
        self.assertEqual(w.get_target_times(self.now.replace(hour=6, minute=59))[0], "202612250400")
        self.assertEqual(w.get_target_times(self.now.replace(hour=7, minute=0))[0], "202612260400")
        for minute, expected in [(9, "2026122423"), (10, "2026122502")]:
            issued = w.WeatherFetcher.base_candidates(self.now.replace(minute=minute))[0]
            self.assertEqual(issued.strftime("%Y%m%d%H"), expected)

    def test_clock_for_hourly_ultra(self):
        for clock, expected in [("00:17", "202612242330"), ("04:44", "202612250330"),
                                ("04:45", "202612250430"), ("05:13", "202612250430")]:
            now = datetime.fromisoformat("2026-12-25T" + clock + "+09:00")
            self.assertEqual(w.ultra_issue(now).strftime("%Y%m%d%H%M"), expected)

    def test_05_issue_plus_ultra_and_previous_issue_slots(self):
        self.now = self.now.replace(hour=5, minute=13)
        morning = select_hours(forecast("20261225"), "0600")
        items = morning.json()["response"]["body"]["items"]["item"]
        items.extend(forecast("20261226").json()["response"]["body"]["items"]["item"])
        ultra = select_hours(forecast("20261225"), "0500", ultra=True)
        self.assertEqual(self.simulate(morning, forecast("20261225"), ultra), 0)
        days = json.loads(self.kma.read_text())["forecasts"]
        rows = days["20261225"]["rows"]
        self.assertEqual([r["issued_at"][11:16] for r in rows],
                         ["02:00", "04:30", "05:00", "05:00", "05:00"])
        self.assertEqual(rows[1]["pop_issued_at"][11:16], "02:00")
        self.assertEqual(rows[1]["pop"], 30)
        self.assertEqual(rows[1]["temp"], -4)
        self.assertEqual(rows[2]["temp"], 2)
        self.assertTrue(all(r["source"] == "short" for r in days["20261226"]["rows"]))
        self.assertTrue(self.get.call_args.args[0].endswith("/getUltraSrtFcst"))
        self.assertEqual(self.get.call_args.kwargs["params"]["base_time"], "0430")

    def test_ultra_snow_does_not_replace_short_pop(self):
        self.now = self.now.replace(hour=5, minute=47)
        ultra = select_hours(forecast("20261225"), "0600", ultra=True)
        self.assertEqual(self.simulate(forecast("20261225", "20261226"), ultra), 0)
        rows = json.loads(self.kma.read_text())["rows"]
        self.assertEqual([r["pty"] for r in rows], [0, 0, 3, 3, 3])
        self.assertEqual(rows[2]["pop"], 30)
        self.assertEqual(rows[2]["pop_issued_at"][11:16], "05:00")
        self.assertEqual(rows[2]["issued_at"][11:16], "05:30")

    def test_missing_hour_and_bad_ultra_never_create_dummy_rows(self):
        hour_map = {"20261225": {}}
        raw = select_hours(forecast("20261225"), "0600", ultra=True)
        items = raw.json()["response"]["body"]["items"]["item"]
        self.assertFalse(w.merge_hours(hour_map, items, self.now, ultra=True))
        self.assertEqual(self.simulate(select_hours(forecast("20261225"), "0600"),
                                       ValueError(), raw), 1)
        self.assertFalse(self.kma.exists())

    def test_ultra_rejected_for_wrong_grid_bad_humidity_or_stale_base(self):
        raw = select_hours(forecast("20261225"), "0600", ultra=True)
        for i in raw.json()["response"]["body"]["items"]["item"]:
            if i["fcstTime"] == "0600":
                i["nx"] = 1
            elif i["fcstTime"] == "0700":
                i["baseTime"] = "0130"
            elif i["category"] == "REH":
                i["fcstValue"] = "-99"
        self.assertEqual(self.simulate(forecast("20261225", "20261226"), raw), 0)
        self.assertTrue(all(r["source"] == "short" for r in json.loads(self.kma.read_text())["rows"]))

    def test_comparison_still_published_after_both_kma_requests_fail(self):
        self.compare.side_effect = None
        self.compare.return_value = {"20261225": {"target_date": "20261225", "services": [
            {"provider_code": "TWC", "rows": [{"time": "12/25 06:00", "updated_at": "2026-12-25 01:20"}]}]}}
        self.kma.write_bytes(b'{"forecasts":{}}')
        self.assertEqual(self.simulate(*[requests.ConnectTimeout()] * 4), w.KMA_NETWORK_DOWN)
        self.assertEqual(self.kma.read_bytes(), b'{"forecasts":{}}')
        self.assertEqual(json.loads(self.services.read_text())["services"][0]["provider_code"], "TWC")

    def test_merge_comparison_uses_same_date_and_newer_hour_only(self):
        def day(*rows):
            return {"target_date": "20261225", "services": [{"provider_code": "TWC",
                "rows": [dict(time=t, updated_at=s) for t, s in rows]}]}
        old = day(("12/25 04:00", "03:00"), ("12/25 05:00", "03:00"), ("12/25 06:00", "03:00"))
        new = day(("12/25 05:00", "02:00"), ("12/25 06:00", "04:00"), ("12/26 07:00", "05:00"))
        merged = w.merge_service_day(old, new)["services"][0]["rows"]
        self.assertEqual([r["updated_at"] for r in merged], ["03:00", "03:00", "04:00"])

    def test_repeat_short_does_not_erase_ultra_and_newer_pop_can_be_added(self):
        key = "20261225"
        slots = {key: {}}
        def items(resp):
            return resp.json()["response"]["body"]["items"]["item"]
        short = items(forecast(key))
        w.merge_hours(slots, short, self.now.replace(hour=2, minute=0))
        ultra = items(select_hours(forecast(key), "0600", ultra=True))
        w.merge_hours(slots, ultra, self.now.replace(hour=5, minute=30), ultra=True)
        for item in short:
            if item["category"] == "POP":
                item["fcstValue"] = "70"
        w.merge_hours(slots, short, self.now.replace(hour=5, minute=0))
        row = slots[key]["06:00"]
        self.assertEqual((row["temp"], row["pty"], row["pop"]), (-4, 3, 70))
        self.assertEqual(row["issued_at"][11:16], "05:30")

    def test_cached_short_needs_only_ultra(self):
        self.now = self.now.replace(hour=4, minute=47)
        day = "20261225"
        w.save_json(self.kma, dict(target_date=day, issued_at="2026-12-25T02:00+09:00",
                     rows=w.extract_required_hours(forecast(day).json()["response"]
                         ["body"]["items"]["item"], w.morning_times(day))))
        ultra = select_hours(forecast(day), "0500", ultra=True)
        self.assertEqual(self.simulate(ultra), 0)
        self.get.assert_called_once()
        self.assertTrue(self.get.call_args.args[0].endswith("getUltraSrtFcst"))
        bundle = json.loads(self.kma.read_text())
        self.assertEqual(bundle["rows"][0]["source"], "short")
        self.assertEqual(bundle["rows"][1]["source"], "ultra")
        self.assertEqual(bundle["rows"][1]["pop_issued_at"][11:16], "02:00")
        self.assertEqual(bundle["issued_at"][11:16], "04:30")

    def test_decimal_codes_and_numeric_hour(self):
        ultra = select_hours(forecast("20261225"), "0600", ultra=True)
        for row in ultra.json()["response"]["body"]["items"]["item"]:
            row["fcstTime"] = int(row["fcstTime"])
            if row["category"] in {"PTY", "SKY"}:
                row["fcstValue"] += ".0"
        self.assertEqual(self.simulate(forecast("20261225", "20261226"), ultra), 0)
        self.assertEqual(json.loads(self.kma.read_text())["rows"][2]["pty"], 3)
        with self.assertRaises(ValueError):
            w.category_number("2.5")

    def test_portal_returns_top_of_hour_for_half_hour_request(self):
        self.now = self.now.replace(hour=5, minute=3)
        ultra = select_hours(forecast("20261225"), "0500", ultra=True)
        for i in ultra.json()["response"]["body"]["items"]["item"]:
            i.update(baseDate="20261225", baseTime="0400", nx=67, ny=101)
        self.assertEqual(self.simulate(forecast("20261225", "20261226"), ultra), 0)
        self.assertEqual(self.get.call_args.kwargs["params"]["base_time"], "0430")
        rows = json.loads(self.kma.read_text())["rows"]
        self.assertEqual([r["source"] for r in rows], ["short"] + ["ultra"] * 4)
        self.assertTrue(all(r["issued_at"][11:16] == "04:00" for r in rows[1:]))
        self.assertTrue(all(r["pop_issued_at"][11:16] == "02:00" for r in rows))

    def test_ultra_tie_keeps_short_probability_and_ultra_conditions(self):
        self.now = self.now.replace(hour=5, minute=47)
        ultra = select_hours(forecast("20261225"), "0600", ultra=True)
        for i in ultra.json()["response"]["body"]["items"]["item"]:
            i.update(baseDate="20261225", baseTime="0500", nx=67, ny=101)
        self.assertEqual(self.simulate(forecast("20261225", "20261226"), ultra), 0)
        rows = json.loads(self.kma.read_text())["rows"]
        self.assertEqual((rows[2]["source"], rows[2]["temp"], rows[2]["pop"]), ("ultra", -4, 30))
        self.assertEqual(self.simulate(forecast("20261225", "20261226"), ValueError()), 0)
        self.assertEqual(json.loads(self.kma.read_text())["rows"][2], rows[2])

    def test_new_runner_collects_only_kma(self):
        self.get.side_effect = [forecast("20261225", "20261226"), ValueError()]
        self.services.write_bytes(b'{"unmodified":true}')
        with redirect_stdout(io.StringIO()):
            self.assertEqual(w.main(kma_only=True), 0)
        self.compare.assert_not_called()
        self.assertEqual(self.services.read_bytes(), b'{"unmodified":true}')
        self.assertEqual(len(json.loads(self.kma.read_text())["rows"]), 5)

    def test_ultra_transport_failure_preserves_short_and_requests_retry(self):
        self.assertEqual(self.simulate(forecast("20261225", "20261226"),
                                       requests.ReadTimeout(), requests.ReadTimeout()), w.KMA_NETWORK_PARTIAL)
        self.assertEqual(len(json.loads(self.kma.read_text())["rows"]), 5)

    def test_quota_stop_overrides_previous_network_failure(self):
        self.assertEqual(self.simulate(requests.ConnectionError(), requests.ConnectionError(),
                                       Mock(status_code=429, ok=False)), 1)
        self.assertEqual(self.get.call_count, 3)

    def test_bad_payload_http_and_tls_do_not_request_new_runner(self):
        self.assertEqual(self.simulate(ValueError(), ValueError()), 1)
        self.assertEqual(self.simulate(*[Mock(status_code=503, ok=False, headers={})] * 4), 1)
        self.assertEqual(self.simulate(requests.exceptions.SSLError("TEST_SECRET")), 1)

    def test_comparison_only_without_transport_error_is_not_retryable(self):
        self.compare.side_effect = None
        self.compare.return_value = {"20261225": {"target_date": "20261225", "services": [
            {"provider_code": "TWC", "rows": [{"time": "12/25 06:00"}]}]}}
        self.assertEqual(self.simulate(Mock(status_code=401, ok=False)), w.COMPARISON_ONLY)
        self.assertTrue(self.services.exists())


def simulate_kma_outage():
    """Manual Actions drill only. Exercise the real connection and exit-code path."""
    with tempfile.TemporaryDirectory() as tmp, patch.object(w, "OUTPUT_FILE", Path(tmp) / "test.json"), \
            patch.object(w.WeatherFetcher, "SERVICE_KEY", "offline"), \
            patch.object(w.requests, "get", side_effect=requests.ConnectTimeout()) as get, \
            patch.object(w.time, "sleep"):
        result = w.main(kma_only=True)
    if result != w.KMA_NETWORK_DOWN or get.call_count < 4:
        raise AssertionError("Expected exhausted KMA requests")
    print(f"DRILL: simulated {get.call_count} KMA timeouts on the first runner only")
    return result
