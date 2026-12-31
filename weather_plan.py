"""Offline publication check. No packages, API key or network access required."""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo


def get_kst_now():
    """Returns current datetime in KST (UTC+9)."""
    return datetime.now(ZoneInfo("Asia/Seoul"))


def base_candidates(now):
    # KMA issues every three hours starting at 02:00 KST; allow 10 minutes for delivery.
    ready = now - timedelta(minutes=10)
    hours_back = (ready.hour - 2) % 3
    latest = (ready - timedelta(hours=hours_back)).replace(minute=0, second=0, microsecond=0)
    return (latest, latest - timedelta(hours=3))


def morning_times(key):
    return [f"{key}{hour:02d}00" for hour in range(4, 9)]


def read_bundle(path):
    try:
        prior = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return prior if isinstance(prior, dict) else {}


def needs_selection(path, key):
    # The active morning changes at 07:00 even when tomorrow was prefetched.
    # Retain the top-level view for clients that do not read forecasts[key].
    bundle = read_bundle(path)
    entries = bundle.get("forecasts")
    return (isinstance(entries, dict) and key in entries and
            bundle.get("target_date") != key)


def read_saved_dates(path, keys, value_field):
    """Read only matching forecast dates, including the legacy single-date file."""
    prior = read_bundle(path)
    entries = prior.get("forecasts")
    if not isinstance(entries, dict):
        entries = {prior.get("target_date", ""): prior}
    return {
        key: {name: value for name, value in entries[key].items() if name != "forecasts"}
        for key in keys
        if isinstance(entries.get(key), dict)
        and entries[key].get("target_date") == key
        and isinstance(entries[key].get(value_field), list)
        and entries[key][value_field]
    }


def ultra_issue(now):
    # This public data portal product exposes HH:30 after HH:45.
    return (now - timedelta(minutes=45)).replace(minute=30, second=0, microsecond=0)


def stamp(dt):
    return dt.isoformat(timespec="minutes")


def valid_stamp(value):
    try:
        dt = datetime.fromisoformat(value)
        return dt.utcoffset() == timedelta(hours=9) and stamp(dt) == value
    except (ValueError, TypeError):
        return False


def cached_hours(day):
    """Normalize old bundles without promoting the bundle's newest issue to every row."""
    rows = {}
    for raw in day.get("rows", []):
        if not isinstance(raw, dict):
            continue
        row = dict(raw)
        row.setdefault("source", "short")
        row.setdefault("issued_at", day.get("issued_at"))
        row.setdefault("pop_issued_at", row["issued_at"])
        try:
            valid = (row["source"] in ("short", "ultra") and valid_stamp(row["issued_at"])
                     and valid_stamp(row["pop_issued_at"]) and row["pop_issued_at"] <= row["issued_at"]
                     and type(row["temp"]) in (float, int) and -60 <= row["temp"] <= 60
                     and type(row["wind"]) in (float, int)
                     and 0 <= row["wind"] <= 150 and row["sky"] in ("Clear", "Cloudy", "Overcast")
                     and type(row["pty"]) is int and 0 <= row["pty"] <= 7
                     and type(row["pop"]) is int and 0 <= row["pop"] <= 100)
            if valid and isinstance(row["time"], str):
                rows[row["time"]] = row
        except (KeyError, TypeError):
            continue
    return rows


def forecast_days(now):
    keys = [(now.date() + timedelta(days=i)).strftime("%Y%m%d") for i in (0, 1)]
    return keys, keys[int(now.hour >= 7)]


def short_gaps(now, key, slots):
    latest, previous = base_candidates(now)
    for target in morning_times(key):
        # The 05:00 bulletin starts at 06:00. Earlier slots still need 02:00.
        due = latest if target > latest.strftime("%Y%m%d%H%M") else previous
        clock = target[8:10] + ":00"
        row = slots.get(clock)
        if not row or row["pop_issued_at"] < stamp(due) or row["issued_at"] > stamp(now):
            yield clock, due


def missing_short_hours(now, key, slots):
    return [clock for clock, _ in short_gaps(now, key, slots)]


def short_requests(now, key, slots):
    return sorted({due for _, due in short_gaps(now, key, slots)}, reverse=True)


def ultra_due(now, key, slots):
    if not 2 <= now.hour < 7 or key != now.strftime("%Y%m%d"):
        return False
    issue = ultra_issue(now)
    for h in range(4, 9):
        if not issue.hour < h <= issue.hour + 6:
            continue
        row = slots.get(f"{h:02d}:00")
        if not row:
            return True
        # HH:30 requests can be stamped HH:00 by the portal. Only an
        # ultra source can satisfy that tie; a later short issue also suffices.
        if row["issued_at"] >= stamp(issue):
            continue
        if row["source"] != "ultra" or row["issued_at"] != stamp(issue.replace(minute=0)):
            return True
    return False


def comparison_due(now, key, day):
    # The shared comparison feed has no KMA-style release calendar. Recheck
    # an intact snapshot hourly; a missing provider/hour is retried next tick.
    try:
        saved = datetime.strptime(day["updated_at"], "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
        if not timedelta(0) <= now - saved < timedelta(hours=1):
            return True
        services = {s["provider_code"]: s["rows"] for s in day["services"]}
        wanted = {f"{key[4:6]}/{key[6:]} {h:02d}:00" for h in range(4, 9)}
        for code in ("ACCUWEATHER", "TWC", "WEATHERNEWS"):
            rows = services[code]
            if len(rows) != 5 or {r["time"] for r in rows} != wanted:
                return True
            for row in rows:
                issued = datetime.strptime(row["updated_at"], "%Y-%m-%d %H:%M").replace(tzinfo=now.tzinfo)
                if issued > now:
                    return True
    except (ValueError, KeyError, TypeError):
        return True
    return False


def check(now, scope=""):
    keys, key = forecast_days(now)
    saved = read_saved_dates("weather_data.json", keys, "rows")
    slots = cached_hours(saved.get(key, {}))
    short = bool(short_requests(now, key, slots))
    ultra = ultra_due(now, key, slots)
    compare = False
    if scope == "comparison":
        short = ultra = False
    if scope != "kma":
        services = read_saved_dates("service_weather_data.json", keys, "services")
        compare = comparison_due(now, key, services.get(key, {}))
    rotate = ((scope != "comparison" and needs_selection("weather_data.json", key)) or
              (scope != "kma" and needs_selection("service_weather_data.json", key)))
    print(f"Weather check {stamp(now)} target={key} short={short} ultra={ultra} "
          f"comparison={compare} rotate={rotate}")
    return short or ultra or compare or rotate


if __name__ == "__main__":
    needed = check(get_kst_now(), os.getenv("RETRY_SCOPE", ""))
    if not needed:
        print("Fresh forecasts: no weather API calls or data writes needed.")
    if os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            print(f"needed={str(needed).lower()}", file=out)
