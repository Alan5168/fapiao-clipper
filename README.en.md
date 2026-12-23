# Fapiao Clipper (`fapiao-clipper`) 🧾

> **Zero-retention Chinese PDF/OFD invoice parser, global receipt extractor, China SAT-28 cross-border reimbursement pack, and Agent-Native REST/MCP server.**

[中文文档](./README.md) · [Cloud Portal (upcoming at `i.laoli.site/fapiao`)](https://i.laoli.site/fapiao) · [ClawHub](https://clawhub.ai/skills/fapiao-clipper)

---

## Why Fapiao Clipper?

1. **Digital PDF & Native OFD XML (Zero Garbled Fonts)** — Extracts Chinese e-invoices directly from PDF text layers and OFD XML coordinates without heavy local VLMs or font-rendering tofu blocks.
2. **Global Receipt & Cross-Border China Reimbursement** — Parses USD/EUR/GBP/JPY PDFs/receipts with IRS Schedule C & VAT hints, and generates **China SAT Announcement No. 28 (2018) Article 11** bilingual translation sheets + 5-item evidence checklists for overseas dining/travel receipts brought back to China.
3. **Agent-Native by Design** — Exposes `/llms.txt`, `/openapi.json`, Streamable HTTP `POST /mcp`, and anonymous free quotas with `HTTP 402 Payment Required` prepaid credit keys (`Authorization: Bearer fp_live_...`).
4. **Zero-Retention Privacy** — Cloud requests process uploads strictly inside ephemeral per-request memory/temp directories and discard files immediately.

---

## Quickstart (CLI + Cloud API + MCP)

### 1. Local CLI
```bash
git clone https://github.com/Alan5168/fapiao-clipper.git
cd fapiao-clipper
python3 -m venv .venv && source .venv/bin/activate
pip install -e .

fapiao scan
fapiao list
fapiao problems --export
fapiao export --format both
```

### 2. Cloud Web Portal & MCP Server (Self-Host or Preview)
```bash
pip install -e ".[cloud]"
uvicorn cloud_app.main:app --no-proxy-headers --host 127.0.0.1 --port 8000
```

Anonymous quotas use the actual connection address by default. For reverse-proxy deployments, verify the immediate peer and set `FAPIAO_TRUSTED_PROXIES` to a comma-separated list of dedicated IPv4/IPv6 addresses or CIDRs. Do not trust entire public or shared client networks. Trusted proxies must overwrite or correctly append `X-Forwarded-For` and normalize it to one field. Without this configuration, clients behind one proxy may share a quota; invalid forwarding information falls back to the connection address. Keep `--no-proxy-headers` (also set in the Docker command) to avoid a second, server-level rewrite.


Endpoints exposed:
- `GET /` — Product portal & quickstart
- `GET /fapiao` — No-login web workspace (Chinese fapiao + cross-border receipt pack)
- `GET /llms.txt` & `GET /fapiao/llms.txt` — Machine-readable agent specs
- `GET /openapi.json` — OpenAPI 3.1 schema
- `POST /mcp` — Streamable HTTP MCP (`parse_invoice`, `audit_invoices`, `cn_crossborder_compliance_check`, `get_pricing_and_quota`)
- `POST /api/v1/fapiao/parse` / `audit` / `pack` / `crossborder-pack`

### 3. OpenClaw / ClawHub
```bash
npx clawhub@latest install fapiao-clipper
```

---

## License

MIT License — see [LICENSE](./LICENSE).
