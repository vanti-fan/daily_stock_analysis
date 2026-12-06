"""Phase 3 B4: offline render isolation with archived fixture-only content."""
from datetime import date, datetime, timezone
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from src import financial_dashboard as fd, raw_data_archive as archive
from src.archive_replay import ReplayError, load_batch
from src.report_batch import ReportBatch
from src import unified_dashboard as ud


class Phase3B4(unittest.TestCase):
    def test_missing_numeric_is_not_zero_and_real_zero_is_kept(self):
        for value in (None, "3", float("nan"), False):
            self.assertEqual(fd.quality_metric({"usable": True, "value": value}, "volume"), fd.MISSING)
        self.assertEqual(fd.quality_metric({"usable": True, "value": 0, "unit": "share"}, "volume"), "0.00 股")
        self.assertEqual(fd.quality_metric({"usable": True, "value": 12_345, "unit": "share"}, "volume"), "1.23 万股")

    def test_supplier_status_is_not_collapsed_into_missing_data(self):
        self.assertEqual(fd.quality_label("RATE_LIMITED"), "供应方限流")
        self.assertEqual(fd.quality_label("NOT_CONFIGURED"), "未配置")
        self.assertEqual(fd.quality_label("NO_USABLE_RESULTS"), "无符合要求的新闻")

    def test_module_error_is_named_and_does_not_prevent_next_module(self):
        def broken():
            raise KeyError("bad archived source")
        failures = []
        pages, markdown = ud._isolated_module("research", "002938", failures, broken)
        self.assertEqual(pages, [])
        self.assertIn("002938", markdown[0])
        self.assertEqual(failures[0], {"stage": "report_module", "module": "research",
                                       "code": "002938", "reason": "KeyError"})
        self.assertEqual(ud._isolated_module("objective", "002938", failures, lambda: (["ok"], [])), (["ok"], []))

    def test_render_manifest_preserves_failures_and_later_success(self):
        dataset = ud.Dashboard("batch-example", [("first", ""), ("bad", ""), ("last", "")],
                               "# 完整报告", {}, {}, [], [], True)
        def renderer(pages, output, *, failures):
            failures.append({"stage": "render", "page": "bad", "reason": "layout_bounds"})
            return [output / "first.png", output / "last.png"]
        with tempfile.TemporaryDirectory() as root, patch.object(fd, "render_pages", side_effect=renderer):
            out = ud.save_dashboard(dataset, Path(root) / "report", mode="REPLAY")
            self.assertEqual(out.manifest["status"], "PARTIAL")
            self.assertEqual(out.manifest["rendered_png"], ["first.png", "last.png"])
            self.assertEqual(out.manifest["limitations"][0]["page"], "bad")
            self.assertIn("完整报告", (out.directory / "full-report.md").read_text())

    def test_sealed_archive_replays_and_rejects_tamper(self):
        with tempfile.TemporaryDirectory() as out:
            root = Path(out)
            batch = ReportBatch(datetime(2026, 12, 3, tzinfo=timezone.utc), batch_id="b4-fixed",
                                root=root, profile="OFFLINE_FIXTURE")
            subject = {"code": "002938", "name": "测试标的", "market": "cn", "query_id": "quote"}
            quote = {**subject, "currency": "CNY", "source": "fixture", "price": 20.0,
                     "change_pct": 0.0, "volume": 0, "quote_date": "2026-12-03", "is_stale": False}
            source = batch.call(archive.archive_inputs, root, **subject, quote=quote,
                                expected_trade_date="2026-12-03")
            batch.record("stock-inputs", subject, source)
            batch.record_target("quote", date(2026, 12, 3))
            batch.set_rows([{"code": "002938", "name": "测试标的", "status": "TIMEOUT"}], {"002938": "quote"})
            self.assertIsNotNone(batch.seal())
            dashboard = ud.build_dashboard(load_batch(root, batch.batch_id))
            self.assertIn("固定样本 · 非实时行情", dashboard.markdown)
            self.assertIn("0.00 股", dashboard.markdown)
            self.assertTrue(dashboard.pages)
            (source / "quote.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(ReplayError):
                load_batch(root, batch.batch_id)

    @unittest.skipUnless(os.environ.get("DSA_B4_CHROMIUM_TEST") == "1" and shutil.which("node"),
                         "opt in for real Chromium")
    def test_chromium_renders_neighboring_pages_and_preserves_long_text(self):
        from PIL import Image
        good = fd.page("固定样本", "2026-12-03", fd.section("报价", "<p>成交量与来源</p>"), "FIXTURE")
        long_text = "甲乙丙丁" * 800
        paginated = []
        fd.text_sections(paginated, "detail", "归档说明", "2026-12-03", [("文本", [long_text])], "FIXTURE")
        self.assertGreater(len(paginated), 1)
        self.assertEqual(sum(html.count("甲") for _, html in paginated), long_text.count("甲"))
        with tempfile.TemporaryDirectory() as out:
            failures = []
            paths = fd.render_pages([("before", good), ("oversize", '<div style="height:3100px"></div>'),
                                     ("after", good), *paginated], out, failures=failures)
            self.assertEqual(failures, [{"stage": "render", "page": "oversize", "reason": "layout_bounds"}])
            self.assertEqual([p.stem for p in paths[:2]], ["before", "after"])
            self.assertEqual(len(paths), 2 + len(paginated))
            self.assertFalse((Path(out) / "oversize.png").exists())
            for path in paths:
                with Image.open(path) as image:
                    image.load()
                    self.assertEqual(image.width, 2160)
                    self.assertLessEqual(image.height, 3600)
