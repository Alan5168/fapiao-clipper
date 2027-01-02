"""
文件处理模块 - 归档、命名、路径构建、PDF/OFD 转换
"""

import shutil
import re
import zipfile
import logging
from pathlib import Path
from xml.etree import ElementTree as ET
from typing import Dict, Optional

logger = logging.getLogger(__name__)


def ofd_to_pdf(ofd_path: Path, output_dir: Optional[Path] = None) -> Path:
    """
    将 OFD 文件转换为 PDF
    
    优先使用 easyofd Python 库，失败则尝试系统工具。
    
    Args:
        ofd_path: OFD 文件路径
        output_dir: 输出目录（默认为 OFD 所在目录）
    
    Returns:
        生成的 PDF 文件路径
    """
    if output_dir is None:
        output_dir = ofd_path.parent
    
    output_path = output_dir / f"{ofd_path.stem}.pdf"
    
    errors = []
    tmp_dir = None

    # 方法1: 使用 easyofd Python 库（推荐）
    # easyofd 不支持非 ASCII 路径（如中文文件名），需要先复制到临时目录
    try:
        import tempfile
        from easyofd import OFD

        tmp_dir = tempfile.mkdtemp(prefix="ofd_conv_")
        tmp_src = Path(tmp_dir) / "input.ofd"
        tmp_out = Path(tmp_dir) / "output.pdf"
        shutil.copy2(str(ofd_path), str(tmp_src))

        ofd = OFD()
        ofd.read(str(tmp_src), fmt="path")  # 先读取文件（传路径，不是 b64）
        pdf_bytes = ofd.to_pdf()  # 返回 PDF bytes，不接受参数

        if pdf_bytes:
            output_path.write_bytes(pdf_bytes)
            shutil.rmtree(tmp_dir, ignore_errors=True)
            logger.info(f"OFD 转 PDF 成功 (easyofd): {ofd_path.name}")
            return output_path
    except ImportError:
        errors.append("easyofd 未安装，请运行: pip install easyofd")
        if tmp_dir and Path(tmp_dir).exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
    except Exception as e:
        errors.append(f"easyofd: {e}")
        if tmp_dir and Path(tmp_dir).exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
    
    # 方法2: 使用系统工具 ofd2pdf
    try:
        import subprocess
        result = subprocess.run(
            ["ofd2pdf", str(ofd_path), str(output_path)],
            capture_output=True,
            text=True,
            timeout=30
        )
        if result.returncode == 0 and output_path.exists():
            logger.info(f"OFD 转 PDF 成功 (ofd2pdf): {ofd_path.name}")
            return output_path
    except FileNotFoundError:
        errors.append("ofd2pdf 系统工具未安装")
    except Exception as e:
        errors.append(f"ofd2pdf: {e}")
    
    # 如果所有方法都失败，抛出错误
    raise RuntimeError(
        f"OFD 转换 PDF 失败。已尝试方法: {'; '.join(errors)}。"
        f"请安装 easyofd (pip install easyofd) 或 ofd2pdf 系统工具。"
    )


IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff"}


def _pillow_frame_to_rgb(frame):
    """Apply EXIF orientation and flatten transparency onto white."""
    from PIL import Image, ImageOps

    oriented = ImageOps.exif_transpose(frame) or frame
    if oriented.mode in ("RGBA", "LA") or (
        oriented.mode == "P" and "transparency" in oriented.info
    ):
        rgba = oriented.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.split()[-1])
        return background
    if oriented.mode != "RGB":
        return oriented.convert("RGB")
    return oriented.copy()


def _image_to_pdf_bytes_via_pillow(image_path: Path) -> bytes:
    """Decode formats PyMuPDF cannot open (e.g. WebP), keeping every frame."""
    import io

    from PIL import Image

    frames = []
    with Image.open(image_path) as im:
        for index in range(getattr(im, "n_frames", 1) or 1):
            im.seek(index)
            frames.append(_pillow_frame_to_rgb(im))

    buf = io.BytesIO()
    if len(frames) == 1:
        frames[0].save(buf, format="PDF")
    else:
        frames[0].save(buf, format="PDF", save_all=True, append_images=frames[1:])
    return buf.getvalue()


def image_file_to_pdf_bytes(image_path: Path) -> bytes:
    """Return PDF bytes for an invoice image; WebP is decoded with Pillow."""
    import fitz

    try:
        src = fitz.open(str(image_path))
    except Exception:
        return _image_to_pdf_bytes_via_pillow(image_path)

    try:
        if src.is_pdf:
            return src.tobytes()
        return src.convert_to_pdf()
    finally:
        src.close()


def image_to_pdf(image_path: Path, output_dir: Optional[Path] = None) -> Path:
    """Convert an allowed invoice image into a single-page PDF."""
    if output_dir is None:
        output_dir = image_path.parent
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / f"{image_path.stem}.pdf"
    output_path.write_bytes(image_file_to_pdf_bytes(image_path))

    if not output_path.exists() or output_path.stat().st_size == 0:
        raise RuntimeError(f"Image to PDF conversion produced no output: {image_path.name}")
    logger.info(f"图片转 PDF 成功: {image_path.name}")
    return output_path


OFD_NS = "{http://www.ofdspec.org/2016}"


def _ofd_text_positions(root: ET.Element) -> list[tuple[float, float, str]]:
    positions = []
    for obj in root.iter(OFD_NS + "TextObject"):
        boundary = obj.get("Boundary", "").split()
        if len(boundary) != 4:
            continue
        try:
            x, y = map(float, boundary[:2])
        except ValueError:
            continue
        text = "".join(code.text or "" for code in obj.findall(OFD_NS + "TextCode")).strip()
        if text:
            positions.append((x, y, text))
    return positions


def _ofd_party_lines(pages: dict, templates: dict) -> list[str]:
    # 只在单页、模板归属明确时按左右列关联，其他版式保留原文本提取。
    if len(pages) != 1:
        return []
    page_path, page = next(iter(pages.items()))
    doc_prefix = page_path.rsplit("Pages/", 1)[0]
    document_templates = [root for path, root in templates.items()
                          if path.rsplit("Tpls/", 1)[0] == doc_prefix]
    if len(document_templates) > 1:
        return []
    values = _ofd_text_positions(page)
    labels = {(x, y) for root in [page, *document_templates]
              for x, y, text in _ofd_text_positions(root) if text in ("名称：", "名称:")}
    if len(labels) != 2:
        return []
    left, right = sorted(labels)
    if right[0] <= left[0] or abs(left[1] - right[1]) >= 3:
        return []

    lines = []
    for role, (x, y), limit in (("购买方", left, right[0]), ("销售方", right, float("inf"))):
        matches = [(vx, abs(vy - y), value) for vx, vy, value in values
                   if x < vx < limit and abs(vy - y) < 3 and len(value) >= 2
                   and re.search(r"[一-鿿]", value) and not value.endswith(("：", ":"))]
        if matches:
            lines.append(f"{role}名称：{min(matches)[2]}")
    return lines if len(lines) == 2 else []


def ofd_extract_text(ofd_path: str | Path) -> str:
    """从 OFD XML 读取文本，并用模板坐标还原左右购销方。"""
    texts = []
    pages = {}
    templates = {}
    try:
        with zipfile.ZipFile(ofd_path) as archive:
            for name in archive.namelist():
                if not name.endswith(".xml"):
                    continue
                try:
                    root = ET.fromstring(archive.read(name))
                except ET.ParseError:
                    continue
                if re.search(r"(?:^|/)Pages/[^/]+/Content\.xml$", name):
                    pages[name] = root
                elif re.search(r"(?:^|/)Tpls/[^/]+/Content\.xml$", name):
                    templates[name] = root
                for el in root.iter():
                    tag = el.tag.rsplit("}", 1)[-1].lower()
                    if tag in ("textcode", "text"):
                        text = (el.text or "").strip()
                        if text:
                            texts.append(text)
                    else:
                        for attr in ("Text", "Content"):
                            value = (el.get(attr) or "").strip()
                            if re.search(r"[一-鿿]", value) or re.fullmatch(r"\d{12,20}", value):
                                texts.append(value)
    except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
        logger.warning("OFD 读取失败: %s", exc)
        return ""

    return "\n".join(_ofd_party_lines(pages, templates) + texts)


def make_safe_filename(text: str, max_len: int = 50) -> str:
    """将任意文本转换为安全的文件名"""
    # 移除非字母数字字符，保留中文
    text = re.sub(r'[^\w\u4e00-\u9fff\s-]', '', text)
    # 替换空格为下划线
    text = text.replace(' ', '_')
    # 截断长度
    return text[:max_len]


def build_archive_path(base_dir: Path, invoice: Dict) -> Path:
    """
    根据发票字段构建归档路径
    
    路径格式: {base_dir}/{year}/{month}/{date}_{amount}_{seller}_{inv_no}.pdf
    """
    date = invoice.get("date") or "0000-00-00"
    year = date[:4] if len(date) >= 4 else "0000"
    month = date[5:7] if len(date) >= 7 else "00"

    # 修复: 确保 amount 是数字类型
    amount_raw = invoice.get("amount_with_tax") or 0
    try:
        amount = float(amount_raw)
    except (ValueError, TypeError):
        amount = 0.0
    
    seller = make_safe_filename(invoice.get("seller") or "未知销售方")
    inv_no = invoice.get("invoice_number") or ""
    inv_no_short = inv_no[-6:] if len(inv_no) >= 6 else inv_no

    filename = f"{date}_{amount:.2f}_{seller}_{inv_no_short}.pdf"
    return base_dir / year / month / filename


def archive_invoice(src_path: Path, dest_path: Path, move: bool = True) -> Path:
    """将发票文件归档到目标路径"""
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    # 如果目标已存在，加序号
    if dest_path.exists():
        stem = dest_path.stem
        suffix = dest_path.suffix
        for i in range(1, 100):
            new_dest = dest_path.parent / f"{stem}_{i:02d}{suffix}"
            if not new_dest.exists():
                dest_path = new_dest
                break

    if move:
        shutil.move(str(src_path), str(dest_path))
    else:
        shutil.copy2(str(src_path), str(dest_path))

    return dest_path
