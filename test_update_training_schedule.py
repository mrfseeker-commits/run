import json
import tempfile
import unittest
from pathlib import Path
from datetime import date, datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw

import training_ocr as ocr
import update_training_schedule as schedule


class TrainingScheduleImageTests(unittest.TestCase):
    def test_sunday_update_targets_the_following_week(self):
        now = datetime(2026, 8, 9, 20, tzinfo=ZoneInfo("Asia/Seoul"))
        dates = schedule.schedule_dates_for_run(now)

        self.assertEqual("2026-08-10", dates[0].isoformat())
        self.assertEqual("2026-08-16", dates[6].isoformat())

    def test_midweek_update_keeps_the_current_week(self):
        now = datetime(2026, 8, 12, 9, tzinfo=ZoneInfo("Asia/Seoul"))
        dates = schedule.schedule_dates_for_run(now)

        self.assertEqual("2026-08-10", dates[0].isoformat())
        self.assertEqual("2026-08-16", dates[6].isoformat())

    def test_fixed_table_is_split_into_seven_full_rows(self):
        rows = schedule.split_schedule_rows(self.make_table_image())

        self.assertEqual(7, len(rows))
        self.assertTrue(all(row.width == 530 and row.height > 0 for row in rows))

    def test_fixed_table_supports_a_double_height_event_row(self):
        image = self.make_table_image(
            row_ends=(111, 148, 185, 222, 259, 333, 370), height=374
        )

        rows = schedule.split_schedule_rows(image)

        self.assertEqual(7, len(rows))
        self.assertGreater(rows[5].height, rows[4].height * 1.8)

    def test_non_schedule_spreadsheet_is_rejected(self):
        image = Image.new("RGB", (532, 337), "white")
        draw = ImageDraw.Draw(image)
        for y in range(0, 337, 20):
            draw.line((0, y, 531, y), fill=(212, 212, 212), width=1)

        with self.assertRaisesRegex(RuntimeError, "초록색 머리글"):
            schedule.validate_schedule_table(image)

    def test_table_schedule_uses_title_and_row_positions_for_dates(self):
        article = {
            "article_id": 1,
            "title": "8월2주 주간 일정",
            "url": "https://example.com",
        }
        dates = [date(2026, 8, 10 + offset) for offset in range(7)]

        with patch.object(schedule, "schedule_dates_for_run", return_value=dates), \
                patch.object(schedule, "transcribe", side_effect=[f"훈련 {n}" for n in range(7)]):
            result = schedule.build_schedule_from_table(
                article, "image.png", self.make_table_image()
            )

        self.assertEqual(
            [f"2026-08-{day:02d}" for day in range(10, 17)],
            [item["date"] for item in result["schedule"]],
        )
        self.assertEqual(
            ["월", "화", "수", "목", "금", "토", "일"],
            [item["day"] for item in result["schedule"]],
        )
        self.assertEqual([f"훈련 {n}" for n in range(7)],
                         [item["training"] for item in result["schedule"]])

    def test_validation_rejects_wrong_weekday(self):
        invalid = [
            {"date": "2026-08-11", "day": weekday, "training": ""}
            for weekday in ("월", "화", "수", "목", "금", "토", "일")
        ]

        with self.assertRaisesRegex(RuntimeError, "날짜와 요일"):
            schedule.validate_schedule(invalid)

    @staticmethod
    def make_table_image(row_ends=(111, 148, 185, 222, 259, 296, 333), height=337):
        image = Image.new("RGB", (532, height), "white")
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 37, 531, 74), fill=(146, 208, 80))
        for y in (0, *row_ends):
            draw.line((0, y, 531, y), fill=(212, 212, 212), width=1)
        draw.line((121, 74, 121, row_ends[-1]), fill=(212, 212, 212), width=1)
        return image


class TranscriptTests(unittest.TestCase):
    def test_new_year_sunday_and_monday_audit_target_same_dates(self):
        sunday = datetime(2026, 12, 27, 18, 33, tzinfo=schedule.KST)
        monday = datetime(2026, 12, 28, 4, tzinfo=schedule.KST)
        dates = schedule.schedule_dates_for_run(sunday)
        self.assertEqual(dates, schedule.schedule_dates_for_run(monday))
        self.assertEqual((date(2026, 12, 28), date(2027, 1, 3)), (dates[0], dates[-1]))

    def test_only_exact_cells_reuse_text(self):
        cell = Image.new("RGB", (150, 30), "white")
        self.assertEqual("", ocr.transcribe(cell))
        cell.putpixel((15, 10), (255, 0, 0))
        key = ocr.fingerprint(ocr.cell_ink(cell))
        with patch.dict(ocr.TEMPLATES, {key: "갑천 장거리 32Km"}), \
                patch.object(ocr, "read_text", return_value="") as recognize:
            self.assertEqual("갑천 장거리 32Km", ocr.transcribe(cell))
            recognize.assert_not_called()
            cell.putpixel((16, 10), (255, 0, 0))
            self.assertEqual("", ocr.transcribe(cell))
            self.assertTrue(recognize.called)

    def test_separate_korean_and_english_measurements(self):
        self.assertEqual("카이스트 2000m x 2.5set", ocr.reconcile(
            "카이스트 20000 x 2.5set", "카이스트 20000 ×2.552", "AAA 2000m x 2.5set", ""))
        self.assertEqual("갑천 장거리 26km", ocr.reconcile(
            "갑천 장거리 2607", "갑천 장거리 2607", "A 26km", "갑천 장거리 2607"))
        self.assertEqual("갑하산 일출 / 맨몸마라톤", ocr.reconcile(
            "갑하산 일출 / 맨몸마라톤", "갑하산 일출 / 맨몸마라톤", "xyz", ""))

    def test_uncertain_counts_are_not_published(self):
        self.assertEqual("", ocr.reconcile(
            "카이스트 1000m x 6set", "카이스트 10000 ×55", "A 1000m x 5set", ""))
        self.assertEqual("", ocr.reconcile("50007 x 156", "???", "?", "50007 x 156"))
        self.assertEqual("", ocr.reconcile("갑천 장거리 2707", "갑천 장거리 2707", "", ""))

    def test_conflicting_race_names_stay_unpublished(self):
        self.assertEqual("", ocr.reconcile(
            "준천마라톤 / 유성국화마라톤", "준천마라톤 / 유성국화마라톤", "",
            "춘천마라톤 / 유성국화마라톤"))

    def test_mixed_workout_keeps_both_options(self):
        self.assertEqual("카이스트 1000m x 5set / 빌드업런", ocr.reconcile(
            "AAA 1000m x 5set /빌드업런", "카이스트 10000 ×55 /빌드업런",
            "AAA 1000m x 5set / aeoe", "AAA 1000m x 5set /빌드업런"))
        self.assertEqual("갑천 호수공원 LSD 12 / 25 km", ocr.reconcile(
            "갑천 호수공원 [560 12 / 25 km", "갑천 호수공원 [560 12 / 25 0",
            "AAA LSD 12/25 km", ""))
        self.assertEqual("", ocr.reconcile(
            "갑천 호수공원 [560 12 / 35 km", "갑천 호수공원 [560 12 / 25 0",
            "AAA LSD 12/25 km", ""))

    def test_wrong_week_rejected_even_with_matching_month(self):
        dates = schedule.schedule_dates_for_run(datetime(2026, 12, 28, 4, tzinfo=schedule.KST))
        with patch.object(ocr, "read_date_cell", side_effect=list(map(str, range(21, 28)))):
            with self.assertRaisesRegex(ValueError, "불일치"):
                ocr.check_week(None, 0, list(range(8)), dates)


class ScheduleRepairTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "training_schedule.json"
        self.images = self.path.parent / "assets/training/current"
        for key, value in [("OUTPUT_PATH", self.path), ("IMAGE_DIR", self.images)]:
            patcher = patch.object(schedule, key, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.now = datetime(2026, 12, 28, 4, tzinfo=schedule.KST)
        clock = patch.object(schedule, "datetime", wraps=datetime)
        clock.start().now.return_value = self.now
        self.addCleanup(clock.stop)
        self.article = {"article_id": 3916, "title": "12월5주 주간 일정", "url": "test"}
        self.table = TrainingScheduleImageTests.make_table_image()

    def collect(self):
        with patch.object(schedule, "find_latest_article", return_value=self.article), \
                patch.object(schedule, "find_schedule_images", return_value=["source"]), \
                patch.object(schedule, "download_image", return_value=self.table), \
                patch.object(schedule, "transcribe", side_effect=[f"훈련 {i}" for i in range(7)]):
            self.assertTrue(schedule.update_from_cafe())
        return schedule.load_existing()

    def write(self, data):
        self.path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_collection_publishes_text_and_images_together(self):
        data = self.collect()
        self.assertEqual("훈련 6", data["schedule"][-1]["training"])
        schedule.check_complete(data, self.now)
        self.assertEqual(8, len(list(self.images.glob("*.webp"))))

    def test_audit_recovers_missing_day_and_blank_only_without_network(self):
        data = self.collect()
        data["schedule"][0]["training"] = "운영진 수정 제목"
        data["schedule"][4]["training"] = "  "
        data["schedule"].pop(6)
        self.write(data)
        with patch.object(schedule, "find_latest_article") as cafe, \
                patch.object(schedule, "transcribe", side_effect=["일출", "장거리"]) as read:
            self.assertTrue(schedule.update_from_cafe(verify=True))
            self.assertEqual(2, read.call_count)
            result = schedule.load_existing()
            schedule.check_complete(result, self.now)
            self.assertEqual("운영진 수정 제목", result["schedule"][0]["training"])
            self.assertEqual("일출", result["schedule"][4]["training"])
            self.assertEqual("장거리", result["schedule"][6]["training"])
            before = self.path.read_bytes()
            self.assertFalse(schedule.update_from_cafe(verify=True))
            self.assertEqual(before, self.path.read_bytes())
            cafe.assert_not_called()

    def test_same_post_with_seven_blanks_is_repaired_during_normal_poll(self):
        data = self.collect()
        for row in data["schedule"]:
            row["training"] = ""
        self.write(data)
        with patch.object(schedule, "transcribe", return_value="복구") as read:
            self.assertTrue(schedule.update_from_cafe())
        self.assertEqual(7, read.call_count)
        schedule.check_complete(schedule.load_existing(), self.now)

    def test_unreadable_text_preserves_image_and_fails_strict_check(self):
        data = self.collect()
        data["schedule"][0]["training"] = ""
        self.write(data)
        with patch.object(schedule, "transcribe", return_value=""), patch("builtins.print"):
            schedule.update_from_cafe(verify=True)
        with self.assertRaisesRegex(RuntimeError, "2026-12-28"):
            schedule.check_complete(schedule.load_existing(), self.now)
        self.assertTrue((self.images / "monday.webp").is_file())

    def test_no_relabelling_last_week_on_forced_or_audit_run(self):
        data = self.collect()
        last_week = datetime(2026, 12, 21, 4, tzinfo=schedule.KST)
        for row, day in zip(data["schedule"], schedule.schedule_dates_for_run(last_week)):
            row["date"] = day.isoformat()
        self.write(data)
        with patch.object(schedule, "find_latest_article", return_value=self.article):
            for options in ({"force": True}, {"verify": True}):
                with self.assertRaisesRegex(RuntimeError, "지난주"):
                    schedule.update_from_cafe(**options)
        self.assertEqual(data, schedule.load_existing())


if __name__ == "__main__":
    unittest.main()
