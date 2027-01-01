import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from invoice_clipper.engines.pdf_text import _extract_fields
from invoice_clipper.recognizer import InvoiceRecognizer


class InvoiceParsingTests(unittest.TestCase):
    def test_remark_cannot_override_labeled_total(self):
        fields = _extract_fields(
            "金额：￥900.00\n税额：￥90.00\n价税合计：￥990.00\n备注：￥7,777,777.00"
        )
        self.assertEqual(fields["amount_with_tax"], 990.0)
        self.assertEqual(fields["tax"], 90.0)

    def test_unlabeled_amounts_reconcile(self):
        fields = _extract_fields("合计 ￥1,200.00 ￥72.00 ￥1,272.00\n备注：￥7,777.00")
        self.assertEqual(
            (fields["amount"], fields["tax"], fields["amount_with_tax"]),
            (1200.0, 72.0, 1272.0),
        )

    def test_explicit_zero_tax_and_credit_total(self):
        for net in (1200.0, -1200.0):
            with self.subTest(net=net):
                fields = _extract_fields(
                    f"不含税金额：￥{net:,.2f}\n税额：￥0.00\n价税合计（小写）：￥{net:,.2f}"
                )
                self.assertEqual(
                    (fields["amount"], fields["tax"], fields["amount_with_tax"]),
                    (net, 0.0, net),
                )

    def test_joined_parties_follow_column_labels(self):
        for labels, buyer, seller in (
            ("购买方 销售方", "星河科技有限公司", "云岭服务有限公司"),
            ("销售方 购买方", "云岭服务有限公司", "星河科技有限公司"),
        ):
            with self.subTest(labels=labels):
                fields = _extract_fields(f"{labels}\n星河科技有限公司云岭服务有限公司")
                self.assertEqual((fields.get("buyer"), fields.get("seller")), (buyer, seller))

    def test_ofd_associates_template_labels_with_page_values(self):
        def content(items):
            root = ET.Element("ofd:Page", {"xmlns:ofd": "http://www.ofdspec.org/2016"})
            for x, y, value in items:
                obj = ET.SubElement(root, "ofd:TextObject", {"Boundary": f"{x} {y} 15 4"})
                ET.SubElement(obj, "ofd:TextCode").text = value
            return ET.tostring(root, encoding="utf-8")

        with TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.ofd"
            with ZipFile(path, "w") as archive:
                archive.writestr("Doc_0/Pages/Page_0/Content.xml", content((
                    (116, 15, "12345678901234567890"),
                    (116, 23, "2026年12月04日"),
                    (124, 34, "云岭服务有限公司"),
                    (21, 34, "星河科技有限公司"),
                    (112, 80, "￥900.00"),
                    (132, 80, "￥90.00"),
                    (151, 85, "￥990.00"),
                )))
                archive.writestr("Doc_0/Tpls/Tpl_0/Content.xml", content((
                    (94, 15, "发票号码："),
                    (94, 23, "开票日期："),
                    (105, 34, "名称："),
                    (5, 34, "名称："),
                )))
            result = InvoiceRecognizer({"ocr": {"provider": "disabled"}}).recognize(str(path))
        self.assertEqual(result.engine, "ofd_xml")
        self.assertEqual(result.data["invoice_number"], "12345678901234567890")
        self.assertEqual(result.data["date"], "2026-12-04")
        self.assertEqual(result.data["buyer"], "星河科技有限公司")
        self.assertEqual(result.data["seller"], "云岭服务有限公司")
        self.assertEqual(result.data["amount_with_tax"], 990.0)

    def test_personal_receipt_warning_fires_without_banned_item(self):
        from invoice_clipper.verifier import verify_invoice

        res = verify_invoice(
            {
                "seller": "星巴克咖啡有限公司",
                "buyer": "个人",
                "invoice_number": "26112000000001234567",
                "amount_with_tax": 42.0,
                "date": "2026-12-14",
                "category": "餐饮",
            },
            db_path=None,
        )
        codes = [w["code"] for w in res["warnings"]]
        self.assertIn("PERSONAL_RECEIPT", codes)

    def test_cli_problems_command_runs(self):
        from invoice_clipper.cli import cmd_problems
        from invoice_clipper.database import init_db, insert_invoice, update_verification_result

        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "test.db"
            init_db(str(db_path))
            inv_id = insert_invoice(
                str(db_path),
                {
                    "invoice_number": "99998888777766665555",
                    "invoice_code": "",
                    "date": "2026-12-10",
                    "amount": 100.0,
                    "amount_with_tax": 100.0,
                    "tax": 0.0,
                    "seller": "测试茅台商行",
                    "buyer": "测试公司",
                    "category": "其他",
                    "invoice_type": "电子发票",
                    "source": "test",
                    "original_filename": "test.pdf",
                    "stored_path": "",
                    "created_at": "2026-12-10T10:00:00",
                    "raw_text": "",
                    "raw_json": "{}",
                },
            )
            update_verification_result(
                str(db_path),
                inv_id,
                {"warnings": [{"level": "BLOCK", "code": "BANNED_ITEM", "message": "禁止项"}]},
            )
            cfg = {"storage": {"db_path": str(db_path), "base_dir": directory}}
            out = cmd_problems(cfg)
            self.assertIn("共发现 1 张问题发票", out)
            self.assertIn("测试茅台商行", out)

    @patch("invoice_clipper.verifier.today_bjt", new=lambda: date(2026, 12, 31))
    def test_verifier_no_false_positive_on_yantai_hotel_and_warns_maotai(self):
        from invoice_clipper.verifier import verify_invoice

        clean_res = verify_invoice(
            {
                "seller": "烟台希尔顿酒店有限公司",
                "buyer": "星河科技有限公司",
                "invoice_number": "26112000000001234568",
                "amount_with_tax": 500.0,
                "date": "2026-12-14",
                "category": "住宿",
            },
            db_path=None,
        )
        self.assertEqual([w["code"] for w in clean_res["warnings"]], [])

        warn_res = verify_invoice(
            {
                "seller": "贵州茅台专卖店",
                "buyer": "星河科技有限公司",
                "invoice_number": "26112000000001234569",
                "amount_with_tax": 1499.0,
                "date": "2026-12-14",
                "category": "商品",
            },
            db_path=None,
        )
        self.assertEqual(len(warn_res["warnings"]), 1)
        self.assertEqual(warn_res["warnings"][0]["code"], "BANNED_ITEM")
        self.assertEqual(warn_res["warnings"][0]["level"], "WARN")

    @patch("invoice_clipper.verifier.today_bjt", new=lambda: date(2027, 1, 1))
    def test_verifier_warns_on_previous_year_invoice_on_new_years_day(self):
        from invoice_clipper.verifier import verify_invoice

        res = verify_invoice(
            {
                "seller": "测试酒店",
                "buyer": "测试公司",
                "date": "2026-12-31",
                "category": "住宿",
                "amount_with_tax": 500.0,
            },
            db_path=None,
        )
        self.assertEqual(
            [(w["code"], w["level"]) for w in res["warnings"]],
            [("CROSS_YEAR", "WARN")],
        )

    def test_pdf_text_extracts_tax_ids_and_blacklist_sync_safe(self):
        from invoice_clipper.rules import normalize_date as _normalize_date

        fields = _extract_fields(
            "购买方名称：星河科技有限公司\n"
            "统一社会信用代码/纳税人识别号：91110108MA000001XX\n"
            "销售方名称：云岭服务有限公司\n"
            "统一社会信用代码/纳税人识别号：91310115MA000002YY\n"
            "价税合计：￥100.00"
        )
        self.assertEqual(fields.get("buyer_tax_id"), "91110108MA000001XX")
        self.assertEqual(fields.get("seller_tax_id"), "91310115MA000002YY")
        self.assertEqual(_normalize_date("2026年5月3日"), "2026-05-03")
        self.assertEqual(_normalize_date("2026-12-14"), "2026-12-14")


    def test_security_ssrf_and_schema_minor_units(self):
        from invoice_clipper.schema import to_minor_units
        from invoice_clipper.security import validate_public_url, validate_upload_magic

        self.assertEqual(to_minor_units(990.0), 99000)
        self.assertEqual(to_minor_units("43.45"), 4345)

        for bad_url in ("http://127.0.0.1/a", "http://169.254.169.254/latest", "file:///etc/passwd", "http://localhost:8000"):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(ValueError):
                    validate_public_url(bad_url)

        with self.assertRaises(ValueError):
            validate_upload_magic("fake.pdf", b"not a real pdf")
