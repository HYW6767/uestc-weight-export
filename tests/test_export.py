"""Unit tests for export_elect_snapshot.py."""

from __future__ import annotations

import csv
import os
import tempfile
import unittest
from pathlib import Path

from openpyxl import load_workbook

import eams_auth
import export_elect_snapshot as exp


class TestExportElectSnapshot(unittest.TestCase):
    def test_detect_platform_and_kind(self) -> None:
        self.assertEqual(exp.detect_platform("2026-2027 学年 2 学期 第一轮A平台（专业计划内课程）"), "A平台")
        self.assertEqual(exp.detect_platform("第一轮B平台（体育/素选）"), "B平台")
        self.assertEqual(exp.detect_platform("第一轮C平台（通识选修）"), "C平台")
        self.assertEqual(exp.classify_course_kind("学科基础必修", "离散数学"), "必修")
        self.assertEqual(exp.classify_course_kind("通识选修", "人工智能导论"), "选修")
        self.assertEqual(exp.classify_course_kind("", "体育II"), "必修")

    def test_export_xlsx_structure_and_formulas(self) -> None:
        records, cashes = exp.fetch_snapshot_from_demo(exported_at="2026-12-23 18:00:00")
        self.assertGreater(len(records), 0)
        elected_expected = [r for r in records if r["elected"]]
        self.assertGreater(len(elected_expected), 0)

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "snapshot.xlsx"
            exp.export_to_xlsx(records, cashes, out)
            self.assertTrue(out.exists())

            wb = load_workbook(out, data_only=False)
            self.assertEqual(
                wb.sheetnames,
                [exp.SHEET_ELECTED, exp.SHEET_ALL, exp.SHEET_SUMMARY],
            )

            ws_e = wb[exp.SHEET_ELECTED]
            headers = [ws_e.cell(row=1, column=c).value for c in range(1, 21)]
            self.assertEqual(headers, exp.HEADERS)
            self.assertEqual(headers[-1], "最后是否选中")
            self.assertEqual(ws_e.max_row, len(elected_expected) + 1)
            for r in range(2, ws_e.max_row + 1):
                self.assertIn(ws_e.cell(row=r, column=20).value, (None, ""))
            self.assertGreaterEqual(len(ws_e.data_validations.dataValidation), 1)

            ws_a = wb[exp.SHEET_ALL]
            self.assertEqual(ws_a.max_row, len(records) + 1)
            self.assertEqual(ws_a.cell(row=1, column=20).value, "最后是否选中")

            ws_s = wb[exp.SHEET_SUMMARY]
            formulas = [
                str(ws_s.cell(row=r, column=2).value or "")
                for r in range(1, ws_s.max_row + 1)
            ]
            joined = "\n".join(formulas)
            self.assertIn("COUNTIF", joined)
            self.assertIn("AVERAGEIF", joined)
            self.assertIn("SUMIF", joined)

    def test_export_csv_bom_and_last_column(self) -> None:
        records, _ = exp.fetch_snapshot_from_demo(exported_at="2026-12-23 18:00:00")
        elected_cnt = sum(1 for r in records if r["elected"])
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "snapshot.csv"
            exp.export_to_csv(records, out, only_elected=True)
            raw = out.read_bytes()
            self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
            with out.open("r", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.reader(f))
            self.assertEqual(rows[0][-1], "最后是否选中")
            self.assertEqual(len(rows), elected_cnt + 1)
            for r in rows[1:]:
                self.assertEqual(r[-1], "")

    def test_find_default_browser_executable(self) -> None:
        if os.name != "nt":
            return
        exe = eams_auth.find_browser_executable("default")
        self.assertTrue(os.path.isfile(exe))
        def_exe = eams_auth.find_default_browser_executable()
        if def_exe is not None:
            self.assertTrue(os.path.isfile(def_exe))

    def test_deduplicate_records_across_ab_platforms(self) -> None:
        ts = "2026-12-23 18:00:00"
        math_course = {
            "id": "1001",
            "no": "A01001.01",
            "code": "A01001",
            "name": "微积分Ⅱ",
            "course_type": "学科基础必修",
            "credits": 5,
            "teachers": "高中喜",
            "sc": 80,
            "lc": 80,
            "elected": True,
            "my_weight": 0,
        }
        pe_course = {
            "id": "2002",
            "no": "B02002.01",
            "code": "B02002",
            "name": "器械健身B",
            "course_type": "公共体育",
            "credits": 1,
            "teachers": "苏蔓青",
            "sc": 40,
            "lc": 30,
            "elected": True,
            "my_weight": None,
        }
        pe_with_weight = {**pe_course, "my_weight": 100}
        raw_records = [
            {"platform": exp.detect_platform("第一轮A平台", math_course["code"], math_course["course_type"], math_course["name"], math_course["no"]), "elected": True, "no": math_course["no"], "id": math_course["id"], "row": exp.build_course_row(math_course, "第一轮A平台", ts)},
            {"platform": exp.detect_platform("第一轮B平台", math_course["code"], math_course["course_type"], math_course["name"], math_course["no"]), "elected": True, "no": math_course["no"], "id": math_course["id"], "row": exp.build_course_row(math_course, "第一轮B平台", ts)},
            {"platform": exp.detect_platform("第一轮A平台", pe_course["code"], pe_course["course_type"], pe_course["name"], pe_course["no"]), "elected": True, "no": pe_course["no"], "id": pe_course["id"], "row": exp.build_course_row(pe_course, "第一轮A平台", ts)},
            {"platform": exp.detect_platform("第一轮B平台", pe_with_weight["code"], pe_with_weight["course_type"], pe_with_weight["name"], pe_with_weight["no"]), "elected": True, "no": pe_with_weight["no"], "id": pe_with_weight["id"], "row": exp.build_course_row(pe_with_weight, "第一轮B平台", ts)},
        ]
        deduped = exp.deduplicate_records(raw_records)
        self.assertEqual(len(deduped), 2)
        by_id = {r["id"]: r for r in deduped}
        self.assertEqual(by_id["1001"]["platform"], "A平台")
        self.assertEqual(by_id["2002"]["platform"], "B平台")
        self.assertEqual(by_id["2002"]["row"][17], 100)


if __name__ == "__main__":
    unittest.main()
