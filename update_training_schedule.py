"""Fetch and publish the latest weekly Naver Cafe training table with per-day text and original images."""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from PIL import Image
from playwright.sync_api import sync_playwright

from training_ocr import check_week, transcribe


CAFE_ID = "30488045"
MENU_ID = "13"
MENU_URL = f"https://cafe.naver.com/f-e/cafes/{CAFE_ID}/menus/{MENU_ID}"
OUTPUT_PATH = Path(__file__).with_name("training_schedule.json")
IMAGE_DIR = Path(__file__).with_name("assets") / "training" / "current"
TARGET_ROW_INDEXES = {
    0: "월",
    1: "화",
    2: "수",
    3: "목",
    4: "금",
    5: "토",
    6: "일",
}
DAY_IMAGE_NAMES = {
    "월": "monday.webp",
    "화": "tuesday.webp",
    "수": "wednesday.webp",
    "목": "thursday.webp",
    "금": "friday.webp",
    "토": "saturday.webp",
    "일": "sunday.webp",
}
WEEKDAY_NUMBER = {"월": 0, "화": 1, "수": 2, "목": 3, "금": 4, "토": 5, "일": 6}
KST = ZoneInfo("Asia/Seoul")
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def find_latest_article() -> dict:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(
            user_agent=USER_AGENT,
            locale="ko-KR",
            timezone_id="Asia/Seoul",
        )
        page.goto(MENU_URL, wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_selector('a[href*="/articles/"]', timeout=30_000)
        links = page.locator('a[href*="/articles/"]').evaluate_all(
            """elements => elements.map(a => ({
                title: (a.innerText || '').trim(),
                href: a.href
            }))"""
        )
        browser.close()

    seen = set()
    candidates = []
    for link in links:
        title = normalize_text(link["title"])
        match = re.search(r"/articles/(\d+)", link["href"])
        if not match or not title or "댓글수" in title:
            continue
        article_id = int(match.group(1))
        if article_id in seen:
            continue
        seen.add(article_id)
        if re.search(r"\d+월\s*\d+주", title) and re.search(r"일정|훈련", title):
            candidates.append(
                {"article_id": article_id, "title": title, "url": link["href"]}
            )

    if not candidates:
        raise RuntimeError("주간 훈련 일정 게시물을 찾지 못했습니다.")
    return candidates[0]


def find_schedule_images(article: dict) -> list[str]:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(
            user_agent=USER_AGENT,
            locale="ko-KR",
            timezone_id="Asia/Seoul",
        )
        page.goto(article["url"], wait_until="domcontentloaded", timeout=60_000)
        frame = page.frame_locator('iframe[title="카페 메인"]')
        frame.locator("img.se-image-resource").first.wait_for(
            state="attached", timeout=30_000
        )
        urls = frame.locator("img.se-image-resource").evaluate_all(
            "elements => elements.map(img => img.currentSrc || img.src)"
        )
        browser.close()
    return list(dict.fromkeys(urls))


def download_image(url: str) -> Image.Image:
    response = requests.get(
        url,
        headers={"User-Agent": USER_AGENT, "Referer": "https://cafe.naver.com/"},
        timeout=30,
    )
    response.raise_for_status()
    return Image.open(BytesIO(response.content)).convert("RGB")


def find_horizontal_grid_lines(image: Image.Image) -> list[int]:
    pixels = image.convert("RGB").load()
    minimum_dark_pixels = int(image.width * 0.72)
    candidates = []
    for y in range(image.height):
        dark_pixels = sum(
            1
            for x in range(image.width)
            if max(pixels[x, y]) < 230 and max(pixels[x, y]) - min(pixels[x, y]) < 12
        )
        if dark_pixels >= minimum_dark_pixels:
            candidates.append(y)

    groups = []
    for y in candidates:
        if not groups or y > groups[-1][-1] + 1:
            groups.append([y])
        else:
            groups[-1].append(y)
    return [round(sum(group) / len(group)) for group in groups]


def find_schedule_header_bottom(image: Image.Image) -> int:
    pixels = image.convert("RGB").load()
    minimum_green_pixels = int(image.width * 0.55)
    green_rows = []
    for y in range(image.height):
        green_pixels = sum(
            1
            for x in range(image.width)
            if (
                pixels[x, y][1] >= 145
                and pixels[x, y][1] >= pixels[x, y][0] + 25
                and pixels[x, y][1] >= pixels[x, y][2] + 45
            )
        )
        if green_pixels >= minimum_green_pixels:
            green_rows.append(y)

    if not green_rows:
        raise RuntimeError("훈련 일정 표의 초록색 머리글을 찾지 못했습니다.")

    groups = []
    for y in green_rows:
        if not groups or y > groups[-1][-1] + 1:
            groups.append([y])
        else:
            groups[-1].append(y)
    header = max(groups, key=len)
    if len(header) < max(4, int(image.height * 0.025)):
        raise RuntimeError("훈련 일정 표의 초록색 머리글 영역이 너무 작습니다.")
    return header[-1] + 1


def find_training_column_start(image: Image.Image, top: int, bottom: int) -> int:
    pixels = image.convert("RGB").load()
    minimum_dark_pixels = int((bottom - top) * 0.72)
    candidates = []
    for x in range(1, image.width - 1):
        dark_pixels = sum(
            1
            for y in range(top, bottom + 1)
            if max(pixels[x, y]) < 230 and max(pixels[x, y]) - min(pixels[x, y]) < 12
        )
        if dark_pixels >= minimum_dark_pixels:
            candidates.append(x)

    interior = [x for x in candidates if image.width * 0.12 < x < image.width * 0.42]
    if not interior:
        raise RuntimeError("훈련 일정 표의 날짜/내용 구분선을 찾지 못했습니다.")
    return round(sum(interior) / len(interior))


def schedule_row_boundaries(image: Image.Image) -> list[int]:
    header_bottom = find_schedule_header_bottom(image)
    lines = find_horizontal_grid_lines(image)
    row_ends = [line for line in lines if line > header_bottom + 2][:7]
    if len(row_ends) < 7:
        raise RuntimeError(
            f"훈련 일정 표의 월~일 구분선을 충분히 찾지 못했습니다: {lines}"
        )
    return [header_bottom, *row_ends]


def validate_schedule_table(image: Image.Image) -> list[int]:
    boundaries = schedule_row_boundaries(image)
    find_training_column_start(image, boundaries[0], boundaries[-1])
    return boundaries


def split_schedule_rows(image: Image.Image) -> list[Image.Image]:
    boundaries = validate_schedule_table(image)
    rows = [
        image.crop((1, top + 1, image.width - 1, bottom))
        for top, bottom in zip(boundaries, boundaries[1:])
    ]
    if len(rows) != 7:
        raise RuntimeError(f"훈련 일정 7개 행을 분리하지 못했습니다: {len(rows)}")
    return rows


def write_schedule_images(image: Image.Image, data: dict) -> None:
    IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    original_path = IMAGE_DIR / "original.webp"
    image.save(original_path, format="WEBP", lossless=True, method=6)
    data["source_image_path"] = original_path.relative_to(OUTPUT_PATH.parent).as_posix()

    rows = split_schedule_rows(image)
    schedule_by_day = {item["day"]: item for item in data["schedule"]}
    for row_index, weekday in TARGET_ROW_INDEXES.items():
        row_path = IMAGE_DIR / DAY_IMAGE_NAMES[weekday]
        rows[row_index].save(row_path, format="WEBP", lossless=True, method=6)
        schedule_by_day[weekday]["image_path"] = row_path.relative_to(
            OUTPUT_PATH.parent
        ).as_posix()


def parse_week_label(title: str) -> str:
    match = re.search(r"(\d{1,2})월\s*(\d)주", title)
    return f"{match.group(1)}월 {match.group(2)}주" if match else "주간 훈련"


def schedule_dates_for_run(now: datetime) -> list:
    """Return this week's dates; a Sunday update prepares the next week."""
    today = now.date()
    monday_offset = 1 if today.weekday() == 6 else -today.weekday()
    monday = today + timedelta(days=monday_offset)
    return [monday + timedelta(days=offset) for offset in range(7)]


def validate_schedule(schedule: list[dict]) -> None:
    if len(schedule) != len(TARGET_ROW_INDEXES):
        raise RuntimeError(f"월~일 7개 일정을 만들지 못했습니다: {schedule}")
    for item in schedule:
        date = datetime.fromisoformat(item["date"]).date()
        if date.weekday() != WEEKDAY_NUMBER[item["day"]]:
            raise RuntimeError(f"날짜와 요일이 일치하지 않습니다: {item}")


def build_schedule_from_table(
    article: dict, image_url: str, image: Image.Image, *, previous=None, now=None
) -> dict:
    now = now or datetime.now(KST)
    week_label = parse_week_label(article["title"])
    match = re.fullmatch(r"(\d{1,2})월 (\d)주", week_label)
    if not match:
        raise RuntimeError("게시물 제목에서 일정 주차를 인식하지 못했습니다.")

    dates = schedule_dates_for_run(now)
    month = int(match.group(1))
    if month not in {date.month for date in dates}:
        raise RuntimeError(
            f"게시물 주차({week_label})가 현재 일정 주간과 일치하지 않습니다."
        )

    bounds = schedule_row_boundaries(image)
    sep = find_training_column_start(image, bounds[0], bounds[-1])
    mismatches = check_week(image, sep, bounds, dates)
    if mismatches:
        print(f"::warning::표의 날짜 한 곳을 확인하세요 {mismatches}")

    # Preserve reviewed text only for the same table and date. Never roll
    # forward a workout simply because the weekday is the same.
    previous = previous or {}
    saved = {}
    if (previous.get("article_id") == article["article_id"]
            and previous.get("source_image_url") == image_url):
        saved = {row.get("date"): row for row in previous.get("schedule") or []
                 if isinstance(row, dict)}
    schedule = []
    for index, weekday in TARGET_ROW_INDEXES.items():
        date = dates[index].isoformat()
        row = saved.get(date, {})
        title = row.get("training")
        if not isinstance(title, str) or not title.strip():
            cell = image.crop((sep + 1, bounds[index] + 1, image.width - 5, bounds[index + 1]))
            title = transcribe(cell)
            if not title:
                print(f"::warning::{date} 훈련 판독 보류. 원본 행 이미지를 유지합니다.")
        schedule.append({**row, "date": date, "day": weekday, "training": title})
    validate_schedule(schedule)
    return {
        "article_id": article["article_id"],
        "article_title": article["title"],
        "week_label": week_label,
        "source_url": article["url"],
        "source_image_url": image_url,
        "published_at": previous.get("published_at") if saved else None,
        "updated_at": now.isoformat(timespec="seconds"),
        "schedule": schedule,
    }


def load_existing() -> dict:
    if not OUTPUT_PATH.exists():
        return {}
    return json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))


def current_week(data: dict, now: datetime) -> bool:
    """Require evidence for this week even if some or all rows disappeared."""
    target = {day.isoformat() for day in schedule_dates_for_run(now)}
    dates = {row.get("date") for row in data.get("schedule") or [] if isinstance(row, dict)}
    if dates:
        return bool(target & dates)
    try:
        updated = datetime.fromisoformat(data["updated_at"]).astimezone(KST)
    except (KeyError, TypeError, ValueError):
        return False
    return schedule_dates_for_run(updated) == schedule_dates_for_run(now)


def check_complete(data: dict, now: datetime) -> None:
    rows = data.get("schedule") or []
    expected = [d.isoformat() for d in schedule_dates_for_run(now)]
    if [r.get("date") if isinstance(r, dict) else None for r in rows] != expected:
        raise RuntimeError(f"주간 일정 날짜 누락 또는 불일치 ({expected[0]} ~ {expected[-1]})")
    validate_schedule(rows)
    missing = [r["date"] for r in rows
               if not isinstance(r.get("training"), str) or not r["training"].strip()]
    if missing:
        raise RuntimeError("훈련 텍스트 미확인 " + ", ".join(missing))
    for row in rows:
        path = IMAGE_DIR / DAY_IMAGE_NAMES[row["day"]]
        if not path.is_file() or row.get("image_path") != path.relative_to(OUTPUT_PATH.parent).as_posix():
            raise RuntimeError(f"일정 이미지 누락 {row['date']}")
    if not (IMAGE_DIR / "original.webp").is_file():
        raise RuntimeError("원본 주간 일정 이미지 누락")
    print(f"훈련 검증 완료 {expected[0]} ~ {expected[-1]} (7/7)")


def save_week(image: Image.Image, data: dict, previous: dict) -> bool:
    write_schedule_images(image, data)
    if {**data, "updated_at": previous.get("updated_at")} == previous:
        return False
    OUTPUT_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    count = sum(bool(row["training"].strip()) for row in data["schedule"])
    print(f"{data['week_label']} 원본 7행 저장, 텍스트 {count}/7")
    return True


def repair_saved_week(existing: dict, now: datetime) -> bool:
    article = {"article_id": existing["article_id"], "title": existing["article_title"],
               "url": existing["source_url"]}
    with Image.open(IMAGE_DIR / "original.webp") as source:
        image = source.convert("RGB")
    rebuilt = build_schedule_from_table(
        article, existing["source_image_url"], image, previous=existing, now=now
    )
    return save_week(image, {**existing, **rebuilt}, existing)


def update_from_cafe(force: bool = False, verify: bool = False) -> bool:
    now = datetime.now(KST)
    existing = load_existing()
    # An existing article ID is not a completeness check. Repair missing rows
    # locally first, including during a Naver outage or the Monday audit.
    if not force and current_week(existing, now):
        try:
            check_complete(existing, now)
        except (KeyError, RuntimeError, ValueError) as error:
            print(f"저장된 주간 일정 재검사 중 ({error})")
            try:
                return repair_saved_week(existing, now)
            except (KeyError, OSError, RuntimeError, ValueError) as repair_error:
                print(f"::warning::저장 원본 복구 실패, 카페 재수집 ({repair_error})")
                force = True
        else:
            if verify:
                return False

    article = find_latest_article()
    same = existing.get("article_id") == article["article_id"]
    if same and not current_week(existing, now):
        if verify or force:
            raise RuntimeError("새 주간 일정 게시물이 없습니다. 지난주 자료를 유지합니다.")
        print("새 주간 일정 게시물을 기다립니다.")
        return False
    if same and not force:
        print(f"이미 반영된 게시물입니다: {article['title']}")
        return False
    if existing.get("article_id", 0) > article["article_id"]:
        raise RuntimeError("카페가 더 이전 게시물을 반환했습니다.")

    image_urls = find_schedule_images(article)
    if not image_urls:
        raise RuntimeError("게시물에서 일정 이미지를 찾지 못했습니다.")

    candidates, errors = [], []
    for url in image_urls:
        try:
            image = download_image(url)
            validate_schedule_table(image)
            candidates.append((image.width * image.height, url, image))
        except (OSError, RuntimeError, ValueError) as error:
            errors.append(str(error))
    for _, url, image in sorted(candidates, key=lambda item: item[0], reverse=True):
        try:
            data = build_schedule_from_table(article, url, image, previous=existing, now=now)
        except (RuntimeError, ValueError) as error:
            errors.append(str(error))
            continue
        return save_week(image, data, existing)
    raise RuntimeError("훈련 일정 표 분석에 실패했습니다: " + " | ".join(errors[-5:]))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", type=Path, help="로컬 일정표 이미지 구조 테스트")
    parser.add_argument("--week-label", help="로컬 이미지의 주차, 예: 8월 2주")
    parser.add_argument("--force", action="store_true", help="같은 게시물도 다시 저장")
    parser.add_argument("--verify", action="store_true", help="이번 주 누락 복구, 미수집 시 카페 재시도")
    parser.add_argument("--check", action="store_true", help="저장된 이번 주 7일 완전성 검사")
    args = parser.parse_args()

    if args.image:
        image = Image.open(args.image).convert("RGB")
        article = {
            "article_id": 0,
            "title": args.week_label or args.image.stem,
            "url": args.image.resolve().as_uri(),
        }
        result = build_schedule_from_table(article, article["url"], image)
        print(json.dumps(result["schedule"], ensure_ascii=False, indent=2))
        return 0

    try:
        if args.check:
            check_complete(load_existing(), datetime.now(KST))
        else:
            update_from_cafe(force=args.force, verify=args.verify)
        return 0
    except Exception as error:
        print(f"일정 업데이트 실패: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
