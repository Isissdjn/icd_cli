from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from fpdf import FPDF

# ── Palette noir & blanc ──────────────────────────────────────────────────────
_BLACK      = (0,   0,   0)
_WHITE      = (255, 255, 255)
_GRAY_DARK  = (60,  60,  60)
_GRAY_TEXT  = (110, 110, 110)
_GRAY_MED   = (180, 180, 180)
_GRAY_LIGHT = (245, 245, 245)

# ── Sanitizer Unicode → Latin-1 ───────────────────────────────────────────────
_UNICODE_MAP = {
    "—": "-",    "–": "-",
    "‘": "'", "’": "'",
    "“": '"', "”": '"',
    "…": "...",  "•": "*",
    "·": "-",    " ": " ",
    "→": "->",   "←": "<-",
    "✓": "[v]",  "✗": "[x]",
    "✔": "[v]",  "✘": "[x]",
}


def _safe(text: str) -> str:
    for ch, rep in _UNICODE_MAP.items():
        text = text.replace(ch, rep)
    return text.encode("latin-1", errors="replace").decode("latin-1")


# ── Classe PDF ────────────────────────────────────────────────────────────────
class _IcdPDF(FPDF):
    def __init__(self, project_name: str = ""):
        super().__init__()
        self._project = _safe(project_name)

    def header(self):
        pass

    def footer(self):
        if self.page_no() == 1:
            return
        self.set_y(-14)
        self.set_draw_color(*_GRAY_MED)
        self.set_line_width(0.3)
        self.line(self.l_margin, self.get_y(), self.w - self.r_margin, self.get_y())
        self.ln(1)
        self.set_font("Helvetica", "", 8)
        self.set_text_color(*_GRAY_TEXT)
        self.cell(0, 0, self._project, align="L")
        self.cell(0, 0, f"Page {self.page_no() - 1}", align="R")
        self.set_text_color(*_BLACK)
        self.set_line_width(0.2)


# ── Couverture ────────────────────────────────────────────────────────────────
def _cover(pdf: _IcdPDF, title: str, project_name: str) -> None:
    pdf.set_y(pdf.h * 0.28)

    pdf.set_font("Helvetica", "B", 36)
    pdf.set_text_color(*_BLACK)
    pdf.cell(0, 18, "ICD-CLI", align="C", ln=True)

    cx = pdf.w / 2
    pdf.set_draw_color(*_BLACK)
    pdf.set_line_width(0.8)
    pdf.line(cx - 35, pdf.get_y() + 2, cx + 35, pdf.get_y() + 2)
    pdf.set_line_width(0.2)
    pdf.ln(10)

    pdf.set_font("Helvetica", "", 16)
    pdf.cell(0, 9, _safe(title), align="C", ln=True)
    pdf.ln(5)

    if project_name:
        pdf.set_font("Helvetica", "B", 13)
        pdf.set_text_color(*_BLACK)
        pdf.cell(0, 8, _safe(project_name), align="C", ln=True)
        pdf.ln(3)

    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(*_GRAY_TEXT)
    pdf.cell(0, 6, date.today().strftime("%d %B %Y"), align="C", ln=True)

    pdf.set_y(-18)
    pdf.set_font("Helvetica", "I", 8)
    pdf.set_text_color(*_GRAY_TEXT)
    pdf.cell(0, 6, "Intelligent Companion for Developers", align="C")


# ── Sommaire ──────────────────────────────────────────────────────────────────
def _toc(pdf: _IcdPDF, sections: list[str]) -> None:
    pdf.add_page()
    pdf.set_margins(18, 22, 18)
    pdf.set_y(22)

    pdf.set_font("Helvetica", "B", 18)
    pdf.set_text_color(*_BLACK)
    pdf.set_x(pdf.l_margin)
    pdf.cell(0, 11, "Table of Contents", ln=True)

    pdf.set_draw_color(*_BLACK)
    pdf.set_line_width(0.5)
    pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
    pdf.set_line_width(0.2)
    pdf.ln(7)

    num_w   = 10
    page_w  = 15
    title_w = max(pdf.epw - num_w - page_w, 10)

    for i, section in enumerate(sections, 1):
        pdf.set_font("Helvetica", "", 11)
        pdf.set_text_color(*_BLACK)
        pdf.set_x(pdf.l_margin)
        pdf.cell(num_w,   8, f"{i}.")
        pdf.cell(title_w, 8, _safe(section[:70]))
        pdf.set_text_color(*_GRAY_TEXT)
        pdf.cell(page_w,  8, "...", align="R", ln=True)

    pdf.set_text_color(*_BLACK)


# ── Titres ────────────────────────────────────────────────────────────────────
def _h2(pdf: _IcdPDF, text: str, num: int) -> None:
    pdf.ln(7)
    pdf.set_draw_color(*_BLACK)
    pdf.set_line_width(0.5)
    pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
    pdf.ln(4)
    pdf.set_font("Helvetica", "B", 15)
    pdf.set_text_color(*_BLACK)
    pdf.set_x(pdf.l_margin)
    pdf.cell(0, 9, f"{num}.  {_safe(text)}", ln=True)
    pdf.set_draw_color(*_GRAY_MED)
    pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
    pdf.set_line_width(0.2)
    pdf.ln(4)


def _h3(pdf: _IcdPDF, text: str) -> None:
    pdf.ln(3)
    pdf.set_font("Helvetica", "B", 12)
    pdf.set_text_color(*_BLACK)
    pdf.set_x(pdf.l_margin)
    pdf.cell(0, 7, _safe(text), ln=True)
    y = pdf.get_y()
    pdf.set_draw_color(*_GRAY_MED)
    pdf.line(pdf.l_margin, y, pdf.l_margin + 55, y)
    pdf.ln(3)


# ── Blocs ─────────────────────────────────────────────────────────────────────
def _bullet(pdf: _IcdPDF, text: str, indent: int = 6) -> None:
    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(*_BLACK)
    pdf.set_x(pdf.l_margin + indent)
    pdf.multi_cell(0, 6, f"*  {_safe(text)}")


def _numbered(pdf: _IcdPDF, text: str) -> None:
    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(*_BLACK)
    pdf.set_x(pdf.l_margin + 6)
    pdf.multi_cell(0, 6, _safe(text))


def _blockquote(pdf: _IcdPDF, text: str) -> None:
    y_start = pdf.get_y()
    pdf.set_font("Helvetica", "I", 10)
    pdf.set_text_color(*_GRAY_DARK)
    pdf.set_x(pdf.l_margin + 7)
    pdf.multi_cell(0, 6, _safe(text))
    y_end = pdf.get_y()
    pdf.set_fill_color(*_BLACK)
    pdf.rect(pdf.l_margin, y_start, 2.5, max(y_end - y_start, 1), "F")
    pdf.set_text_color(*_BLACK)
    pdf.ln(1)


def _code_block(pdf: _IcdPDF, lines: list[str]) -> None:
    content = "\n".join(_safe(ln) for ln in lines)
    pdf.ln(2)
    pdf.set_x(pdf.l_margin)
    pdf.set_font("Courier", "", 9)
    pdf.set_fill_color(*_GRAY_LIGHT)
    pdf.set_draw_color(*_GRAY_MED)
    pdf.set_text_color(*_GRAY_DARK)
    pdf.multi_cell(0, 5.5, content, border=1, fill=True)
    pdf.set_text_color(*_BLACK)
    pdf.set_line_width(0.2)
    pdf.ln(2)


def _is_separator_row(cells: list[str]) -> bool:
    return all(re.match(r'^[-:| ]+$', c.strip()) for c in cells if c.strip())


def _table(pdf: _IcdPDF, rows: list[list[str]]) -> None:
    if not rows:
        return
    pdf.ln(2)
    col_count = max(len(r) for r in rows)
    col_w = max(pdf.epw / col_count, 5)
    content_rows = [r for r in rows if not _is_separator_row(r)]

    for i, row in enumerate(content_rows):
        pdf.set_x(pdf.l_margin)
        if i == 0:
            pdf.set_fill_color(*_BLACK)
            pdf.set_text_color(*_WHITE)
            pdf.set_font("Helvetica", "B", 9)
        else:
            pdf.set_fill_color(*(_GRAY_LIGHT if i % 2 == 0 else _WHITE))
            pdf.set_text_color(*_BLACK)
            pdf.set_font("Helvetica", "", 9)
        for j in range(col_count):
            cell_text = _safe(row[j].strip()[:40]) if j < len(row) else ""
            pdf.cell(col_w, 7, cell_text, border=1, fill=(i == 0))
        pdf.ln()

    pdf.set_text_color(*_BLACK)
    pdf.set_draw_color(*_GRAY_MED)
    pdf.ln(3)


# ── Point d'entrée ────────────────────────────────────────────────────────────
def gen_pdf(
    markdown_text: str,
    output_path: Path,
    title: str = "Architecture",
    project_name: str = "",
) -> None:
    sections = [
        ln[3:].strip() for ln in markdown_text.split("\n")
        if ln.startswith("## ")
    ]

    pdf = _IcdPDF(project_name=project_name or title)
    pdf.set_auto_page_break(auto=True, margin=22)

    pdf.add_page()
    _cover(pdf, title, project_name)

    if sections:
        _toc(pdf, sections)

    pdf.add_page()
    pdf.set_margins(18, 22, 18)
    pdf.set_y(22)

    lines = markdown_text.split("\n")
    h2_count = 0
    i = 0

    while i < len(lines):
        raw = lines[i]
        line = _safe(raw.rstrip())

        # Bloc de code (```)
        if raw.rstrip().startswith("```"):
            code_lines: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].rstrip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            _code_block(pdf, code_lines)
            i += 1
            continue

        # Tableau Markdown
        if raw.strip().startswith("|") and "|" in raw:
            table_rows: list[list[str]] = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                cells = lines[i].strip().strip("|").split("|")
                table_rows.append(cells)
                i += 1
            _table(pdf, table_rows)
            continue

        # H1 / H2
        if line.startswith("## ") or (line.startswith("# ") and not line.startswith("## ")):
            h2_count += 1
            text = line[3:] if line.startswith("## ") else line[2:]
            _h2(pdf, text, h2_count)

        # H3
        elif line.startswith("### "):
            _h3(pdf, line[4:])

        # Citation
        elif line.startswith("> "):
            _blockquote(pdf, line[2:])

        # Puce imbriquée
        elif re.match(r'^  [-*+] ', line):
            _bullet(pdf, line.strip()[2:], indent=12)

        # Puce
        elif line.startswith("- ") or line.startswith("* ") or line.startswith("+ "):
            _bullet(pdf, line[2:])

        # Liste numérotée
        elif re.match(r'^\d+\. ', line):
            _numbered(pdf, line)

        # Gras ligne entière
        elif line.startswith("**") and line.endswith("**") and len(line) > 4:
            pdf.set_font("Helvetica", "B", 10)
            pdf.set_text_color(*_BLACK)
            pdf.set_x(pdf.l_margin)
            pdf.multi_cell(0, 6, line[2:-2])

        # Code inline
        elif line.startswith("`") and line.endswith("`") and len(line) > 2:
            pdf.set_x(pdf.l_margin)
            pdf.set_font("Courier", "", 9)
            pdf.set_fill_color(*_GRAY_LIGHT)
            pdf.set_draw_color(*_GRAY_MED)
            pdf.multi_cell(0, 6, line[1:-1], border=1, fill=True)
            pdf.set_font("Helvetica", "", 10)

        # Règle horizontale
        elif line.strip() in ("---", "***", "___"):
            pdf.ln(2)
            pdf.set_draw_color(*_GRAY_MED)
            pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
            pdf.ln(4)

        # Ligne vide
        elif not line.strip():
            pdf.ln(3)

        # Paragraphe
        else:
            pdf.set_font("Helvetica", "", 10)
            pdf.set_text_color(*_BLACK)
            pdf.set_x(pdf.l_margin)
            pdf.multi_cell(0, 6, line)

        i += 1

    pdf.output(str(output_path))
