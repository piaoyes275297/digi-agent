"""公文/材料导出：按党政机关公文常用版式生成 .docx（python-docx）。

版式约定（GB/T 9704 常用简化版，基层单位通用）：
- 页边距：上 3.7cm、下 3.5cm、左 2.8cm、右 2.6cm
- 标题：方正小标宋简体 二号（22pt）居中；没有该字体时用宋体加粗替代显示
- 正文：仿宋_GB2312 三号（16pt），行距固定值 28pt，首行缩进 2 字符
- 一级标题「一、」黑体三号；二级「（一）」楷体_GB2312 三号；三级「1.」仿宋加粗
- 落款右对齐（空两行后）
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from .logs import data_dir

OUT_DIR = data_dir() / "outputs"

BODY_FONT = "仿宋_GB2312"
BODY_FALLBACK = "仿宋"
H1_FONT = "黑体"
H2_FONT = "楷体_GB2312"
TITLE_FONT = "方正小标宋简体"


def _set_font(run, name: str, size: float, bold: bool = False, fallback: str = "宋体"):
    run.font.name = fallback
    run.font.size = size
    r = run._element
    rPr = r.get_or_add_rPr()
    rFonts = rPr.find("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}rFonts")
    if rFonts is None:
        from docx.oxml.ns import qn
        rFonts = rPr.makeelement(qn("w:rFonts"), {})
        rPr.append(rFonts)
    from docx.oxml.ns import qn
    rFonts.set(qn("w:ascii"), name)
    rFonts.set(qn("w:hAnsi"), name)
    rFonts.set(qn("w:eastAsia"), name)
    run.bold = bold


def _add_para(doc, text: str, font=BODY_FONT, size=16, bold=False, align=None,
              indent=True, line=28, space_before=0, space_after=0, fallback="宋体"):
    from docx.shared import Pt
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING
    p = doc.add_paragraph()
    pf = p.paragraph_format
    pf.line_spacing_rule = WD_LINE_SPACING.EXACTLY
    pf.line_spacing = Pt(line)
    pf.space_before = Pt(space_before)
    pf.space_after = Pt(space_after)
    if indent:
        pf.first_line_indent = Pt(size * 2)
    if align is not None:
        p.alignment = align
    run = p.add_run(text)
    _set_font(run, font, Pt(size), bold, fallback=fallback)
    return p


def _strip_md(s: str) -> str:
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", s)
    s = re.sub(r"^#{1,6}\s*", "", s)
    return s.strip()


def _classify(line: str) -> str:
    t = _strip_md(line)
    if re.match(r"^[一二三四五六七八九十]+、", t):
        return "h1"
    if re.match(r"^（[一二三四五六七八九十]+）", t):
        return "h2"
    if re.match(r"^\d+[.、]", t):
        return "h3"
    if re.match(r"^[•·\-*]\s+", t):
        return "bullet"
    return "body"


def build_docx(title: str, body: str, out_path: Path, sign_unit: str = "", sign_date: str = "",
               with_sign: bool = True) -> Path:
    from docx import Document
    from docx.shared import Cm, Pt
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn

    doc = Document()
    sec = doc.sections[0]
    sec.top_margin = Cm(3.7)
    sec.bottom_margin = Cm(3.5)
    sec.left_margin = Cm(2.8)
    sec.right_margin = Cm(2.6)

    style = doc.styles["Normal"]
    style.font.name = BODY_FALLBACK
    style.element.rPr.rFonts.set(qn("w:eastAsia"), BODY_FALLBACK)
    style.font.size = Pt(16)

    # 标题
    for ln in [x.strip() for x in (title or "").split("\n") if x.strip()]:
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        pf = p.paragraph_format
        from docx.enum.text import WD_LINE_SPACING
        pf.line_spacing_rule = WD_LINE_SPACING.EXACTLY
        pf.line_spacing = Pt(33)
        pf.space_after = Pt(12)
        run = p.add_run(_strip_md(ln))
        _set_font(run, TITLE_FONT, Pt(22), False, fallback="宋体")
        run.bold = False

    # 正文
    raw_lines = (body or "").replace("\r\n", "\n").split("\n")
    for line in raw_lines:
        t = line.strip()
        if not t:
            continue
        if t.startswith("---"):
            continue
        if re.match(r"^(主送|送审|签发|抄送|印发)[:：]", t):
            continue
        kind = _classify(t)
        txt = _strip_md(t)
        if kind == "h1":
            _add_para(doc, txt, font=H1_FONT, size=16)
        elif kind == "h2":
            _add_para(doc, txt, font=H2_FONT, size=16)
        elif kind == "h3":
            _add_para(doc, txt, font=BODY_FONT, size=16, bold=True)
        elif kind == "bullet":
            txt = re.sub(r"^[•·\-*]\s+", "— ", txt)
            _add_para(doc, txt, font=BODY_FONT, size=16)
        else:
            _add_para(doc, txt, font=BODY_FONT, size=16)

    if with_sign:
        unit = sign_unit or "示例区教师发展中心"
        date = sign_date or datetime.now().strftime("%Y年%m月%d日").replace("年0", "年").replace("月0", "月")
        for _ in range(2):
            _add_para(doc, "", indent=False)
        _add_para(doc, unit, indent=False, align=WD_ALIGN_PARAGRAPH.RIGHT)
        _add_para(doc, date, indent=False, align=WD_ALIGN_PARAGRAPH.RIGHT)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(out_path))
    return out_path


def build_ledger_docx(entries: list[dict], out_path: Path, title: str) -> Path:
    from docx import Document
    from docx.shared import Cm, Pt
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn

    doc = Document()
    sec = doc.sections[0]
    sec.top_margin, sec.bottom_margin = Cm(2.5), Cm(2.5)
    sec.left_margin, sec.right_margin = Cm(2.2), Cm(2.2)
    st = doc.styles["Normal"]
    st.font.name = "宋体"
    st.element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")
    st.font.size = Pt(10.5)

    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = p.add_run(title)
    _set_font(r, "黑体", Pt(16), True)

    table = doc.add_table(rows=1, cols=5)
    table.style = "Table Grid"
    heads = ["序号", "日期", "工作内容", "类别", "责任人"]
    for i, h in enumerate(heads):
        cell = table.rows[0].cells[i]
        cell.text = h
        for para in cell.paragraphs:
            para.alignment = WD_ALIGN_PARAGRAPH.CENTER
            for run in para.runs:
                _set_font(run, "黑体", Pt(10.5), True)
    for i, e in enumerate(entries, 1):
        row = table.add_row().cells
        vals = [str(i), e.get("date", ""), e.get("content", ""), e.get("category", ""), e.get("owner", "")]
        for j, v in enumerate(vals):
            row[j].text = v
            for para in row[j].paragraphs:
                for run in para.runs:
                    _set_font(run, "宋体", Pt(10.5))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(out_path))
    return out_path


def unique_path(prefix: str, title: str) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r'[\\/:*?"<>|\s]+', "", (title or "材料"))[:40] or "材料"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return OUT_DIR / f"{stamp}_{prefix}_{safe}.docx"
