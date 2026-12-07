import json
import requests
import math
import os
from pathlib import Path
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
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

def get_kst_now():
    """Returns current datetime in KST (UTC+9)."""
    return datetime.now(ZoneInfo("Asia/Seoul"))

class WeatherFetcher:
    """
    Fetches weather from Korea Open Data Portal (공공데이터포털).
    Uses VilageFcstInfoService_2.0 for much faster response.
    """
    BASE_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getVilageFcst"
    SERVICE_KEY = os.environ.get("DATA_GO_KR_API_KEY", "")
    
    @staticmethod
    def base_candidates(now):
        # KMA issues every three hours starting at 02:00 KST; allow 10 minutes for delivery.
        ready = now - timedelta(minutes=10)
        hours_back = (ready.hour - 2) % 3
        latest = (ready - timedelta(hours=hours_back)).replace(minute=0, second=0, microsecond=0)
        return (latest, latest - timedelta(hours=3))

    @classmethod
    def fetch_forecast(cls, nx, ny, issued):
        if not cls.SERVICE_KEY:
            raise ValueError("KMA API key not configured")
        params = {
            "serviceKey": cls.SERVICE_KEY, "numOfRows": 1000, "pageNo": 1, "dataType": "JSON",
            "base_date": issued.strftime("%Y%m%d"), "base_time": issued.strftime("%H%M"),
            "nx": nx, "ny": ny,
        }
        resp = requests.get(cls.BASE_URL, params=params, timeout=30)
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
        url = cls.BASE_URL.format(region_code=region_code)
        headers = {"User-Agent": "Mozilla/5.0"}
        resp = requests.get(url, headers=headers, timeout=30)
        resp.raise_for_status()
        resp.encoding = "utf-8"
        return cls.parse_hourly_services(resp.text, start_hour=start_hour, end_hour=end_hour, target_date=target_date)

    @classmethod
    def parse_hourly_services(cls, html, start_hour=4, end_hour=8, target_date=None):
        block_api_result = cls.extract_block_api_result(html)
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
            "updated_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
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
        return []
    
    # Group items by forecast datetime
    forecast_map = {}
    
    for item in items:
        fcst_date = item.get('fcstDate', '')
        fcst_time = item.get('fcstTime', '')
        category = item.get('category', '')
        value = item.get('fcstValue', '')
        
        key = f"{fcst_date}{fcst_time}"
        if key not in forecast_map:
            forecast_map[key] = {'fcstDate': fcst_date, 'fcstTime': fcst_time}
        
        forecast_map[key][category] = value
    
    return forecast_map


def get_target_times(now=None):
    """
    Determine target morning hours (04:00 - 08:00).
    If after 7 AM, target tomorrow's morning.
    """
    now = now or get_kst_now()
    target_date = now
    
    if now.hour >= 7:
        target_date = now + timedelta(days=1)
    
    target_times = []
    for h in range(4, 9):  # 04, 05, 06, 07, 08
        t = target_date.replace(hour=h, minute=0, second=0, microsecond=0)
        target_times.append(t.strftime("%Y%m%d%H00"))
    
    return target_times


def extract_required_hours(items, target_times):
    forecast = parse_forecast_items(items)
    sky_map = {"1": "Clear", "3": "Cloudy", "4": "Overcast"}
    out = []
    for target in target_times:
        fields = forecast.get(target, {})
        # Do not publish dummy temperatures, wind or precipitation.
        temp, wind = float(fields["TMP"]), float(fields["WSD"])
        pop, pty = int(fields["POP"]), int(fields["PTY"])
        sky = sky_map[fields["SKY"]]
        if not (math.isfinite(temp) and -60 <= temp <= 60 and math.isfinite(wind) and wind >= 0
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


def main():
    now = get_kst_now()
    targets = get_target_times(now)
    date_key = targets[0][:8]
    for issued in WeatherFetcher.base_candidates(now):
        try:
            items = WeatherFetcher.fetch_forecast(GRID_X, GRID_Y, issued)
            rows = extract_required_hours(items, targets)
        except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
            # Request exception strings can contain the full URL, including the key.
            print(f"KMA attempt {issued.isoformat(timespec='minutes')} failed: {type(exc).__name__}")
            continue
        save_json(OUTPUT_FILE, {
            "target_date": date_key,
            "issued_at": issued.isoformat(timespec="minutes"),
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "rows": rows,
        })
        print(f"Saved {len(rows)} KMA hours for {date_key} (issued {issued.isoformat(timespec='minutes')})")
        break
    else:
        print("KMA: both forecast attempts failed; previous file left unchanged.")
        return 1

    try:
        service_data = NaverCompareFetcher.fetch_hourly_services(target_date=date_key)
        service_count = sum(len(service.get("rows", [])) for service in service_data.get("services", []))
        if not service_count:
            raise ValueError("comparison has no rows for target date")
        save_json(SERVICE_OUTPUT_FILE, service_data)
        print(f"Saved {service_count} comparison hours for {date_key}")
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
        # This source is optional; a failure must not block publishing valid KMA data.
        print(f"Comparison unavailable ({type(exc).__name__}); previous file left unchanged.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
