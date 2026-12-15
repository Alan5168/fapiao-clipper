import fitz

from invoice_clipper.case import compile_case, compile_files
from invoice_clipper.rules import expense_class, extract_items, purpose_classes, same_title

from test_qr import _invoice_pdf


def _inv(number, category, amount=100.0, buyer="星河科技有限公司", **extra):
    return {"filename": f"{number}.pdf", "fields": {
        "invoice_number": number, "category": category, "amount_with_tax": amount, "buyer": buyer, **extra}}


def test_extract_items_and_class():
    text = "*服装*袜子 1 双\n*服装*袜子\n*生产生活服务*餐饮服务 x"
    assert extract_items(text) == ["*服装*袜子", "*生产生活服务*餐饮服务"]
    assert expense_class("*生产生活服务*餐饮服务") == "餐饮"
    assert expense_class("*花卉*鲜花") == "花卉绿植"
    assert expense_class("*生产生活服务*服务费") == ""


def test_purpose_classes():
    assert purpose_classes("出差北京") == {"交通", "住宿", "餐饮"}
    assert "花卉绿植" in purpose_classes("买鲜花布置展厅")
    assert purpose_classes("") == frozenset()


def test_same_title_ignores_spaces_and_bracket_width():
    assert same_title("星河科技（北京）有限公司", "星河科技(北京) 有限公司")
    assert not same_title("", "")


def test_clean_pack_passes():
    report = compile_case(
        [_inv("1", "*花卉*鲜花"), _inv("2", "*园艺产品*盆栽")],
        purpose="布置展厅",
        buyer_title="星河科技有限公司",
    )
    assert report["summary"]["passed"] == 2
    assert report["exceptions"] == []


def test_each_reason_code():
    report = compile_case(
        [
            _inv("1", "*花卉*鲜花"),
            _inv("1", "*花卉*鲜花"),                                   # DUP_KEY
            _inv("2", "*服装*袜子"),                                   # ITEM_PURPOSE_MISMATCH
            _inv("3", "*花卉*鲜花", qr_mismatch=["amount"]),           # QR_TEXT_MISMATCH
            _inv("4", "*花卉*鲜花", buyer="个人"),                     # TITLE_UNKNOWN
        ],
        purpose="布置展厅",
        buyer_title="星河科技有限公司",
    )
    codes = {(e["case"], e["code"]) for e in report["exceptions"]}
    assert codes == {
        (1, "DUP_KEY"),
        (2, "ITEM_PURPOSE_MISMATCH"),
        (3, "QR_TEXT_MISMATCH"),
        (4, "TITLE_UNKNOWN"),
    }
    assert report["summary"]["exception_rate"] == 0.8


def test_missing_proof_and_attachment():
    hotel = _inv("9", "*生产生活服务*住宿")
    missing = compile_case([hotel], purpose="出差")
    assert [e["code"] for e in missing["exceptions"]] == ["MISSING_PROOF"]

    found = compile_case([hotel], [{"filename": "酒店水单.jpg", "text": ""}, {"filename": "付款截图.png"}], purpose="出差")
    assert found["exceptions"] == []
    assert found["cases"][0]["attachments"] == ["酒店水单.jpg"]
    assert found["unassigned_attachments"] == ["付款截图.png"]


def test_unknown_purpose_does_not_judge_items():
    report = compile_case([_inv("1", "*服装*袜子")], purpose="其他")
    assert report["exceptions"] == []


def test_compile_files_keeps_non_invoice_evidence(tmp_path):
    (tmp_path / "a.pdf").write_bytes(_invoice_pdf("120.00"))
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), "银行回单 付款成功 120.00", fontname="china-s")
    (tmp_path / "回单.pdf").write_bytes(doc.tobytes())
    doc.close()

    report = compile_files(tmp_path.iterdir(), purpose="")

    assert report["summary"]["invoices"] == 1
    assert report["unassigned_attachments"] == ["回单.pdf"]
    assert (tmp_path / "a.pdf").exists() and (tmp_path / "回单.pdf").exists()
