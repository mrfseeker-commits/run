import json
import random
import time
import requests
import math
import os
from pathlib import Path
from datetime import datetime, timedelta, timezone
from weather_plan import (base_candidates, cached_hours, comparison_due, forecast_days,
                          get_kst_now, missing_short_hours, morning_times, needs_selection, read_saved_dates,
                          short_requests, stamp, ultra_due, ultra_issue)
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

# --- Configuration ---
# Daejeon Yuseong-gu Guseong-dong (Grid X=67, Y=101)
GRID_X = 67
GRID_Y = 101
OUTPUT_FILE = "weather_data.json"
SERVICE_OUTPUT_FILE = "service_weather_data.json"
NAVER_COMPARE_REGION_CODE = "07200124"

class KmaStop(Exception):
    """A different issue time cannot fix configuration or access errors."""


class KmaTransportError(requests.RequestException):
    """Connection or read timeout persisted after the per-request retries."""


class WeatherFetcher:
    """
    Fetches weather from Korea Open Data Portal (공공데이터포털).
    Uses VilageFcstInfoService_2.0 for much faster response.
    """
    BASE_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getVilageFcst"
    SERVICE_KEY = os.environ.get("DATA_GO_KR_API_KEY", "")
    
    base_candidates = staticmethod(base_candidates)

    @classmethod
    def fetch_forecast(cls, nx, ny, issued, *, ultra=False):
        url = cls.BASE_URL.rsplit("/", 1)[0] + "/getUltraSrtFcst" if ultra else cls.BASE_URL
        if not cls.SERVICE_KEY:
            raise KmaStop("missing key")
        params = {
            "serviceKey": cls.SERVICE_KEY, "numOfRows": 1000, "pageNo": 1, "dataType": "JSON",
            "base_date": issued.strftime("%Y%m%d"), "base_time": issued.strftime("%H%M"),
            "nx": nx, "ny": ny,
        }
        # Both issues use the same host. Retry a transient error once per issue.
        for attempt in (1, 2):
            started = time.monotonic()
            try:
                resp = requests.get(url, params=params, timeout=(5, 15))
                if resp.status_code in (400, 401, 403, 429) or (
                        not resp.ok and "Retry-After" in resp.headers):
                    raise KmaStop(f"HTTP {resp.status_code}")
                if resp.status_code not in (500, 502, 503, 504):
                    break
                reason = f"HTTP {resp.status_code}"
                failure = requests.RequestException
            except requests.exceptions.SSLError:
                raise KmaStop("TLS error") from None
            except (requests.Timeout, requests.ConnectionError) as exc:
                reason = type(exc).__name__
                failure = KmaTransportError
            # Never print request URLs, response bodies or exception messages.
            print(f"KMA {issued.isoformat(timespec='minutes')} try={attempt} "
                  f"{reason} elapsed={time.monotonic() - started:.1f}s", flush=True)
            if attempt == 2:
                raise failure("retry budget exhausted") from None
            time.sleep(2 + random.uniform(0, 2))
        if not resp.ok:
            raise ValueError("KMA HTTP " + str(resp.status_code))
        response = resp.json().get("response", {})
        code = response.get("header", {}).get("resultCode")
        if code != "00":
            raise ValueError("KMA result " + (code if isinstance(code, str) and code.isdigit() else "unknown"))
        items = response.get("body", {}).get("items", {}).get("item", [])
        if not isinstance(items, list) or not items:
            raise ValueError("KMA response has no forecast items")
        return items


class NaverCompareFetcher:
    BASE_URL = "https://weather.naver.com/compare/{region_code}"
    PROVIDER_NAMES = {
        "KMA": "기상청",
        "TWC": "웨더채널",
        "WEATHERNEWS": "웨더뉴스",
        "ACCUWEATHER": "아큐웨더",
    }
    PROVIDER_ORDER = {
        "ACCUWEATHER": 0,
        "TWC": 1,
        "WEATHERNEWS": 2,
    }

    @classmethod
    def fetch_hourly_services(cls, region_code=NAVER_COMPARE_REGION_CODE, start_hour=4, end_hour=8, target_date=None):
        target_date = target_date or get_target_times()[0][:8]
        return cls.fetch_hourly_dates([target_date], region_code, start_hour, end_hour)[target_date]

    @classmethod
    def fetch_hourly_dates(cls, date_keys, region_code=NAVER_COMPARE_REGION_CODE, start_hour=4, end_hour=8):
        url = cls.BASE_URL.format(region_code=region_code)
        response = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
        response.raise_for_status()
        response.encoding = "utf-8"
        payload = cls.extract_block_api_result(response.text)
        return {key: cls.parse_hourly_payload(payload, start_hour, end_hour, key) for key in date_keys}

    @classmethod
    def parse_hourly_services(cls, html, start_hour=4, end_hour=8, target_date=None):
        return cls.parse_hourly_payload(cls.extract_block_api_result(html), start_hour, end_hour, target_date)

    @classmethod
    def parse_hourly_payload(cls, block_api_result, start_hour, end_hour, target_date):
        choice_result = block_api_result.get("results", {}).get("choiceResult", {})
        hourly_map = choice_result.get("compareHourlyFcast~~1", {}).get("domesticHourlyListMap", {})
        services = []

        for provider_code, rows in hourly_map.items():
            if provider_code == "KMA":
                continue

            service_target_date = target_date or ""
            normalized_rows = []
            updated_at = ""

            for row in rows:
                try:
                    hour = int(str(row.get("aplTm", "")).zfill(2))
                except ValueError:
                    continue
                if hour < start_hour or hour > end_hour:
                    continue
                row_date = str(row.get("aplYmd", ""))
                if not service_target_date:
                    service_target_date = row_date
                if row_date != service_target_date:
                    continue

                normalized = cls.normalize_hourly_row(row)
                normalized_rows.append(normalized)
                if not updated_at:
                    updated_at = normalized.get("updated_at", "")

            if normalized_rows:
                services.append({
                    "provider": cls.PROVIDER_NAMES.get(provider_code, provider_code),
                    "provider_code": provider_code,
                    "updated_at": updated_at,
                    "rows": normalized_rows,
                })

        services.sort(key=lambda service: cls.PROVIDER_ORDER.get(service["provider_code"], 99))

        return {
            "region_code": NAVER_COMPARE_REGION_CODE,
            "source_url": cls.BASE_URL.format(region_code=NAVER_COMPARE_REGION_CODE),
            "target_hours": "04:00-08:00",
            "target_date": target_date or "",
            "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "services": services,
        }

    @staticmethod
    def extract_block_api_result(html):
        marker = "var blockApiResult = "
        start = html.find(marker)
        if start < 0:
            raise ValueError("Naver compare payload not found")
        decoder = json.JSONDecoder()
        payload, _ = decoder.raw_decode(html[start + len(marker):])
        return payload

    @staticmethod
    def normalize_hourly_row(row):
        apl_ymd = str(row.get("aplYmd", ""))
        apl_tm = str(row.get("aplTm", "")).zfill(2)
        time_text = f"{apl_ymd[4:6]}/{apl_ymd[6:8]} {apl_tm}:00" if len(apl_ymd) == 8 else f"{apl_tm}:00"
        fcast_ymdt = str(row.get("fcastYmdt", ""))
        updated_at = ""
        if len(fcast_ymdt) >= 12:
            try:
                updated_at = datetime.strptime(fcast_ymdt[:12], "%Y%m%d%H%M").strftime("%Y-%m-%d %H:%M")
            except ValueError:
                updated_at = fcast_ymdt
        return {
            "time": time_text,
            "weather": row.get("wetrTxt", "-") or "-",
            "temperature": NaverCompareFetcher.format_value(row.get("tmpr"), "℃"),
            "rain_probability": NaverCompareFetcher.format_value(row.get("rainProb"), "%"),
            "rain_amount": row.get("rainAmt", "-") or "-",
            "snow_amount": row.get("snowAmt", "-") or "-",
            "wind": row.get("windDrctnName", "-") or "-",
            "updated_at": updated_at,
        }

    @staticmethod
    def format_value(value, suffix):
        if value is None or value == "":
            return "-"
        return f"{value}{suffix}"


def parse_forecast_items(items):
    """
    Parse API response items into structured forecast data.
    Groups by fcstDate + fcstTime and extracts weather categories.
    """
    if not items:
        return {}
    
    # Group items by forecast datetime
    forecast_map = {}
    
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("category"), str):
            continue
        fcst_date = item.get('fcstDate', '')
        fcst_time = str(item.get('fcstTime', '')).zfill(4)
        category = item.get('category', '')
        value = item.get('fcstValue', '')
        
        key = f"{fcst_date}{fcst_time}"
        if key not in forecast_map:
            forecast_map[key] = {'fcstDate': fcst_date, 'fcstTime': fcst_time}
        
        forecast_map[key][category] = value
    
    return forecast_map


def get_target_times(now=None):
    """Existing default day for callers that want just the active view."""
    now = now or get_kst_now()
    target = now.date() + timedelta(days=int(now.hour >= 7))
    return morning_times(target.strftime("%Y%m%d"))


def category_number(value):
    """KMA can serialize whole-number categories as decimal strings."""
    number = float(value)
    if not number.is_integer():
        raise ValueError("fractional category")
    return int(number)


def extract_required_hours(items, target_times):
    forecast = items if isinstance(items, dict) else parse_forecast_items(items)
    sky_map = {"1": "Clear", "3": "Cloudy", "4": "Overcast"}
    out = []
    for target in target_times:
        fields = forecast.get(target, {})
        # Do not publish dummy temperatures, wind or precipitation.
        temp, wind = float(fields["TMP"]), float(fields["WSD"])
        pop, pty = category_number(fields["POP"]), category_number(fields["PTY"])
        sky = sky_map[str(category_number(fields["SKY"]))]
        if not (math.isfinite(temp) and -60 <= temp <= 60 and math.isfinite(wind) and 0 <= wind <= 150
                and 0 <= pop <= 100 and 0 <= pty <= 7):
            raise ValueError("invalid forecast row")
        row = {"time": target[8:10] + ":00", "temp": temp, "wind": wind,
               "pop": pop, "pty": pty, "sky": sky}
        # Optional: missing humidity must not invalidate the established forecast.
        try:
            humidity = float(fields.get("REH", ""))
            if math.isfinite(humidity) and 0 <= humidity <= 100:
                row["humidity"] = humidity
        except (TypeError, ValueError):
            pass
        out.append(row)
    return out


def save_json(path, data):
    output = Path(path)
    staging = output.with_name(output.name + ".tmp")
    staging.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    staging.replace(output)


def save_date_bundle(path, entries, preferred):
    """Keep old readers working while new readers select an exact date."""
    latest = entries[preferred] if preferred in entries else entries[max(entries)]
    bundle = {**latest, "forecasts": entries}
    try:
        if json.loads(Path(path).read_text(encoding="utf-8")) == bundle:
            return False
    except (OSError, ValueError):
        pass
    save_json(path, bundle)
    return True


FETCH_ERRORS = (requests.RequestException, ValueError, KeyError, TypeError, AttributeError, OverflowError)
# weather.yml uses these codes after publishing any successful source.
COMPARISON_ONLY = 75
KMA_NETWORK_DOWN = 76
KMA_NETWORK_PARTIAL = 77
COMPARISON_NETWORK_DOWN = 78
BOTH_NETWORK_DOWN = 79
COMPARISON_NETWORK_KMA_ERROR = 80


def merge_hours(hours, items, issued, *, ultra=False):
    """Only combine equal date/hour slots. POP always has a separate short-range clock."""
    issue = stamp(issued)
    base_date, base_time = issued.strftime("%Y%m%d"), issued.strftime("%H%M")
    fields = parse_forecast_items(
        item for item in items if isinstance(item, dict)
        and str(item.get("baseDate", base_date)) == base_date
        and str(item.get("baseTime", base_time)).zfill(4) == base_time
        and str(item.get("nx", GRID_X)) == str(GRID_X)
        and str(item.get("ny", GRID_Y)) == str(GRID_Y))
    accepted = set()
    for key, slots in hours.items():
        for target in morning_times(key):
            if target not in fields:
                continue
            clock = target[8:10] + ":00"
            old = slots.get(clock)
            values = fields[target]
            if ultra:
                # An ultra forecast has no POP. Never invent one or borrow from another hour.
                if not old or issue < old["issued_at"] or "T1H" not in values:
                    continue
                values = {**values, "TMP": values["T1H"], "POP": old["pop"]}
            try:
                row = extract_required_hours({target: values}, [target])[0]
            except (ValueError, KeyError, TypeError, OverflowError):
                continue
            if ultra:
                # Avoid replacing valid humidity with an incomplete optional update.
                if "humidity" not in row:
                    continue
                row.update(source="ultra", issued_at=issue, pop_issued_at=old["pop_issued_at"])
            elif old and (issue < old["issued_at"] or
                          (issue == old["issued_at"] and old["source"] == "ultra")):
                if issue < old["pop_issued_at"]:
                    continue
                row = {**old, "pop": row["pop"], "pop_issued_at": issue}
            else:
                row.update(source="short", issued_at=issue, pop_issued_at=issue)
            slots[clock] = row
            accepted.add((key, clock))
    return accepted


def apply_ultra(key, slots, items, requested):
    # The portal accepts HH:30 but may return baseTime HH:00. Keep the actual
    # clock, never a different date/hour, and never combine two issue groups.
    accepted = set()
    for base in (requested, requested.replace(minute=0)):
        group = [i for i in items if isinstance(i, dict)
                 and str(i.get("baseTime", requested.strftime("%H%M"))).zfill(4) == base.strftime("%H%M")]
        if not group:
            continue
        merged = merge_hours({key: slots}, group, base, ultra=True)
        accepted.update(merged)
        clocks = ", ".join(sorted(t for _, t in merged))
        print(f"KMA ultra requested {stamp(requested)} base {stamp(base)}: "
              f"{clocks or 'no newer complete slots'}")
    if not accepted and any(row["issued_at"] < stamp(requested.replace(minute=0))
                            and clock[:2] > requested.strftime("%H") for clock, row in slots.items()):
        print("::warning::KMA ultra did not cover any eligible hour; retaining prior forecasts")
    return accepted


def collect_weather(now, keys, preferred):
    saved = read_saved_dates(OUTPUT_FILE, keys, "rows")
    hours = {key: cached_hours(saved.get(key, {})) for key in keys}
    times = [f"{h:02d}:00" for h in range(4, 9)]
    refreshed = set()
    stopped = False
    network_failure = False
    latest, previous = WeatherFetcher.base_candidates(now)
    requests_due = short_requests(now, preferred, hours[preferred])
    for issued in (latest, previous):
        # Skip a cached bulletin, including the fallback when it cannot
        # improve any active slot. Re-evaluate after a successful first call.
        if not requests_due:
            break
        if issued == latest and latest not in requests_due:
            continue
        if issued == previous and all(
                hours[preferred].get(t, {}).get("pop_issued_at", "") >= stamp(previous)
                for t in times):
            break
        try:
            items = WeatherFetcher.fetch_forecast(GRID_X, GRID_Y, issued)
            accepted = merge_hours(hours, items, issued)
            refreshed.update(accepted)
            print(f"KMA short {stamp(issued)}: {len(accepted)} slots")
        except KmaStop as exc:
            print(f"::warning::KMA stopped ({exc})")
            stopped = True
            break
        except KmaTransportError:
            network_failure = True
            print(f"::warning::KMA short {stamp(issued)} connection retries exhausted")
            continue
        except FETCH_ERRORS as exc:
            print(f"::warning::KMA short {stamp(issued)}: {type(exc).__name__}")
            continue

    if not stopped and hours[preferred] and ultra_due(now, preferred, hours[preferred]):
        issued = ultra_issue(now)
        try:
            items = WeatherFetcher.fetch_forecast(GRID_X, GRID_Y, issued, ultra=True)
            refreshed.update(apply_ultra(preferred, hours[preferred], items, issued))
        except KmaTransportError:
            network_failure = True
            print("::warning::KMA ultra connection retries exhausted")
        except KmaStop as exc:
            stopped = True
            print(f"::warning::KMA ultra stopped ({exc})")
        except FETCH_ERRORS as exc:
            print(f"::warning::KMA ultra unavailable ({type(exc).__name__}); keeping complete rows")

    days = {}
    updated = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for key, slots in hours.items():
        if not all(t in slots for t in times):
            if key == preferred:
                print(f"::warning::KMA incomplete for {key}; not publishing partial day")
            continue
        rows = [slots[t] for t in times]
        if slots != cached_hours(saved.get(key, {})):
            days[key] = dict(target_date=key, issued_at=max(r["issued_at"] for r in rows),
                             updated_at=updated, rows=rows)
        else:
            days[key] = saved[key]
    # An ultra-only check can leave a valid short bulletin unchanged.
    retryable = network_failure and not stopped
    if days and (refreshed or (preferred in days and needs_selection(OUTPUT_FILE, preferred))):
        wrote = save_date_bundle(OUTPUT_FILE, days, preferred)
        print("KMA refreshed:" if wrote else "KMA unchanged:", ", ".join(sorted(days)))
    if preferred not in days:
        return False, retryable
    missing = missing_short_hours(now, preferred, hours[preferred])
    if missing:
        print(f"::warning::KMA {preferred} missing expected short bulletin: {', '.join(missing)}")
        return False, retryable
    if ultra_due(now, preferred, hours[preferred]):
        print("::warning::Ultra forecast incomplete; using available short-range data.")
    return True, retryable


def merge_service_day(old, new):
    # A service may omit earlier hours. Preserve them and replace newer hours individually.
    services = {}
    key = new["target_date"]
    wanted = [f"{key[4:6]}/{key[6:]} {h:02d}:00" for h in range(4, 9)]
    for service in old.get("services", []) + new["services"]:
        code = service["provider_code"]
        if code not in NaverCompareFetcher.PROVIDER_ORDER:
            continue
        rows = {r["time"]: r for r in services.get(code, {}).get("rows", [])}
        for row in service["rows"]:
            clock = row["time"]
            if clock in wanted and row.get("updated_at", "") >= rows.get(clock, {}).get("updated_at", ""):
                rows[clock] = row
        if rows:
            services[code] = {**service, "rows": [rows[t] for t in wanted if t in rows],
                              "updated_at": max(r.get("updated_at", "") for r in rows.values())}
    return {**new, "services": [services[c] for c in NaverCompareFetcher.PROVIDER_ORDER if c in services]}


def collect_comparisons(keys, preferred):
    try:
        comparisons = read_saved_dates(SERVICE_OUTPUT_FILE, keys, "services")
        fresh = NaverCompareFetcher.fetch_hourly_dates(keys)
        received = []
        for key, data in fresh.items():
            if key in keys and data.get("target_date") == key and data["services"]:
                merged = merge_service_day(comparisons.get(key, {}), data)
                if merged["services"]:
                    if merged["services"] != comparisons.get(key, {}).get("services"):
                        comparisons[key] = merged
                    received.append(key)
        if not received:
            raise ValueError("comparison has no rows")
        wrote = save_date_bundle(SERVICE_OUTPUT_FILE, comparisons, preferred)
        print("Comparison saved:" if wrote else "Comparison unchanged:", ", ".join(received))
        return True
    except FETCH_ERRORS as exc:
        if isinstance(exc, (requests.Timeout, requests.ConnectionError)) and not isinstance(
                exc, requests.exceptions.SSLError):
            print("::warning::Comparison connection failed; retaining previous data.")
            raise
        print(f"::warning::Comparison unavailable ({type(exc).__name__}); previous file left unchanged.")
        return False


def main(*, kma_only=False, comparison_only=False):
    now = get_kst_now()
    keys, preferred = forecast_days(now)
    weather_ok, retryable = (True, False) if comparison_only else collect_weather(now, keys, preferred)
    comparison_ok = False
    if not kma_only:
        saved = read_saved_dates(SERVICE_OUTPUT_FILE, keys, "services")
        if comparison_due(now, preferred, saved.get(preferred, {})):
            try:
                comparison_ok = collect_comparisons(keys, preferred)
            except (requests.Timeout, requests.ConnectionError):
                if retryable:
                    return BOTH_NETWORK_DOWN
                return COMPARISON_NETWORK_DOWN if weather_ok else COMPARISON_NETWORK_KMA_ERROR
            if not comparison_ok and comparison_only:
                return 1
        elif needs_selection(SERVICE_OUTPUT_FILE, preferred):
            save_date_bundle(SERVICE_OUTPUT_FILE, saved, preferred)
    if retryable:
        return KMA_NETWORK_PARTIAL if weather_ok else KMA_NETWORK_DOWN
    if not weather_ok:
        return COMPARISON_ONLY if comparison_ok else 1
    return 0


if __name__ == "__main__":
    scope = os.getenv("RETRY_SCOPE", "")
    raise SystemExit(main(kma_only=scope == "kma" or os.getenv("KMA_ONLY") == "true",
                          comparison_only=scope == "comparison"))
