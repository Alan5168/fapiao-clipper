# 业务规则清单

这里列出发票夹子的每条判定规则。凡是被两条以上流程用到的规则，都只在 `invoice_clipper/rules.py` 里定义一次。改规则时，先改这里和对应测试，再改代码。

## 识别

| 规则 | 内容 | 定义处 | 测试 |
|---|---|---|---|
| 读文本层 | PDF 文本层只读一次：先用 PyMuPDF，读到的文字不超过 50 字时再用 pdfplumber 读一遍。CLI 和云端走同一个函数 | `engines/pdf_text.read_pdf_text` | `test_rules::test_processor_reads_text_layer_once…` |
| 非发票过滤 | 有文本层的文件，必须同时含「发票」和「发票号码」才当发票处理；没有文本层的扫描件和照片不在这一步判定 | `rules.looks_like_invoice_text` | `test_rules::test_invoice_text_gate` |
| 引擎降级 | 识别结果置信度 < 0.6 时视为失败，换引擎链里的下一个 | `rules.CONFIDENCE_THRESHOLD` | `test_invoice_parsing` |
| 关键字段 | 发票号码、日期、销售方、价税合计。每缺一个，置信度 ×0.5 | `engines/pdf_text.REQUIRED_FIELDS` | `test_invoice_parsing` |
| 日期格式 | `2026年5月3日` 和 `2026-5-3` 一律写成 `2026-05-03`，其他格式保持原样 | `rules.normalize_date` | `test_rules::test_normalize_date` |
| 二维码层 | 开关 `ocr.qr_first`（默认关）。打开后，二维码补全号码、代码、日期、类型；两个金额字段都为空时才用二维码金额补。所有引擎都失败而二维码能读时，按置信度 0.7 出结果，引擎名记为 `qr` | `qr.reconcile`、`recognizer.QR_ONLY_CONFIDENCE` | `test_qr` |
| 二维码与文本不一致 | 二维码字段与文本识别结果不一致时，记入 `qr_mismatch`，同时给出 WARN `QR_TEXT_MISMATCH`。金额容差为 0.01 | `qr.reconcile`、`verifier` | `test_qr` |

## 去重

| 规则 | 内容 | 定义处 | 测试 |
|---|---|---|---|
| 同一张票 | 以（发票代码，发票号码）为身份。全电发票没有代码，旧纸票的代码也可能漏识别，所以任一方代码为空时，只比号码 | `rules.same_invoice`、`rules.SAME_INVOICE_SQL` | `test_qr::test_same_invoice` |
| 批量审计 | 同一批里出现同一张票：金额相同记 `DUPLICATE`，金额不同记 `DUPLICATE_NUMBER`，两者都是 BLOCK | `cloud_core.audit_invoice_batch` | `test_qr::test_audit_uses_invoice_code` |
| 本地入库 | 库里已有同一张票时跳过，不入库 | `processor` + `database.count_same_invoice` | `test_qr::test_count_same_invoice` |

## 报销包（`case.compile_case`）

一张发票就是一个费用项。没有异常的费用项直接通过，有异常的列入异常清单，附原因码。

| 原因码 | 级别 | 触发条件 | 定义处 |
|---|---|---|---|
| `DUP_KEY` | BLOCK | 本批里与前面某张是同一张票，判定规则同「同一张票」 | `rules.same_invoice` |
| `ITEM_PURPOSE_MISMATCH` | WARN | 事由能对应到允许的费用类别，品名也能归类，但品名的类别不在允许范围内。事由或品名有一方归不了类时不判 | `rules.PURPOSE_CLASSES`、`rules.EXPENSE_CLASS_KEYWORDS` |
| `QR_TEXT_MISMATCH` | WARN | 二维码与票面识别不一致（编译时总是打开二维码层） | `qr.reconcile` |
| `TITLE_UNKNOWN` | WARN | 给了公司抬头时，购买方为空或与抬头不同；比较时忽略空格和全角/半角括号 | `rules.same_title` |
| `MISSING_PROOF` | WARN | 交通类发票本批没有文件名或文本含「行程单 / 行程」的附单；住宿类发票没有含「水单 / 住宿清单 / 入住」的附单 | `rules.PROOF_REQUIRED` |

- 品名：数电票文本层里的「\*税收分类\*品名」写入 `category`，最多保留 5 条（`rules.extract_items`）。
- 附单：有文本层但不像发票的文件，以及没有任何引擎能读出发票字段的文件，都算附单，保留在报销包里，不丢弃。
- 单张风控（跨年、敏感词等）的原有告警原样带入；单张的 `DUPLICATE` 由本批的 `DUP_KEY` 代替。
- 异常率 = 有异常的费用项数 ÷ 费用项总数。

## 风控（`verifier.verify_invoice`）

| 代码 | 级别 | 触发条件 |
|---|---|---|
| `BANNED_ITEM` | WARN | 销售方、购买方、类别或票种中出现内控敏感词，只报第一个命中的词 |
| `PERSONAL_RECEIPT` | WARN | 购买方为空、等于「无」或「-」、或含「个人」，且不属于差旅、交通、通讯这类例外 |
| `WRONG_TITLE` | WARN | 购买方抬头命中已知错字模式 |
| `CROSS_YEAR` | WARN | 开票年份 ≠ 当前北京时间年份 |
| `FUTURE_DATE` | WARN | 开票日期晚于北京时间的今天 |
| `DUPLICATE` | BLOCK | 本地库里同一张票不止一条 |
| `QR_TEXT_MISMATCH` | WARN | 见上文「二维码与文本不一致」 |
| `IMPOSSIBLE_TAX` | BLOCK | 税额与价税合计之差 < 0.01 |
| `SUSPICIOUS_AMOUNT` | WARN | 价税合计 < 1 元且有税额 |

风险等级：有 BLOCK 时为 BLOCK；只有 WARN 时为 WARN；都没有时为 CLEAN（`cloud_core._risk_level_from_warnings`）。

## 时间

所有业务日期（跨年、未来日期、每日免费额度）一律按北京时间（UTC+8）计算，与服务器所在时区无关。见 `rules.BJT` 和 `rules.today_bjt`，测试为 `test_rules::test_today_is_beijing_date`。

## 计费

| 规则 | 内容 | 定义处 |
|---|---|---|
| 扣费档位 | 解析前只按后缀定档：`.pdf` 和 `.ofd` 按 `digital_local` 计；其他按 `vision_ocr` 计。即使 PDF 实为扫描件，也按 digital 计 | `rules.billing_tier` |
| 实际档位 | 结果中的 `tier_used` 按实际用到的引擎定：`pdf_text`、`ofd_xml`、`qr` 记为 `digital_local`，其他记为 `vision_ocr` | `rules.tier_used` |

## 存储

| 规则 | 内容 | 定义处 |
|---|---|---|
| 原文件去留 | `storage.move_originals` 默认为 true，识别成功后把原文件移进归档目录；设为 false 时改为复制，收件箱里的原文件保留。OFD 转出的 PDF 是程序生成的中间文件，无论设置如何都会被移走 | `processor` |
| 原文留存 | 本地库只存文本层的前 2000 字 | `rules.RAW_TEXT_LIMIT` |
| 云端 | 文件只在临时目录里处理，请求结束即删除，不落盘 | `cloud_core.parse_invoice_bytes` |
