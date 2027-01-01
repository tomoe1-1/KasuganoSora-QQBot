"""文档/表格分析 + Excel (.xlsx) 制表 + PowerPoint (.pptx) 生成引擎。

支持能力：
- 分析读取：.xlsx / .xlsm / .csv / .tsv / .docx / .pdf / .pptx / .txt / .md / .json
- 表格制作：生成带样式表头、斑马纹、自适应列宽、冻结窗格、筛选与原生 SUM 公式的 .xlsx
- PPT 制作：生成 16:9 宽屏多版式（封面、要点、双栏对比、指标卡片、原生表格、结尾页）的 .pptx
"""

from __future__ import annotations

import csv
import itertools
import json
import re
import statistics
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import bot_config

ROOT = Path(__file__).resolve().parent.parent
LOGS_DIR = ROOT / "logs"
FILES_DIR = LOGS_DIR / "files"
GENERATED_DIR = LOGS_DIR / "generated"

SUPPORTED_ANALYZE_EXTS = {
    ".xlsx", ".xlsm", ".csv", ".tsv", ".docx", ".pdf", ".pptx", ".txt", ".md", ".json", ".log", ".yml", ".yaml",
}


def _safe_filename(name: str, default_stem: str, required_ext: str) -> str:
    raw = Path(str(name or "").strip()).name
    stem = Path(raw).stem if raw else ""
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", stem).strip(" ._")
    if not stem:
        stem = default_stem
    stem = stem[:50]
    ext = required_ext if required_ext.startswith(".") else f".{required_ext}"
    return f"{stem}{ext}"


def _read_text_auto(path: Path, max_bytes: int = 2 * 1024 * 1024) -> str:
    with path.open("rb") as fh:
        raw = fh.read(max_bytes + 4)
    if len(raw) > max_bytes:
        raw = raw[:max_bytes]
        # 截断若恰好落在 UTF-8 多字节字符中间，裁掉尾部残缺续字节避免误退化到 GB18030/UTF-16 乱码
        while raw and (raw[-1] & 0xC0) == 0x80:
            raw = raw[:-1]
        if raw and (raw[-1] & 0x80):
            raw = raw[:-1]
    for enc in ("utf-8-sig", "utf-8", "gb18030", "utf-16"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", errors="replace")


def _try_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace(",", "").replace("￥", "").replace("$", "")
    if not s:
        return None
    if s.endswith("%"):
        try:
            return float(s[:-1])
        except ValueError:
            return None
    try:
        return float(s)
    except ValueError:
        return None


def _summarize_table_rows(sheet_name: str, rows: list[list[Any]], *, preview_rows: int = 20) -> str:
    # 过滤全空行
    clean_rows = [
        [("" if c is None else str(c).strip()) for c in r]
        for r in rows
        if any(c is not None and str(c).strip() != "" for c in r)
    ]
    if not clean_rows:
        return f"【工作表：{sheet_name}】空表（0 行数据）"

    # 若首行仅为单格大标题横幅（仅第1列非空且第2行有多个表头列），自动将第2行识别为表头
    if (
        len(clean_rows) >= 2
        and sum(1 for c in clean_rows[0] if c) == 1
        and sum(1 for c in clean_rows[1] if c) >= 2
    ):
        clean_rows = clean_rows[1:]

    headers = clean_rows[0]
    data_rows = clean_rows[1:]
    ncols = max(len(r) for r in clean_rows)
    headers = headers + [f"列{i + 1}" for i in range(len(headers), ncols)]

    # 排除末行已有的「合计/总计/小计/Total」行，避免统计分析时重复累加
    _summary_labels = {"合计", "总计", "小计", "汇总", "total", "sum", "subtotal"}
    excluded_summary = False
    stats_rows = list(data_rows)
    while stats_rows and stats_rows[-1] and str(stats_rows[-1][0] or "").strip().lower() in _summary_labels:
        stats_rows.pop()
        excluded_summary = True

    lines = [
        f"【工作表：{sheet_name}】共 {len(stats_rows)} 行有效数据 × {ncols} 列"
        + ("（已识别并排除末行汇总行防重复统计）" if excluded_summary else ""),
        f"表头：{' | '.join(h or f'列{i+1}' for i, h in enumerate(headers))}",
    ]

    # 自动计算各列统计摘要（数值列算合计/均值/最小/最大；分类列列举高频值）
    stat_lines: list[str] = []
    if stats_rows:
        for col_idx in range(min(ncols, 20)):
            col_name = headers[col_idx] or f"列{col_idx + 1}"
            vals = [r[col_idx] for r in stats_rows if col_idx < len(r) and r[col_idx] != ""]
            if not vals:
                continue
            nums = [x for x in (_try_float(v) for v in vals) if x is not None]
            if len(nums) >= max(2, int(len(vals) * 0.7)):
                total = sum(nums)
                avg = statistics.mean(nums)
                mn, mx = min(nums), max(nums)
                stat_lines.append(
                    f"  • {col_name}（数值 {len(nums)} 条）：合计={total:,.2f}，均值={avg:,.2f}，最小={mn:,.2f}，最大={mx:,.2f}"
                )
            else:
                uniq = len(set(vals))
                if 1 <= uniq <= 12:
                    top = Counter(vals).most_common(4)
                    top_s = "、".join(f"{k}({c})" for k, c in top)
                    stat_lines.append(f"  • {col_name}（非空 {len(vals)} 条，{uniq} 种取值）：{top_s}")
    if stat_lines:
        lines.append("列统计摘要：")
        lines.extend(stat_lines[:12])

    # 数据预览（Markdown 风格，最多前 preview_rows 行）
    lines.append(f"数据样本（前 {min(len(data_rows), preview_rows)} 行）：")
    for idx, r in enumerate(data_rows[:preview_rows], 1):
        padded = (r + [""] * ncols)[: min(ncols, 12)]
        row_s = " | ".join(c.replace("\n", " ")[:40] for c in padded)
        lines.append(f"  {idx}. {row_s}")
    if len(data_rows) > preview_rows:
        lines.append(f"  ...（后略 {len(data_rows) - preview_rows} 行）")
    return "\n".join(lines)


def analyze_file(path: Path, *, max_chars: int = 5200) -> str:
    """解析文档或表格文件，返回结构化统计摘要与核心正文。"""
    if not path.exists() or not path.is_file():
        return f"文件不存在：{path}"
    ext = path.suffix.lower()
    size_kb = path.stat().st_size / 1024.0
    head = f"【文件分析】{path.name}（{size_kb:.1f} KB）\n"

    try:
        if ext in (".xlsx", ".xlsm"):
            import openpyxl

            wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
            try:
                parts = [f"共 {len(wb.sheetnames)} 个工作表：{', '.join(wb.sheetnames)}"]
                for sname in wb.sheetnames[:6]:
                    ws = wb[sname]
                    rows: list[list[Any]] = []
                    for r_idx, row in enumerate(ws.iter_rows(max_col=50, values_only=True)):
                        if r_idx >= 2000:
                            break
                        rows.append(list(row))
                    parts.append(_summarize_table_rows(sname, rows))
                return (head + "\n\n".join(parts))[:max_chars]
            finally:
                wb.close()

        if ext in (".csv", ".tsv"):
            txt = _read_text_auto(path)
            delim = "\t" if ext == ".tsv" else ","
            rows = [r[:50] for r in itertools.islice(csv.reader(txt.splitlines(), delimiter=delim), 2000)]
            return (head + _summarize_table_rows(path.name, rows))[:max_chars]

        if ext == ".docx":
            import docx

            doc = docx.Document(str(path))
            parts: list[str] = []
            paras = [p.text.strip() for p in doc.paragraphs if p.text and p.text.strip()]
            if paras:
                parts.append("【正文段落】\n" + "\n".join(paras[:120]))
            if doc.tables:
                parts.append(f"【内嵌表格】共 {len(doc.tables)} 个")
                for t_idx, tbl in enumerate(doc.tables[:5], 1):
                    t_rows = [[cell.text.strip().replace("\n", " ") for cell in row.cells] for row in tbl.rows]
                    parts.append(_summarize_table_rows(f"表格{t_idx}", t_rows, preview_rows=12))
            if not parts:
                return head + "文档中未提取到文字内容。"
            return (head + "\n\n".join(parts))[:max_chars]

        if ext == ".pdf":
            from pypdf import PdfReader

            reader = PdfReader(str(path))
            total_pages = len(reader.pages)
            parts = [f"共 {total_pages} 页"]
            acc = 0
            for idx, page in enumerate(reader.pages[:25], 1):
                txt = (page.extract_text() or "").strip()
                if not txt:
                    continue
                parts.append(f"--- 第 {idx} 页 ---\n{txt}")
                acc += len(txt)
                if acc >= max_chars:
                    break
            if len(parts) == 1:
                parts.append("未提取到文本（可能是纯图片扫描版 PDF）。")
            return (head + "\n\n".join(parts))[:max_chars]

        if ext == ".pptx":
            from pptx import Presentation

            prs = Presentation(str(path))
            parts = [f"共 {len(prs.slides)} 页幻灯片"]
            for idx, slide in enumerate(list(prs.slides)[:30], 1):
                s_lines: list[str] = []
                for shape in slide.shapes:
                    if shape.has_text_frame:
                        t = shape.text_frame.text.strip()
                        if t:
                            s_lines.append(t)
                    if shape.has_table:
                        t_rows = [[c.text.strip() for c in r.cells] for r in shape.table.rows]
                        s_lines.append(_summarize_table_rows(f"第{idx}页表格", t_rows, preview_rows=8))
                if s_lines:
                    parts.append(f"--- 第 {idx} 页 ---\n" + "\n".join(s_lines))
            return (head + "\n\n".join(parts))[:max_chars]

        if ext in (".txt", ".md", ".log", ".yml", ".yaml", ".json"):
            txt = _read_text_auto(path)
            if ext == ".json":
                try:
                    obj = json.loads(txt)
                    if isinstance(obj, list) and obj and isinstance(obj[0], dict):
                        keys = list(obj[0].keys())
                        rows = [keys] + [[row.get(k, "") for k in keys] for row in obj[:500] if isinstance(row, dict)]
                        return (head + _summarize_table_rows(path.name, rows))[:max_chars]
                    txt = json.dumps(obj, ensure_ascii=False, indent=2)
                except Exception:
                    pass
            return (head + txt.strip())[:max_chars]

        if ext == ".xls":
            return f"{head}暂不支持旧版二进制 .xls 格式，请另存为 .xlsx 或 .csv 后再发给我分析哦。"
        return f"{head}暂不支持直接解析 {ext or '未知'} 格式文件（支持 xlsx/csv/docx/pdf/pptx/txt/md/json）。"
    except Exception as exc:
        return f"{head}解析失败：{exc}"


def _display_width(text: str) -> float:
    w = 0.0
    for ch in str(text or ""):
        w += 2.1 if ord(ch) > 127 else 1.05
    return w


def _sanitize_excel_text(val: Any) -> str:
    raw_s = str(val or "")
    s = raw_s.strip()
    if not s:
        return ""
    if raw_s[0] in ("=", "+", "-", "@", "\t", "\r", "\n") or s[0] in ("=", "+", "-", "@"):
        return "'" + s
    return s


def _coerce_excel_cell(val: Any) -> Any:
    if val is None or isinstance(val, (int, float, bool)):
        return val
    raw_s = str(val)
    s = raw_s.strip()
    if not s:
        return ""
    # 避免把长 QQ 号/身份证/手机号/前导零编号误转成科学计数法数字
    if re.fullmatch(r"0\d+", s) or (re.fullmatch(r"\d+", s) and len(s) >= 11):
        return s
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if re.fullmatch(r"-?\d+\.\d+", s):
        return float(s)
    # 防止外部文本触发 Excel 公式注入（如 =CMD / +CMD / -2+3 / @SUM / 制表符换行前缀）
    if raw_s[0] in ("=", "+", "-", "@", "\t", "\r", "\n") or s[0] in ("=", "+", "-", "@"):
        return "'" + s
    return s


def create_excel_workbook(
    *,
    filename: str = "数据表格.xlsx",
    title: str = "",
    headers: list[str] | None = None,
    rows: list[list[Any]] | None = None,
    sheets: list[dict[str, Any]] | None = None,
    add_summary: bool = False,
    out_dir: Path | None = None,
) -> tuple[Path, str]:
    """生成带排版样式、自适应列宽、冻结首行与可选自动汇总公式的 Excel (.xlsx) 文件。"""
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    sheet_specs: list[dict[str, Any]] = []
    if isinstance(sheets, list) and sheets:
        for idx, sh in enumerate(sheets, 1):
            if not isinstance(sh, dict):
                continue
            sheet_specs.append(
                {
                    "name": str(sh.get("name") or f"Sheet{idx}")[:28],
                    "title": str(sh.get("title") or (title if idx == 1 else "")).strip(),
                    "headers": [str(h) for h in (sh.get("headers") or [])],
                    "rows": list(sh.get("rows") or []),
                    "add_summary": bool(sh.get("add_summary", add_summary)),
                }
            )
    elif headers or rows:
        sheet_specs.append(
            {
                "name": "数据表",
                "title": str(title or "").strip(),
                "headers": [str(h) for h in (headers or [])],
                "rows": list(rows or []),
                "add_summary": bool(add_summary),
            }
        )
    if not sheet_specs:
        raise ValueError("制作表格需要提供 headers/rows 或 sheets 数据。")

    wb = openpyxl.Workbook()
    # 移除默认空表，按规格重建
    wb.remove(wb.active)

    font_title = Font(name="Microsoft YaHei", size=14, bold=True, color="FFFFFF")
    font_head = Font(name="Microsoft YaHei", size=11, bold=True, color="FFFFFF")
    font_body = Font(name="Microsoft YaHei", size=10, color="1E293B")
    font_sum = Font(name="Microsoft YaHei", size=10, bold=True, color="0F172A")

    fill_title = PatternFill("solid", fgColor="1E3A5F")
    fill_head = PatternFill("solid", fgColor="2B5B84")
    fill_zebra = PatternFill("solid", fgColor="F4F7FB")
    fill_white = PatternFill("solid", fgColor="FFFFFF")
    fill_sum = PatternFill("solid", fgColor="E2ECF8")

    thin = Side(style="thin", color="D4DCE8")
    med_top = Side(style="medium", color="2B5B84")
    border_cell = Border(left=thin, right=thin, top=thin, bottom=thin)
    border_sum = Border(left=thin, right=thin, top=med_top, bottom=med_top)

    summary_parts: list[str] = []
    used_names_lower: set[str] = set()

    for idx, spec in enumerate(sheet_specs, 1):
        sname = re.sub(r"[:\\/?*\[\]]+", "_", spec["name"]).strip() or f"Sheet{idx}"
        base_sn = sname[:28]
        sname = base_sn
        suffix = 2
        while sname.lower() in used_names_lower:
            sname = f"{base_sn[:24]}_{suffix}"
            suffix += 1
        used_names_lower.add(sname.lower())

        ws = wb.create_sheet(title=sname)
        ws.views.sheetView[0].showGridLines = True

        hdrs = spec["headers"]
        data_rows = [list(r) if isinstance(r, (list, tuple)) else [r] for r in spec["rows"]][:1000]
        ncols = max([len(hdrs)] + [len(r) for r in data_rows] + [1])
        if not hdrs:
            hdrs = [f"列{i + 1}" for i in range(ncols)]
        elif len(hdrs) < ncols:
            hdrs = hdrs + [f"列{i + 1}" for i in range(len(hdrs), ncols)]

        cur_row = 1
        if spec["title"]:
            ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=ncols)
            c = ws.cell(row=1, column=1, value=_sanitize_excel_text(spec["title"]))
            c.font = font_title
            c.fill = fill_title
            c.alignment = Alignment(horizontal="center", vertical="center")
            ws.row_dimensions[1].height = 30
            cur_row = 2

        header_row = cur_row
        for c_idx, h_val in enumerate(hdrs, 1):
            cell = ws.cell(row=header_row, column=c_idx, value=_sanitize_excel_text(h_val))
            cell.font = font_head
            cell.fill = fill_head
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = border_cell
        ws.row_dimensions[header_row].height = 24
        cur_row = header_row + 1

        data_start_row = cur_row
        numeric_cols: dict[int, int] = {}
        for r_offset, row_vals in enumerate(data_rows):
            fill = fill_zebra if r_offset % 2 == 1 else fill_white
            padded = row_vals + [""] * (ncols - len(row_vals))
            for c_idx, raw_v in enumerate(padded[:ncols], 1):
                val = _coerce_excel_cell(raw_v)
                cell = ws.cell(row=cur_row, column=c_idx, value=val)
                cell.font = font_body
                cell.fill = fill
                cell.border = border_cell
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    numeric_cols[c_idx] = numeric_cols.get(c_idx, 0) + 1
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                    cell.number_format = "#,##0" if isinstance(val, int) else "#,##0.00"
                else:
                    cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
            ws.row_dimensions[cur_row].height = 21
            cur_row += 1
        data_end_row = cur_row - 1

        # 可选合计行（使用原生 Excel SUM 公式）
        if spec["add_summary"] and data_rows and numeric_cols:
            for c_idx in range(1, ncols + 1):
                cell = ws.cell(row=cur_row, column=c_idx)
                cell.font = font_sum
                cell.fill = fill_sum
                cell.border = border_sum
                if c_idx == 1:
                    cell.value = "合计"
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                elif numeric_cols.get(c_idx, 0) >= max(1, int(len(data_rows) * 0.6)):
                    col_let = get_column_letter(c_idx)
                    cell.value = f"=SUM({col_let}{data_start_row}:{col_let}{data_end_row})"
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                    cell.number_format = "#,##0.00"
            ws.row_dimensions[cur_row].height = 23

        # 冻结表头与自动筛选
        ws.freeze_panes = ws.cell(row=header_row + 1, column=1)
        if data_rows:
            last_col = get_column_letter(ncols)
            ws.auto_filter.ref = f"A{header_row}:{last_col}{data_end_row}"

        # 中文自适应列宽
        for c_idx in range(1, ncols + 1):
            max_w = _display_width(hdrs[c_idx - 1]) + 4.0
            for r_vals in data_rows[:200]:
                if c_idx - 1 < len(r_vals):
                    cell_txt = str(r_vals[c_idx - 1] or "")
                    longest_line = max((_display_width(ln) for ln in cell_txt.splitlines()), default=0.0)
                    max_w = max(max_w, longest_line + 3.0)
            ws.column_dimensions[get_column_letter(c_idx)].width = max(10.0, min(44.0, max_w))

        summary_parts.append(f"「{sname}」({len(data_rows)}行×{ncols}列)")

    target_dir = out_dir or GENERATED_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    safe_name = _safe_filename(filename, "表格导出", ".xlsx")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = target_dir / f"{Path(safe_name).stem}_{stamp}.xlsx"
    if out_path.exists():
        out_path = target_dir / f"{Path(safe_name).stem}_{stamp}_{int((time.time() % 1) * 1000):03d}.xlsx"
    wb.save(out_path)
    return out_path, f"已生成 Excel 表格 {out_path.name}（包含 {', '.join(summary_parts)}）。"


_PPT_THEMES: dict[str, dict[str, tuple[int, int, int]]] = {
    "sora_sky": {
        "bg": (247, 250, 255),
        "cover_bg": (28, 46, 74),
        "primary": (44, 82, 130),
        "accent": (91, 141, 239),
        "card_bg": (255, 255, 255),
        "card_border": (214, 226, 245),
        "text": (30, 41, 59),
        "muted": (100, 116, 139),
        "cover_text": (255, 255, 255),
        "cover_sub": (203, 218, 245),
    },
    "business_blue": {
        "bg": (250, 251, 253),
        "cover_bg": (15, 39, 71),
        "primary": (20, 62, 115),
        "accent": (37, 99, 235),
        "card_bg": (255, 255, 255),
        "card_border": (209, 219, 234),
        "text": (15, 23, 42),
        "muted": (71, 85, 105),
        "cover_text": (255, 255, 255),
        "cover_sub": (191, 219, 254),
    },
    "dark_tech": {
        "bg": (15, 23, 42),
        "cover_bg": (10, 15, 30),
        "primary": (56, 189, 248),
        "accent": (99, 102, 241),
        "card_bg": (30, 41, 59),
        "card_border": (51, 65, 85),
        "text": (241, 245, 249),
        "muted": (148, 163, 184),
        "cover_text": (248, 250, 252),
        "cover_sub": (148, 163, 184),
    },
    "warm_cream": {
        "bg": (253, 250, 245),
        "cover_bg": (68, 49, 41),
        "primary": (146, 64, 14),
        "accent": (217, 119, 6),
        "card_bg": (255, 255, 255),
        "card_border": (235, 223, 206),
        "text": (41, 37, 36),
        "muted": (120, 113, 108),
        "cover_text": (255, 251, 245),
        "cover_sub": (231, 214, 196),
    },
}


def create_pptx_presentation(
    *,
    filename: str = "演示文稿.pptx",
    title: str,
    subtitle: str = "",
    slides: list[dict[str, Any]],
    theme: str = "sora_sky",
    ending_text: str = "感谢观看",
    out_dir: Path | None = None,
) -> tuple[Path, str]:
    """生成 16:9 现代配色排版的高质量 PowerPoint (.pptx) 演示文稿。"""
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.enum.text import PP_ALIGN
    from pptx.util import Inches, Pt

    deck_title = str(title or "").strip() or "主题汇报"
    slide_list = [s for s in (slides or []) if isinstance(s, dict)][:20]
    if not slide_list:
        raise ValueError("制作 PPT 至少需要提供 1 页 slides 内容。")

    pal = _PPT_THEMES.get(str(theme or "sora_sky").strip().lower(), _PPT_THEMES["sora_sky"])
    rgb = lambda k: RGBColor(*pal[k])

    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank = prs.slide_layouts[6]
    font_name = "Microsoft YaHei"

    def _set_bg(slide: Any, color_key: str) -> None:
        bg = slide.background
        fill = bg.fill
        fill.solid()
        fill.fore_color.rgb = rgb(color_key)

    def _add_textbox(
        slide: Any,
        left: float,
        top: float,
        width: float,
        height: float,
        text: str,
        *,
        size: int = 16,
        bold: bool = False,
        color_key: str = "text",
        align: Any = PP_ALIGN.LEFT,
    ) -> Any:
        box = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(width), Inches(height))
        tf = box.text_frame
        tf.word_wrap = True
        tf.margin_left = tf.margin_right = Inches(0.05)
        tf.margin_top = tf.margin_bottom = Inches(0.04)
        p = tf.paragraphs[0]
        p.alignment = align
        run = p.add_run()
        run.text = str(text or "")
        run.font.name = font_name
        run.font.size = Pt(size)
        run.font.bold = bold
        run.font.color.rgb = rgb(color_key)
        return box

    def _add_bullets(
        slide: Any,
        left: float,
        top: float,
        width: float,
        height: float,
        bullets: list[str],
        *,
        size: int = 17,
        color_key: str = "text",
    ) -> None:
        clean_b = [str(x or "").strip() for x in bullets[:10] if str(x or "").strip()]
        total_chars = sum(len(x) for x in clean_b)
        adj_size = size
        if len(clean_b) >= 7 or total_chars >= 280:
            adj_size = max(12, size - 3)
        elif len(clean_b) >= 5 or total_chars >= 180:
            adj_size = max(13, size - 2)
        box = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(width), Inches(height))
        tf = box.text_frame
        tf.word_wrap = True
        for i, txt in enumerate(clean_b):
            p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
            p.space_after = Pt(8 if adj_size <= 14 else 12)
            p.line_spacing = 1.2
            run_dot = p.add_run()
            run_dot.text = "▪  "
            run_dot.font.name = font_name
            run_dot.font.size = Pt(adj_size)
            run_dot.font.bold = True
            run_dot.font.color.rgb = rgb("accent")
            run = p.add_run()
            run.text = txt
            run.font.name = font_name
            run.font.size = Pt(adj_size)
            run.font.color.rgb = rgb(color_key)

    # 1. 封面页
    cover = prs.slides.add_slide(blank)
    _set_bg(cover, "cover_bg")
    bar = cover.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0.9), Inches(2.15), Inches(0.14), Inches(2.5))
    bar.fill.solid()
    bar.fill.fore_color.rgb = rgb("accent")
    bar.line.fill.background()

    _add_textbox(cover, 1.3, 2.15, 10.8, 1.4, deck_title, size=38, bold=True, color_key="cover_text")
    sub_txt = str(subtitle or "").strip() or f"{bot_config.full_name()}协助整理 · {datetime.now().strftime('%Y-%m-%d')}"
    _add_textbox(cover, 1.3, 3.65, 10.5, 0.8, sub_txt, size=18, color_key="cover_sub")
    _add_textbox(cover, 1.3, 6.65, 6.0, 0.4, datetime.now().strftime("%Y 年 %m 月 %d 日"), size=12, color_key="cover_sub")

    # 2. 内容页
    total_pages = len(slide_list) + 2
    for idx, spec in enumerate(slide_list, 1):
        sl = prs.slides.add_slide(blank)
        _set_bg(sl, "bg")

        # 顶部细装饰条与标题区
        top_bar = sl.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0), Inches(0), Inches(13.333), Inches(0.12))
        top_bar.fill.solid()
        top_bar.fill.fore_color.rgb = rgb("accent")
        top_bar.line.fill.background()

        s_title = str(spec.get("title") or f"第 {idx} 部分").strip()
        s_sub = str(spec.get("subtitle") or "").strip()
        _add_textbox(sl, 0.75, 0.42, 11.8, 0.65, s_title, size=26, bold=True, color_key="primary")
        if s_sub:
            _add_textbox(sl, 0.75, 1.06, 11.8, 0.38, s_sub, size=13, color_key="muted")

        div = sl.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0.75), Inches(1.48), Inches(11.83), Inches(0.02))
        div.fill.solid()
        div.fill.fore_color.rgb = rgb("card_border")
        div.line.fill.background()

        layout = str(spec.get("layout") or "bullets").strip().lower()
        bullets = [str(b).strip() for b in (spec.get("bullets") or []) if str(b).strip()]
        right_bullets = [str(b).strip() for b in (spec.get("right_bullets") or []) if str(b).strip()]
        metrics = [m for m in (spec.get("metrics") or []) if isinstance(m, dict)]
        tbl_headers = [str(h) for h in (spec.get("table_headers") or [])]
        tbl_rows = [list(r) for r in (spec.get("table_rows") or []) if isinstance(r, (list, tuple))]

        if (layout == "table" or (tbl_headers and tbl_rows)) and tbl_headers:
            ncols = len(tbl_headers)
            max_rows = 7 if bullets else 9
            nrows = min(len(tbl_rows), max_rows) + 1
            tbl_h = min(3.75 if bullets else 4.7, 0.50 * nrows)
            t_shape = sl.shapes.add_table(nrows, ncols, Inches(0.75), Inches(1.8), Inches(11.83), Inches(tbl_h))
            table = t_shape.table
            for c_i, h_val in enumerate(tbl_headers):
                cell = table.cell(0, c_i)
                cell.fill.solid()
                cell.fill.fore_color.rgb = rgb("primary")
                p = cell.text_frame.paragraphs[0]
                p.alignment = PP_ALIGN.CENTER
                r = p.add_run()
                r.text = h_val
                r.font.name = font_name
                r.font.size = Pt(13)
                r.font.bold = True
                r.font.color.rgb = rgb("cover_text")
            for r_i, row_vals in enumerate(tbl_rows[: nrows - 1], 1):
                for c_i in range(ncols):
                    cell = table.cell(r_i, c_i)
                    cell.fill.solid()
                    cell.fill.fore_color.rgb = rgb("card_bg") if r_i % 2 == 1 else rgb("bg")
                    p = cell.text_frame.paragraphs[0]
                    r = p.add_run()
                    r.text = str(row_vals[c_i]) if c_i < len(row_vals) else ""
                    r.font.name = font_name
                    r.font.size = Pt(12)
                    r.font.color.rgb = rgb("text")
            if bullets:
                bullet_top = min(5.95, 1.8 + tbl_h + 0.22)
                _add_bullets(sl, 0.75, bullet_top, 11.83, max(0.85, 6.95 - bullet_top), bullets[:2], size=13, color_key="muted")

        elif (layout == "metrics" or metrics) and metrics:
            cnt = min(len(metrics), 4)
            gap = 0.28
            card_w = (11.83 - gap * (cnt - 1)) / cnt
            for m_i, m in enumerate(metrics[:cnt]):
                cx = 0.75 + m_i * (card_w + gap)
                card = sl.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(cx), Inches(1.9), Inches(card_w), Inches(2.2))
                card.fill.solid()
                card.fill.fore_color.rgb = rgb("card_bg")
                card.line.color.rgb = rgb("card_border")
                _add_textbox(sl, cx + 0.2, 2.08, card_w - 0.4, 0.4, str(m.get("label") or ""), size=14, color_key="muted")
                _add_textbox(sl, cx + 0.2, 2.55, card_w - 0.4, 0.75, str(m.get("value") or ""), size=28, bold=True, color_key="primary")
                if m.get("note"):
                    _add_textbox(sl, cx + 0.2, 3.45, card_w - 0.4, 0.5, str(m.get("note") or ""), size=12, color_key="muted")
            if bullets:
                _add_bullets(sl, 0.75, 4.45, 11.83, 2.3, bullets[:4], size=15)

        elif layout == "two_column" or right_bullets:
            col_w = 5.72
            if right_bullets:
                left_items, right_items = bullets, right_bullets
            elif len(bullets) >= 2:
                mid = (len(bullets) + 1) // 2
                left_items, right_items = bullets[:mid], bullets[mid:]
            else:
                left_items, right_items = bullets, []
            for lx, c_title, c_items in (
                (0.75, str(spec.get("left_title") or "核心要点"), left_items),
                (6.85, str(spec.get("right_title") or "补充说明"), right_items or ["（暂无补充）"]),
            ):
                card = sl.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(lx), Inches(1.8), Inches(col_w), Inches(4.9))
                card.fill.solid()
                card.fill.fore_color.rgb = rgb("card_bg")
                card.line.color.rgb = rgb("card_border")
                _add_textbox(sl, lx + 0.28, 2.0, col_w - 0.56, 0.5, c_title, size=18, bold=True, color_key="primary")
                _add_bullets(sl, lx + 0.28, 2.6, col_w - 0.56, 3.9, c_items, size=15)
        else:
            card = sl.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(0.75), Inches(1.8), Inches(11.83), Inches(4.9))
            card.fill.solid()
            card.fill.fore_color.rgb = rgb("card_bg")
            card.line.color.rgb = rgb("card_border")
            _add_bullets(sl, 1.05, 2.08, 11.2, 4.4, bullets or ["（本页无额外要点）"], size=17)

        # 页脚与页码
        _add_textbox(sl, 0.75, 6.95, 8.0, 0.35, deck_title, size=10, color_key="muted")
        _add_textbox(sl, 11.0, 6.95, 1.58, 0.35, f"{idx + 1} / {total_pages}", size=10, color_key="muted", align=PP_ALIGN.RIGHT)

        notes = str(spec.get("notes") or "").strip()
        if notes:
            sl.notes_slide.notes_text_frame.text = notes

    # 3. 结尾页
    end_sl = prs.slides.add_slide(blank)
    _set_bg(end_sl, "cover_bg")
    _add_textbox(end_sl, 1.0, 2.8, 11.33, 1.1, str(ending_text or "感谢观看"), size=40, bold=True, color_key="cover_text", align=PP_ALIGN.CENTER)
    _add_textbox(end_sl, 1.0, 4.1, 11.33, 0.6, deck_title, size=16, color_key="cover_sub", align=PP_ALIGN.CENTER)

    target_dir = out_dir or GENERATED_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    safe_name = _safe_filename(filename, deck_title or "演示文稿", ".pptx")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = target_dir / f"{Path(safe_name).stem}_{stamp}.pptx"
    if out_path.exists():
        out_path = target_dir / f"{Path(safe_name).stem}_{stamp}_{int((time.time() % 1) * 1000):03d}.pptx"
    prs.save(out_path)
    return out_path, f"已生成 PPT 演示文稿 {out_path.name}（共 {total_pages} 页，含封面、{len(slide_list)} 页内容与结尾页）。"
