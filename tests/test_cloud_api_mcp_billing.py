import base64
import hashlib
import hmac
import io
import json
import time
import zipfile
from xml.etree import ElementTree as ET

import fitz
import pytest
from fastapi.testclient import TestClient

from cloud_app.main import app


def _make_synthetic_ofd_bytes() -> bytes:
    def content(items):
        root = ET.Element("ofd:Page", {"xmlns:ofd": "http://www.ofdspec.org/2016"})
        for x, y, value in items:
            obj = ET.SubElement(root, "ofd:TextObject", {"Boundary": f"{x} {y} 15 4"})
            ET.SubElement(obj, "ofd:TextCode").text = value
        return ET.tostring(root, encoding="utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(
            "Doc_0/Pages/Page_0/Content.xml",
            content((
                (116, 15, "26112000000001234567"),
                (116, 23, "2026年12月14日"),
                (124, 34, "云岭服务有限公司"),
                (21, 34, "星河科技有限公司"),
                (112, 80, "￥900.00"),
                (132, 80, "￥90.00"),
                (151, 85, "￥990.00"),
            )),
        )
        archive.writestr(
            "Doc_0/Tpls/Tpl_0/Content.xml",
            content((
                (94, 15, "发票号码："),
                (94, 23, "开票日期："),
                (105, 34, "名称："),
                (5, 34, "名称："),
            )),
        )
    return buf.getvalue()


def _make_synthetic_pdf_bytes(text_lines: list[str]) -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    y = 72
    for line in text_lines:
        page.insert_text((72, y), line)
        y += 20
    data = doc.tobytes()
    doc.close()
    return data


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CREDITS_DB_PATH", str(tmp_path / "credits.sqlite3"))
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example-portal.test")
    monkeypatch.setenv("BILLING_MODE", "sandbox")
    monkeypatch.setenv("FAPIAO_TRUSTED_PROXIES", "")
    monkeypatch.setenv("FREE_DIGITAL_DAILY_LIMIT", "2")
    monkeypatch.setenv("FREE_VISION_DAILY_LIMIT", "1")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test_secret")
    monkeypatch.setenv("CN_PAY_WEBHOOK_SECRET", "cn_test_secret")
    monkeypatch.setenv("ADMIN_MINT_SECRET", "admin_test_secret")
    for k in ("FAPIAO_OCR_API_KEY", "ARK_API_KEY", "VOLCENGINE_API_KEY", "SILICONFLOW_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    with TestClient(app) as tc:
        yield tc


def test_portal_and_discovery_routes(client: TestClient):
    for path in ("/health", "/", "/fapiao", "/fapiao/ofd-to-excel", "/fapiao/pdf-merge", "/fapiao/crossborder-receipt", "/fapiao/a4-layout"):
        resp = client.get(path)
        assert resp.status_code == 200, f"failed route: {path}"

    llms = client.get("/llms.txt")
    assert llms.status_code == 200
    assert "https://example-portal.test/fapiao/llms.txt" in llms.text

    fapiao_llms = client.get("/fapiao/llms.txt")
    assert fapiao_llms.status_code == 200
    assert "HTTP 402" in fapiao_llms.text

    openapi = client.get("/openapi.json")
    assert openapi.status_code == 200
    assert "/api/v1/fapiao/parse" in openapi.json()["paths"]


def test_parse_ofd_and_security_rejections(client: TestClient):
    ofd_bytes = _make_synthetic_ofd_bytes()
    resp = client.post(
        "/api/v1/fapiao/parse",
        files={"file": ("sample.ofd", ofd_bytes, "application/octet-stream")},
        data={"mode": "cn_fapiao"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["engine"] == "ofd_xml"
    assert body["tier_used"] == "digital_local"
    assert body["fields"]["invoice_number"] == "26112000000001234567"
    assert body["fields"]["amount_with_tax"] == 990.0
    assert len(body["sha256"]) == 64
    assert body["normalized"]["gross_minor"] == 99000

    # Reject forged fake.pdf (non-PDF magic bytes)
    bad_magic = client.post(
        "/api/v1/fapiao/parse",
        files={"file": ("fake.pdf", b"hello world", "application/pdf")},
    )
    assert bad_magic.status_code == 400

    # Reject path traversal and unsupported extension (using same client -> 2nd quota unit or 400)
    bad_trav = client.post(
        "/api/v1/fapiao/parse",
        files={"file": ("../../evil.pdf", b"%PDF-1.4", "application/pdf")},
    )
    assert bad_trav.status_code == 400

    bad_exe = client.post(
        "/api/v1/fapiao/parse",
        files={"file": ("malware.exe", b"MZ", "application/octet-stream")},
    )
    assert bad_exe.status_code == 400


def test_anon_quota_402_and_dual_billing_stripe_cn(client: TestClient):
    ofd_bytes = _make_synthetic_ofd_bytes()
    # FREE_DIGITAL_DAILY_LIMIT = 2
    for _ in range(2):
        r = client.post("/api/v1/fapiao/parse", files={"file": ("ok.ofd", ofd_bytes, "application/octet-stream")})
        assert r.status_code == 200

    # 3rd anonymous call triggers HTTP 402
    r_402 = client.post("/api/v1/fapiao/parse", files={"file": ("ok.ofd", ofd_bytes, "application/octet-stream")})
    assert r_402.status_code == 402
    p402 = r_402.json()
    assert p402["error"] == "payment_required"
    assert "/api/v1/billing/checkout" in p402["checkout_endpoint"]

    # Checkout in sandbox returns sandbox_preview
    chk = client.post("/api/v1/billing/checkout", json={"sku": "pack_100"})
    assert chk.status_code == 200
    assert chk.json()["mode"] == "sandbox_preview"

    # Stripe webhook HMAC verification + idempotency
    event_payload = json.dumps({
        "id": "evt_test_001",
        "type": "checkout.session.completed",
        "data": {"object": {"metadata": {"sku": "pack_100", "credits": "100"}}},
    }).encode("utf-8")
    ts = int(time.time())
    sig = hmac.new(b"whsec_test_secret", f"{ts}.".encode("utf-8") + event_payload, hashlib.sha256).hexdigest()

    bad_wh = client.post(
        "/api/v1/billing/stripe/webhook",
        content=event_payload,
        headers={"Stripe-Signature": f"t={ts},v1=deadbeef"},
    )
    assert bad_wh.status_code == 400

    ok_wh = client.post(
        "/api/v1/billing/stripe/webhook",
        content=event_payload,
        headers={"Stripe-Signature": f"t={ts},v1={sig}"},
    )
    assert ok_wh.status_code == 200
    minted_key = ok_wh.json()["api_key"]
    assert minted_key.startswith("fp_live_")

    # Duplicate event id is idempotent no-op
    dup_wh = client.post(
        "/api/v1/billing/stripe/webhook",
        content=event_payload,
        headers={"Stripe-Signature": f"t={ts},v1={sig}"},
    )
    assert dup_wh.status_code == 200
    assert dup_wh.json()["duplicate"] is True

    # Authenticated parse deducts 1 credit
    auth_parse = client.post(
        "/api/v1/fapiao/parse",
        files={"file": ("ok.ofd", ofd_bytes, "application/octet-stream")},
        headers={"Authorization": f"Bearer {minted_key}"},
    )
    assert auth_parse.status_code == 200
    bal = client.get("/api/v1/billing/balance", headers={"Authorization": f"Bearer {minted_key}"})
    assert bal.status_code == 200
    assert bal.json()["credits"] == 99

    # CN webhook HMAC + single-use redeem code
    cn_body = json.dumps({"order_id": "cn_ord_001", "sku": "pack_100"}).encode("utf-8")
    cn_sig = hmac.new(b"cn_test_secret", cn_body, hashlib.sha256).hexdigest()
    cn_wh = client.post(
        "/api/v1/billing/cn-webhook",
        content=cn_body,
        headers={"X-CN-Signature": cn_sig},
    )
    assert cn_wh.status_code == 200
    redeem_code = cn_wh.json()["redeem_code"]

    redeem_ok = client.post(
        "/api/v1/billing/redeem",
        json={"code": redeem_code},
        headers={"Authorization": f"Bearer {minted_key}"},
    )
    assert redeem_ok.status_code == 200
    assert redeem_ok.json()["credits"] == 199

    # Second use rejected
    redeem_dup = client.post("/api/v1/billing/redeem", json={"code": redeem_code})
    assert redeem_dup.status_code == 400


def test_pack_zip_and_crossborder_and_global_receipt(client: TestClient):
    pdf_bytes = _make_synthetic_pdf_bytes([
        "Blue Bottle Coffee San Francisco",
        "Date: 2026-12-10",
        "Subtotal: $40.00",
        "Tax: $3.45",
        "Total Paid: $43.45",
        "Paid via Visa",
    ])
    g_resp = client.post(
        "/api/v1/fapiao/parse",
        files={"file": ("receipt.pdf", pdf_bytes, "application/pdf")},
        data={"mode": "global_receipt"},
    )
    assert g_resp.status_code == 200
    g_data = g_resp.json()
    assert g_data["ok"] is True
    assert g_data["fields"]["currency"] == "USD"
    assert g_data["fields"]["total"] == 43.45
    assert g_data["fields"]["category_schedule_c"] == "Meals"

    xb = client.post(
        "/api/v1/fapiao/crossborder-pack",
        json={
            "merchant": "Blue Bottle Coffee",
            "date": "2026-12-10",
            "currency": "USD",
            "amount": 43.45,
            "fx_rate_to_cny": 7.25,
            "purpose": "差旅餐饮",
        },
    )
    assert xb.status_code == 200
    xb_data = xb.json()
    assert xb_data["cny_amount"] == 315.01
    assert xb_data["vat_input_deductible"] is False
    assert "2018年第28号" in xb_data["legal_basis"]
    assert len(xb_data["checklist"]) == 5

    # Pack ZIP (merged)
    cn_pdf = _make_synthetic_pdf_bytes([
        "电子发票（普通发票）",
        "发票号码：26112000000009998888",
        "开票日期：2026年12月11日",
        "购买方名称：星河科技有限公司",
        "销售方名称：云岭服务有限公司",
        "价税合计（小写）：￥120.00",
    ])
    cn_pdf_2 = _make_synthetic_pdf_bytes([
        "电子发票（普通发票）",
        "发票号码：26112000000009998889",
        "开票日期：2026年12月12日",
        "购买方名称：星河科技有限公司",
        "销售方名称：云岭服务有限公司",
        "价税合计（小写）：￥80.00",
    ])
    pack_resp = client.post(
        "/api/v1/fapiao/pack",
        files=[("files", ("cn_invoice.pdf", cn_pdf, "application/pdf"))],
    )
    assert pack_resp.status_code == 200
    assert pack_resp.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(pack_resp.content), "r") as zf:
        names = zf.namelist()
        assert "报销明细.xlsx" in names
        assert "audit_summary.json" in names

    # Pack ZIP with A4 2-up layout (2 single-page PDFs -> 1 A4 page), using a separate transport peer.
    with _peer_client("192.0.2.99") as other:
        nup_resp = other.post(
            "/api/v1/fapiao/pack",
            files=[
                ("files", ("inv1.pdf", cn_pdf, "application/pdf")),
                ("files", ("inv2.pdf", cn_pdf_2, "application/pdf")),
            ],
            data={"layout": "a4_2up"},
        )
    assert nup_resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(nup_resp.content), "r") as zf:
        assert "报销发票_A4拼版.pdf" in zf.namelist()
        nup_doc = fitz.open(stream=zf.read("报销发票_A4拼版.pdf"), filetype="pdf")
        assert len(nup_doc) == 1
        nup_doc.close()


def test_mcp_streamable_http(client: TestClient):
    init_resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_resp.status_code == 200
    assert init_resp.json()["result"]["serverInfo"]["name"] == "fapiao-clipper-mcp"

    list_resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    assert list_resp.status_code == 200
    tool_names = [t["name"] for t in list_resp.json()["result"]["tools"]]
    assert set(tool_names) == {
        "parse_invoice",
        "audit_invoices",
        "compile_reimbursement_pack",
        "cn_crossborder_compliance_check",
        "get_pricing_and_quota",
    }

    ofd_b64 = base64.b64encode(_make_synthetic_ofd_bytes()).decode("ascii")
    call_resp = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "parse_invoice",
                "arguments": {"filename": "mcp.ofd", "file_base64": ofd_b64, "mode": "cn_fapiao"},
            },
        },
    )
    assert call_resp.status_code == 200
    result_obj = json.loads(call_resp.json()["result"]["content"][0]["text"])
    assert result_obj["ok"] is True
    assert result_obj["fields"]["invoice_number"] == "26112000000001234567"

    xb_resp = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "cn_crossborder_compliance_check",
                "arguments": {"merchant": "Tokyo Ramen", "currency": "JPY", "amount": 1500, "fx_rate_to_cny": 0.048},
            },
        },
    )
    assert xb_resp.status_code == 200
    xb_obj = json.loads(xb_resp.json()["result"]["content"][0]["text"])
    assert xb_obj["cny_amount"] == 72.0


def _peer_client(host: str | None) -> TestClient:
    """Set only the ASGI test transport address; no network or live proxy."""
    async def transport_app(scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "client": (host, 12345) if host is not None else None}
        await app(scope, receive, send)
    return TestClient(transport_app)


def _quota_used(tc: TestClient, headers=None) -> int:
    response = tc.get("/api/v1/billing/balance", headers=headers)
    assert response.status_code == 200
    return response.json()["digital_used"]


def _consume_digital(tc: TestClient, headers=None) -> None:
    response = tc.post("/api/v1/fapiao/parse",
                       files={"file": ("fixture.ofd", _make_synthetic_ofd_bytes(), "application/octet-stream")},
                       headers=headers)
    assert response.status_code == 200


def test_anonymous_identity_uses_peer_by_default(client):
    with _peer_client("192.0.2.11") as tc:
        _consume_digital(tc)
        forwarded = {"X-Forwarded-For": "198.51.100.9"}
        assert _quota_used(tc, forwarded) == 1
        response = tc.post("/mcp", headers=forwarded, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "get_pricing_and_quota", "arguments": {}},
        })
        assert response.status_code == 200
        assert json.loads(response.json()["result"]["content"][0]["text"])["quota"]["digital_used"] == 1
    with _peer_client("192.0.2.12") as tc:
        assert _quota_used(tc) == 0


def test_explicit_proxy_chain_uses_canonical_client(client, monkeypatch):
    monkeypatch.setenv("FAPIAO_TRUSTED_PROXIES", "192.0.2.0/28,2001:db8:1::/64,::ffff:198.51.100.1")
    with _peer_client("192.0.2.1") as tc:
        _consume_digital(tc, {"X-Forwarded-For": "2001:db8:2::4, 192.0.2.2"})
        assert _quota_used(tc, {"X-Forwarded-For": "2001:0db8:0002:0:0:0:0:4"}) == 1
        assert _quota_used(tc, {"X-Forwarded-For": "2001:db8:2::5"}) == 0
    with _peer_client("2001:db8:1::1") as tc:
        assert _quota_used(tc, {"X-Forwarded-For": "2001:db8:2::4"}) == 1
    with _peer_client("::ffff:198.51.100.1") as tc:
        assert _quota_used(tc, {"X-Forwarded-For": "2001:db8:2::4"}) == 1
    with _peer_client("203.0.113.4") as tc:
        assert _quota_used(tc, {"X-Forwarded-For": "2001:db8:2::4"}) == 0


def test_proxy_missing_or_invalid_chain_has_stable_fallback(client, monkeypatch):
    monkeypatch.setenv("FAPIAO_TRUSTED_PROXIES", "192.0.2.0/28")
    with _peer_client("192.0.2.1") as tc:
        _consume_digital(tc)
        assert _quota_used(tc, {"X-Forwarded-For": "not-an-ip"}) == 1
        assert _quota_used(tc, {"X-Forwarded-For": "192.0.2.2"}) == 1
        assert _quota_used(tc, {"X-Forwarded-For": ""}) == 1
        assert _quota_used(tc, [("X-Forwarded-For", "198.51.100.9"),
                                ("X-Forwarded-For", "198.51.100.10")]) == 1


def test_ipv4_mapped_and_missing_peer_are_stable(client):
    with _peer_client("::ffff:192.0.2.11") as tc:
        _consume_digital(tc)
    with _peer_client("192.0.2.11") as tc:
        assert _quota_used(tc) == 1
    with _peer_client(None) as tc:
        _consume_digital(tc)
        assert _quota_used(tc, {"X-Forwarded-For": "198.51.100.9"}) == 1


@pytest.mark.parametrize("value", ["*", "0.0.0.0/0", "::/0", "::ffff:0:0/96", "invalid", "192.0.2.1,"])
def test_invalid_trusted_proxy_configuration_fails_closed(monkeypatch, value):
    from cloud_app.config import load_settings
    monkeypatch.setenv("FAPIAO_TRUSTED_PROXIES", value)
    with pytest.raises(ValueError, match="FAPIAO_TRUSTED_PROXIES"):
        load_settings()
