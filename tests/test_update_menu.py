"""Regression tests for weekly-menu PDF allergen validation."""
from contextlib import redirect_stdout
import datetime as dt
import io
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "update-menu.py"
spec = importlib.util.spec_from_file_location("update_menu", SCRIPT)
update_menu = importlib.util.module_from_spec(spec)
spec.loader.exec_module(update_menu)


class FakePage:
    def __init__(self, day, weekday, menu_row):
        self.day = day
        self.weekday = weekday
        self.menu_row = menu_row

    def extract_text(self):
        return (
            f"11/{self.day}({self.weekday}) 알레르기\n"
            f"구분 메뉴\n조식 {self.menu_row}\n"
            "알레르기 유발물질이 포함"
        )


class PdfAllergenTests(unittest.TestCase):
    def parse_week(self, menu_row):
        pages = [object()] + [
            FakePage(16 + i, weekday, menu_row)
            for i, weekday in enumerate("월화수목금")
        ]
        with patch.object(update_menu, "PdfReader") as reader:
            reader.return_value.pages = pages
            return update_menu.parse_pdf(
                b"%PDF-test", dt.date(2026, 11, 16), dt.date(2026, 11, 20)
            )

    def test_beef_allergen_spellings(self):
        for label in ("소고기", "쇠고기"):
            with self.subTest(label=label):
                allergy = f"{label}, 난류, 대두, 밀, 닭고기"
                days = self.parse_week(f"소보로메추리알조림 {allergy}")
                item = days[0]["meals"][0]["corners"][0]["items"][0]
                self.assertEqual(item, {
                    "name": "소보로메추리알조림", "allergy": allergy
                })

    def test_pdf_footer_glyph_artifacts_are_not_menu_items(self):
        for artifact in ("우", "우우우우우우우우우우우"):
            with self.subTest(artifact=artifact):
                days = self.parse_week(
                    "정상메뉴 난류, 밀\n"
                    "그린샐러드&드레싱 난류, 대두, 밀\n"
                    + artifact
                )
                items = days[0]["meals"][0]["allergy"]
                self.assertEqual(
                    [item["name"] for item in items],
                    ["정상메뉴", "그린샐러드&드레싱"],
                )

    def test_incomplete_shellfish_label_never_consumes_another_row(self):
        row = "완자전&땡초장 난류, 우유, 대두, 밀, 토마토, 닭고기, 쇠고기, 조개류("
        for following in ("멸치고추장볶음 대두, 밀", "15곡잡곡밥/쌀밥"):
            meal = self.parse_week(row + "\n" + following)[0]["meals"][0]
            self.assertEqual(meal["allergy"], meal["corners"][0]["items"])
            self.assertEqual(meal["allergy"][0], {
                "name": "완자전&땡초장", "allergy": None, "allergyStatus": "incomplete", "section": "조식",
            })
            self.assertEqual(meal["allergy"][1]["name"], following.split()[0])

    def test_ambiguous_partial_rows_fail(self):
        for row in ("요리 미지, 조개류(\n다른요리 밀", "요리 밀, 조개류(",
                    "요리 밀, 조개류(\n전복)", "밀 밀, 조개류(\n다른요리 밀",
                    "요리 밀, 조개류(\n밀 대두"):
            with self.subTest(row=row), self.assertRaises(update_menu.MenuValidationError):
                self.parse_week(row)

    def test_invalid_second_post_preserves_cached_pdf_and_index(self):
        today = dt.datetime.now(update_menu.ZoneInfo("Asia/Seoul")).date()
        monday = today - dt.timedelta(days=today.weekday())
        posts = [(day, day + dt.timedelta(days=4), update_menu.ORIGIN + "/educenter/board/boardView.do?gesipan_id=230&gsgeul_no=1")
                 for day in (monday, monday + dt.timedelta(days=7))]
        attachment = b'<a href="/boardFileDown.do?id=1"><img src="pdf">'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "assets").mkdir()
            pdf = root / f"assets/menu-{monday}.pdf"
            pdf.write_bytes(b"cached PDF")
            index = root / "weeks.json"
            original = json.dumps({"weeks": [{"start": str(monday), "pdf": str(pdf.relative_to(root))}]})
            index.write_text(original)
            with (
                patch.object(update_menu, "ROOT", root),
                patch.object(update_menu, "posts", return_value=posts),
                patch.object(update_menu, "fetch", side_effect=[
                    b"board", attachment, b"new PDF", attachment, b"bad PDF",
                ]),
                patch.object(update_menu, "parse_pdf", side_effect=[
                    [{"meals": []}], ValueError("invalid second PDF"),
                ]),
                self.assertRaisesRegex(ValueError, "invalid second PDF"),
            ):
                update_menu.main()
            self.assertEqual(index.read_text(), original)
            self.assertEqual(pdf.read_bytes(), b"cached PDF")
            self.assertEqual(list((root / "assets").iterdir()), [pdf])

    def test_withhold_one_week_then_restore_corrected_attachment(self):
        today = dt.datetime.now(update_menu.ZoneInfo("Asia/Seoul")).date()
        monday = today - dt.timedelta(days=today.weekday())
        following = monday + dt.timedelta(days=7)
        url = update_menu.ORIGIN + "/educenter/board/boardView.do?gesipan_id=230&gsgeul_no=1"
        posts = [(day, day + dt.timedelta(days=4), url) for day in (monday, following)]
        attachment = b'<a href="/boardFileDown.do?id=1"><img src="pdf">'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "assets").mkdir()
            index = root / "weeks.json"
            index.write_text('{"weeks":[]}')
            cached = root / f"assets/menu-{monday}.pdf"
            cached.write_bytes(b"last verified")
            def collect(result):
                with (
                    patch.object(update_menu, "ROOT", root),
                    patch.object(update_menu, "posts", return_value=posts),
                    patch.object(update_menu, "fetch", side_effect=[
                        b"board", attachment, b"replacement", attachment, b"next week",
                    ]),
                    patch.object(update_menu, "parse_pdf", side_effect=[result, [{"day":"화", "meals":[]}]]),
                    redirect_stdout(io.StringIO()) as log,
                ):
                    update_menu.main()
                self.assertEqual("::warning title=Menu withheld::" in log.getvalue(),
                                 isinstance(result, update_menu.MenuValidationError))
                return json.loads(index.read_text())["weeks"]
            held, ready = collect(update_menu.MenuValidationError("incomplete"))
            self.assertEqual(held, {"start": str(monday), "end": str(posts[0][1]),
                                    "source": url, "status": "withheld"})
            self.assertEqual(cached.read_bytes(), b"last verified")
            self.assertEqual(ready["days"], [{"day":"화", "meals":[]}])
            restored, following_week = collect([{"day":"월", "meals":[]}])
            self.assertNotIn("status", restored)
            self.assertEqual(restored["days"], [{"day":"월", "meals":[]}])
            self.assertEqual(cached.read_bytes(), b"replacement")
            self.assertEqual(following_week, ready)

    def test_other_repeated_glyphs_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "Suspicious repeated PDF glyphs"):
            self.parse_week("정상메뉴 난류\n가가가가가")

    def test_unrecognized_allergen_still_fails(self):
        with self.assertRaisesRegex(ValueError, "Unrecognized PDF row"):
            self.parse_week("소보로메추리알조림 소고기, 알수없는성분")


if __name__ == "__main__":
    unittest.main()
