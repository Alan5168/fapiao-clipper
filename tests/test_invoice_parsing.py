import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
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
