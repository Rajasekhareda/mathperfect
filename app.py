"""Math Perfect Studio | www.mathperfect.in

Run locally:   streamlit run app.py
Admin lock:    set ADMIN_PASSWORD in .streamlit/secrets.toml or as an environment variable.
"""

import csv
import hashlib
import hmac
import html
import io
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import streamlit as st
from fpdf import FPDF
from PIL import Image

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
SITE = "www.mathperfect.in"
ROOT_DIR = Path(__file__).resolve().parent
USER_DATA_DIR = ROOT_DIR / "user_data"
LEADS_CSV = USER_DATA_DIR / "leads_and_feedback.csv"
ISSUES_CSV = USER_DATA_DIR / "question_feedback.csv"

LEAD_FIELDS = ["timestamp_ist", "name", "email", "phone", "rating", "comment"]
ISSUE_FIELDS = ["timestamp_ist", "question_id", "source_file", "tab", "grade", "chapter", "type", "note", "question"]

TABS = ["Grade wise Math worksheets", "General Olympic", "Apex Olympiad"]
TAB_PREFIXES = ["t_grade", "t_olympic", "t_apex"]
GRADES = ["All Grades"] + [f"Grade {g}" for g in range(1, 13)]
PAGE_SIZES = [15, 30, 50]
ISSUE_TYPES = ["Wrong answer", "Wrong or unclear question", "Options problem", "Formatting / symbols", "Other"]

SKIP_FILES = {"devcontainer.json", "visit_stats.json", "atlas.json", "download_stats.json",
              "reported_issues.json", "error_audit_report.json", "package.json", "package-lock.json"}
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "_archived_pages",
             ".streamlit", "user_data"}

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}$")
PHONE_RE = re.compile(r"^\+?[0-9 ()\-]{7,20}$")

# ---------------------------------------------------------------------------
# Question bank loading
# ---------------------------------------------------------------------------
def first_value(item, *keys):
    """First non-empty value among keys. Unlike `a or b`, it keeps a numeric 0."""
    for key in keys:
        value = item.get(key)
        if value is not None and value != "" and value != [] and value != {}:
            return value
    return ""


def normalize_grade(raw_grade, rel_path=""):
    text = f"{raw_grade} {rel_path}".strip()
    match = re.search(r"(?<![a-z])(?:grade|class|std|g|c)\s*[-_:]?\s*0*(1[0-2]|[1-9])(?!\d)", text, re.I)
    if not match:
        match = re.fullmatch(r"\s*0*(1[0-2]|[1-9])\s*", str(raw_grade))
    return f"Grade {int(match.group(1))}" if match else "All Grades"


def classify_tab(item, rel_lower):
    meta = " ".join(str(item.get(k, "")) for k in
                    ("track", "portal", "source", "category", "exam", "level", "audit_note")).lower()
    if (any(k in rel_lower for k in ("numina", "ai_approved_latest", "today_wip_questions"))
            or any(k in meta for k in ("apex", "numina", "numani", "iit", "jee", "eamcet"))):
        return "Apex Olympiad"
    if "olympiad" in rel_lower or any(k in meta for k in ("olympiad", "olympic", "imo", "sof", "kangaroo", "amc")):
        return "General Olympic"
    return "Grade wise Math worksheets"


def strip_label(text, position):
    """Remove an existing 'A)', '(A)', 'A.' or 'A:' prefix that matches the option's position.

    Matching on position protects real content such as 'A.P.', 'a:b = 2:3' or '(a+b)'.
    """
    if position >= 26:
        return text.strip()
    letter = chr(65 + position)
    pattern = re.compile(
        rf"^\s*(?:\*\*)?(?:\(\s*{letter}\s*\)|\[\s*{letter}\s*\]|{letter}\)|{letter}[.:](?=\s|$))(?:\*\*)?[.:]?\s*",
        re.I)
    cleaned = text.strip()
    while True:  # handles doubled labels such as "A: A) 12"
        shorter = pattern.sub("", cleaned, count=1)
        if shorter == cleaned or not shorter:
            return cleaned
        cleaned = shorter


def clean_options(raw):
    if isinstance(raw, dict):
        raw = [raw[k] for k in sorted(raw, key=lambda k: str(k).strip().upper())]
    elif not isinstance(raw, list):
        return []
    options = []
    for position, option in enumerate(raw):
        if isinstance(option, dict):
            option = first_value(option, "text", "value", "option")
        text = str(option).strip()
        if text:
            options.append(strip_label(text, position))
    return options


def format_answer(answer, options):
    """Show answers consistently as '(B) text' when they refer to an option letter."""
    if not options or not answer:
        return answer
    match = re.fullmatch(r"\s*(?:option\s*)?[\(\[]?\s*([A-Ha-h])\s*[\)\]]?[.:]?\s*", answer, re.I)
    if match:
        index = ord(match.group(1).upper()) - 65
        return f"({chr(65 + index)}) {options[index]}" if index < len(options) else answer
    match = re.match(r"\s*(?:\(\s*([A-H])\s*\)|([A-H])\)|([A-H])[.:](?=\s))\s*(.+)", answer, re.S)
    if match:
        letter = next(g for g in match.groups()[:3] if g)
        index = ord(letter) - 65
        if index < len(options):
            return f"({letter}) {strip_label(match.group(4), index)}"
    return answer


@st.cache_resource(show_spinner="Loading question banks...")
def load_all_questions():
    """Load once and share between all visitors. Callers must not modify the result."""
    questions, seen, bad_files = [], set(), []
    json_files = sorted(
        p for p in ROOT_DIR.rglob("*.json")
        if not any(part in SKIP_DIRS for part in p.relative_to(ROOT_DIR).parts[:-1])
        and p.name.lower() not in SKIP_FILES)
    for path in json_files:
        rel_path = str(path.relative_to(ROOT_DIR))
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig", errors="ignore"))
        except (OSError, ValueError, RecursionError):
            bad_files.append(rel_path)
            continue
        if isinstance(raw, list):
            items = raw
        elif isinstance(raw, dict):
            items = next((v for v in raw.values() if isinstance(v, list)), [])
        else:
            items = []
        rel_lower = rel_path.replace("\\", "/").lower()
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            text = str(first_value(item, "q", "question_text", "cleaned_question_latex", "question")).strip()
            if not text:
                continue
            raw_grade = first_value(item, "grade", "grade_level")
            dedup = (text[:160].lower(), str(raw_grade))
            if dedup in seen:
                continue
            seen.add(dedup)
            chapter = str(first_value(item, "chapter", "subject_topic", "topic") or "General Mathematics").strip()
            subtopic = str(first_value(item, "subtopic", "topic") or chapter).strip()
            options = clean_options(first_value(item, "options", "cleaned_options"))
            answer = str(first_value(item, "a", "answer", "verified_correct_answer")).strip()
            questions.append({
                # uid is unique even when two files reuse the same "id"
                "uid": hashlib.sha1("|".join(dedup).encode("utf-8", "replace")).hexdigest()[:16],
                "id": str(first_value(item, "qid", "id") or f"{rel_path}:{index}"),
                "source": rel_path,
                "category": classify_tab(item, rel_lower),
                "grade": normalize_grade(raw_grade, rel_lower),
                "chapter": chapter,
                "subtopic": subtopic,
                "difficulty": str(first_value(item, "level", "difficulty", "difficulty_level") or "Standard").strip().title(),
                "question": text,
                "options": options,
                "answer": format_answer(answer, options),
                "solution": str(first_value(item, "solution", "concise_solution",
                                            "verbose_solution", "independent_derivation")).strip(),
                "search": f"{text}\n{chapter}\n{subtopic}".lower(),
            })
    by_tab = {tab: [q for q in questions if q["category"] == tab] for tab in TABS}
    return questions, by_tab, bad_files


# ---------------------------------------------------------------------------
# Text cleaning (screen, PDF, DOCX)
# ---------------------------------------------------------------------------
LATEX_SYMBOLS = {
    "times": "×", "div": "÷", "cdot": "·", "pm": "±", "mp": "∓", "le": "≤", "leq": "≤", "ge": "≥",
    "geq": "≥", "ne": "≠", "neq": "≠", "approx": "≈", "equiv": "≡", "sim": "~", "cong": "≅",
    "infty": "∞", "pi": "π", "theta": "θ", "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ",
    "Delta": "Δ", "lambda": "λ", "mu": "μ", "sigma": "σ", "Sigma": "Σ", "phi": "φ", "omega": "ω",
    "angle": "∠", "triangle": "△", "parallel": "∥", "perp": "⊥", "circ": "°", "degree": "°",
    "sum": "Σ", "int": "∫", "to": "→", "rightarrow": "→", "Rightarrow": "⇒", "implies": "⇒",
    "iff": "⇔", "therefore": "∴", "because": "∵", "in": "∈", "notin": "∉", "subset": "⊂",
    "subseteq": "⊆", "cup": "∪", "cap": "∩", "emptyset": "∅", "forall": "∀", "exists": "∃",
    "ldots": "...", "cdots": "...", "dots": "...", "mid": "|", "prime": "'", "quad": "  ",
    "qquad": "    ", "left": "", "right": "", "displaystyle": "", "limits": "",
}
WRAPPER_COMMANDS = ("text", "textbf", "textit", "mathrm", "mathbf", "mathit", "mathbb", "boxed",
                    "operatorname", "overline", "underline", "vec", "hat", "bar")


def read_group(text, start):
    """Read '{...}' (nested braces allowed) or a single token. Returns (content, next_position)."""
    while start < len(text) and text[start] == " ":
        start += 1
    if start >= len(text):
        return "", start
    if text[start] != "{":
        command = re.match(r"\\[A-Za-z]+", text[start:])
        token = command.group(0) if command else text[start]
        return token, start + len(token)
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[start + 1:i], i + 1
    return text[start + 1:], len(text)


def bracket(value):
    return value if re.fullmatch(r"-?(?:\d+(?:\.\d+)?|[A-Za-z]|π)", value) else f"({value})"


def convert_latex(text, depth=0):
    if depth > 12:
        return text
    out, i = [], 0
    while i < len(text):
        command = re.match(r"\\([A-Za-z]+)", text[i:])
        if command:
            name, i = command.group(1), i + command.end()
            if name in ("frac", "dfrac", "tfrac"):
                top, i = read_group(text, i)
                bottom, i = read_group(text, i)
                out.append(f"{bracket(convert_latex(top, depth + 1))}/{bracket(convert_latex(bottom, depth + 1))}")
            elif name == "sqrt":
                root = re.match(r"\s*\[([^\]]*)\]", text[i:])
                if root:
                    i += root.end()
                value, i = read_group(text, i)
                prefix = f"{root.group(1)}-th root" if root and root.group(1) != "2" else "√"
                out.append(f"{prefix}({convert_latex(value, depth + 1)})")
            elif name in WRAPPER_COMMANDS:
                value, i = read_group(text, i)
                out.append(convert_latex(value, depth + 1))
            elif name in ("begin", "end"):
                _, i = read_group(text, i)
            else:
                out.append(LATEX_SYMBOLS.get(name, name))
        elif text[i] in "^_" and text[i + 1:i + 2] in ("{", "\\"):
            mark = text[i]
            value, i = read_group(text, i + 1)
            value = convert_latex(value, depth + 1)
            out.append("°" if value == "°" else mark + bracket(value))
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def plain_math(text):
    """Turn common LaTeX into readable Unicode text for PDF and DOCX."""
    s = str(text).replace("\\$", "\x00")
    s = re.sub(r"\\[\(\)\[\]]", "", s)
    s = re.sub(r"\$\$(.+?)\$\$", r"\1", s, flags=re.S)
    s = re.sub(r"\$(?=\S)([^$\n]+?)(?<=\S)\$(?!\d)", r"\1", s)  # leaves "$5 and $10" alone
    s = s.replace("\\\\", "\n").replace("\\{", "{\x01").replace("\\}", "\x02")
    s = s.replace("{\x01", "\x01")
    s = re.sub(r"\\[,;:! ]", " ", s).replace("\\%", "%")
    s = convert_latex(s)
    s = s.replace("\x00", "$").replace("\x01", "{").replace("\x02", "}")
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff\ud800-\udfff]", "", s)


def screen_math(text):
    """Streamlit renders $...$ maths, so convert the other LaTeX delimiters."""
    s = re.sub(r"\\\[(.+?)\\\]", r"$$\1$$", str(text), flags=re.S)
    return re.sub(r"\\\((.+?)\\\)", lambda m: f"${m.group(1).strip()}$", s, flags=re.S)


PDF_REPLACEMENTS = {
    "−": "-", "–": "-", "—": "-", "‘": "'", "’": "'", "“": '"', "”": '"', "•": "-", "…": "...",
    "≤": "<=", "≥": ">=", "≠": "!=", "≈": "~=", "≡": "==", "≅": "~=", "∓": "-/+", "π": "pi",
    "θ": "theta", "α": "alpha", "β": "beta", "γ": "gamma", "δ": "delta", "Δ": "Delta",
    "λ": "lambda", "μ": "µ", "σ": "sigma", "Σ": "Sum", "∑": "Sum", "φ": "phi", "ω": "omega",
    "∞": "infinity", "∠": "angle ", "△": "triangle ", "∆": "triangle ", "∥": "||", "⊥": "perp",
    "∫": "integral ", "→": "->", "⇒": "=>", "⇔": "<=>", "∴": "therefore", "∵": "because",
    "∈": " in ", "∉": " not in ", "⊂": " subset of ", "⊆": " subset of ", "∪": " U ",
    "∩": " intersection ", "∅": "empty set", "∀": "for all ", "∃": "there exists ", "₹": "Rs.",
    "⅓": "1/3", "⅔": "2/3", "∣": "|", "∙": "·", "⋅": "·", "✓": "(yes)", "□": "[ ]", "∘": "°",
    "′": "'", "∶": ":", "\u00a0": " ", "\u2009": " ", "\u200b": "",
}
SUPERSCRIPTS = dict(zip("⁰⁴⁵⁶⁷⁸⁹⁺⁻ⁿ", "0456789+-n"))
SUBSCRIPTS = dict(zip("₀₁₂₃₄₅₆₇₈₉ₙ", "0123456789n"))


def pdf_text(text, missing=None):
    """The built-in PDF fonts only support Latin-1, so translate everything else."""
    s = plain_math(text).replace("\t", "    ").replace("\r", "")
    s = re.sub(r"√\s*(\d+(?:\.\d+)?|[A-Za-z])", r"sqrt(\1)", s).replace("√", "sqrt")
    for table, mark in ((SUPERSCRIPTS, "^"), (SUBSCRIPTS, "_")):
        s = re.sub(f"[{re.escape(''.join(table))}]+",
                   lambda m, t=table, k=mark: k + "".join(t[c] for c in m.group(0)), s)
    for old, new in PDF_REPLACEMENTS.items():
        s = s.replace(old, new)
    if missing is not None:
        missing.update(c for c in s if ord(c) > 255)
    return s.encode("latin-1", errors="replace").decode("latin-1")


# ---------------------------------------------------------------------------
# Logo
# ---------------------------------------------------------------------------
def prepare_logo(data):
    """Validate an image and return a small PNG on white, or None if it is not usable."""
    try:
        image = Image.open(io.BytesIO(data))
        image.thumbnail((600, 600))
        image = image.convert("RGBA")
        canvas = Image.new("RGB", image.size, "white")
        canvas.paste(image, mask=image.split()[3])
        buffer = io.BytesIO()
        canvas.save(buffer, format="PNG")
        return buffer.getvalue()
    except Exception:  # corrupt or unsupported image: carry on without a logo
        return None


@st.cache_data(show_spinner=False)
def prepare_logo_cached(data):
    return prepare_logo(data)


def current_logo():
    if st.session_state.get("session_logo"):
        return st.session_state.session_logo
    for name in ("logo.png", "logo.jpg", "logo.jpeg"):
        path = ROOT_DIR / name
        if path.is_file():
            return prepare_logo_cached(path.read_bytes())
    return None


# ---------------------------------------------------------------------------
# PDF and DOCX
# ---------------------------------------------------------------------------
class WorksheetPDF(FPDF):
    def footer(self):
        self.set_y(-12)
        self.set_font("Helvetica", "I", 8)
        self.set_text_color(110, 110, 125)
        self.cell(self.epw, 6, f"{SITE}  |  Page {self.page_no()} of {{nb}}", align="C")
        self.set_text_color(0, 0, 0)


def pdf_block(pdf, text, size=11, style="", height=6, indent=0, align="L"):
    pdf.set_font("Helvetica", style, size)
    pdf.set_x(pdf.l_margin + indent)
    pdf.multi_cell(pdf.epw - indent, height, text, align=align, new_x="LMARGIN", new_y="NEXT")


def keep_together(pdf, draw):
    """Start a new page if a block would be split but can fit on one page."""
    with pdf.offset_rendering() as trial:
        draw(trial)
    if trial.page_break_triggered:
        pdf.add_page()
    draw(pdf)


@st.cache_data(show_spinner=False, max_entries=32)
def build_pdf(title, items, include_solutions, logo):
    """Return (pdf_bytes, characters_that_could_not_be_printed)."""
    missing = set()
    clean = lambda value: pdf_text(value, missing)
    pdf = WorksheetPDF(format="A4")
    pdf.set_margins(15, 15, 15)
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.add_page()

    if logo:
        pdf.image(io.BytesIO(logo), x=pdf.l_margin, y=pdf.t_margin, w=22, h=22, keep_aspect_ratio=True)
    indent = 25 if logo else 0
    pdf.set_text_color(35, 40, 100)
    pdf_block(pdf, clean(title or "Practice Worksheet"), size=16, style="B", height=8, indent=indent, align="C")
    pdf.set_text_color(0, 0, 0)
    pdf_block(pdf, f"Math Perfect Studio  |  {SITE}", size=10, indent=indent, align="C")
    pdf.set_y(max(pdf.get_y(), pdf.t_margin + (24 if logo else 0)) + 3)
    pdf_block(pdf, "Name: ________________________________      Date: ________________", height=8)
    pdf.set_draw_color(90, 90, 170)
    pdf.line(pdf.l_margin, pdf.get_y() + 1, pdf.w - pdf.r_margin, pdf.get_y() + 1)
    pdf.ln(5)

    for number, q in enumerate(items, 1):
        def draw_question(doc, q=q, number=number):
            pdf_block(doc, clean(f"Q{number}.  [{q['grade']} | {q['chapter']}]"), style="B")
            pdf_block(doc, clean(q["question"]))
            for i, option in enumerate(q["options"]):
                label = chr(65 + i) if i < 26 else str(i + 1)
                pdf_block(doc, clean(f"({label})  {option}"), indent=6)
            doc.ln(4)
        keep_together(pdf, draw_question)

    if include_solutions:
        pdf.add_page()
        pdf_block(pdf, "Answer Key & Justified Solutions", size=14, style="B", height=9, align="C")
        pdf.ln(3)
        for number, q in enumerate(items, 1):
            def draw_answer(doc, q=q, number=number):
                answer = q["answer"] or ("See solution" if q["solution"] else "Not provided")
                pdf_block(doc, clean(f"Q{number}.  Answer: {answer}"), size=10, style="B")
                if q["solution"]:
                    pdf_block(doc, clean(f"Solution: {q['solution']}"), size=10)
                doc.ln(3)
            keep_together(pdf, draw_answer)

    return bytes(pdf.output()), "".join(sorted(missing))


def build_docx(title, items, include_solutions, logo):
    """Return DOCX bytes. Raises ImportError if python-docx is not installed."""
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Inches, Mm, Pt

    document = Document()
    section = document.sections[0]
    section.page_width, section.page_height = Mm(210), Mm(297)
    section.left_margin = section.right_margin = section.top_margin = section.bottom_margin = Mm(15)
    normal = document.styles["Normal"]
    normal.font.name, normal.font.size = "Calibri", Pt(11)

    if logo:
        document.add_picture(io.BytesIO(logo), height=Inches(0.8))
        document.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
    document.add_heading(plain_math(title or "Practice Worksheet"), level=0).alignment = WD_ALIGN_PARAGRAPH.CENTER
    document.add_paragraph(f"Math Perfect Studio  |  {SITE}").alignment = WD_ALIGN_PARAGRAPH.CENTER
    document.add_paragraph("Name: ________________________________      Date: ________________")

    for number, q in enumerate(items, 1):
        heading = document.add_paragraph()
        heading.paragraph_format.keep_with_next = True
        heading.add_run(plain_math(f"Q{number}.  [{q['grade']} | {q['chapter']}]")).bold = True
        body = document.add_paragraph(plain_math(q["question"]))
        body.paragraph_format.keep_with_next = bool(q["options"])
        for i, option in enumerate(q["options"]):
            label = chr(65 + i) if i < 26 else str(i + 1)
            line = document.add_paragraph(plain_math(f"({label})  {option}"))
            line.paragraph_format.left_indent = Mm(6)
            line.paragraph_format.space_after = Pt(0)
            line.paragraph_format.keep_with_next = i < len(q["options"]) - 1

    if include_solutions:
        document.add_page_break()
        document.add_heading("Answer Key & Justified Solutions", level=1)
        for number, q in enumerate(items, 1):
            answer = q["answer"] or ("See solution" if q["solution"] else "Not provided")
            document.add_paragraph().add_run(plain_math(f"Q{number}.  Answer: {answer}")).bold = True
            if q["solution"]:
                document.add_paragraph(plain_math(f"Solution: {q['solution']}"))

    footer = section.footer.paragraphs[0]
    footer.text, footer.alignment = SITE, WD_ALIGN_PARAGRAPH.CENTER
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Saving leads and feedback
# ---------------------------------------------------------------------------
@st.cache_resource
def file_lock():
    return threading.Lock()


def safe_cell(value):
    """Stop spreadsheet programs from running user input as a formula."""
    text = str(value).replace("\x00", "").strip()[:1000]
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


def now_ist():
    return datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d %H:%M:%S")


def append_csv(path, fields, row):
    try:
        with file_lock():
            USER_DATA_DIR.mkdir(exist_ok=True)
            is_new = not path.exists() or path.stat().st_size == 0
            with path.open("a", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=fields)
                if is_new:
                    writer.writeheader()
                writer.writerow({f: safe_cell(row.get(f, "")) for f in fields})
        return True
    except OSError:
        return False


def read_csv(path):
    try:
        with file_lock(), path.open(newline="", encoding="utf-8") as handle:
            return list(csv.DictReader(handle))
    except (OSError, csv.Error):
        return []


def save_question_feedback(q, kind, note=""):
    return append_csv(ISSUES_CSV, ISSUE_FIELDS, {
        "timestamp_ist": now_ist(), "question_id": q["id"], "source_file": q["source"],
        "tab": q["category"], "grade": q["grade"], "chapter": q["chapter"],
        "type": kind, "note": note, "question": q["question"][:200],
    })


# ---------------------------------------------------------------------------
# Look and feel
# ---------------------------------------------------------------------------
CSS = """
<style>
.stApp {
  background:
    radial-gradient(900px 500px at 12% -5%, rgba(99,102,241,.28), transparent 60%),
    radial-gradient(800px 500px at 95% 8%, rgba(14,165,233,.18), transparent 60%),
    linear-gradient(160deg, #0b1020 0%, #141a36 48%, #1e1b4b 100%);
  background-attachment: fixed;
  color: #e8ebf7;
}
[data-testid="stHeader"] { background: transparent; }
[data-testid="stSidebar"] {
  background: linear-gradient(180deg, #11172e, #181a3d);
  border-right: 1px solid rgba(165,180,252,.18);
}
.block-container { padding-top: 3.2rem; }

.mp-hero {
  display: flex; align-items: center; gap: 18px; padding: 18px 24px; margin-bottom: 14px;
  border-radius: 18px; border: 1px solid rgba(165,180,252,.28);
  background: linear-gradient(120deg, rgba(79,70,229,.30), rgba(30,41,59,.55));
  box-shadow: 0 10px 34px rgba(0,0,0,.35), inset 0 1px 0 rgba(255,255,255,.10);
}
.mp-hero img { height: 68px; max-width: 160px; object-fit: contain; background: #fff; border-radius: 12px; padding: 5px; }
.mp-title { font-size: 2rem; font-weight: 800; line-height: 1.2; color: #fff; }
.mp-sub { color: #c7d2fe; font-size: .95rem; }

[data-testid="stMetric"], [class*="st-key-card_"] {
  background: rgba(30,37,70,.62); border: 1px solid rgba(165,180,252,.20) !important;
  border-radius: 16px; box-shadow: 0 6px 20px rgba(0,0,0,.24);
  transition: box-shadow .25s ease, border-color .25s ease, transform .25s ease;
}
[data-testid="stMetric"] { padding: 12px 16px; }
[class*="st-key-card_"]:hover, [class*="st-key-card_"]:focus-within, [data-testid="stMetric"]:hover {
  border-color: rgba(129,140,248,.75) !important;
  box-shadow: 0 0 0 1px rgba(129,140,248,.35), 0 0 26px rgba(99,102,241,.34);
  transform: translateY(-2px);
}

[data-testid="stTab"] {
  padding: 8px 18px; margin-right: 6px; border-radius: 12px 12px 0 0;
  transition: background .25s ease, box-shadow .25s ease;
}
[data-testid="stTab"]:hover { background: rgba(99,102,241,.20); box-shadow: 0 0 18px rgba(129,140,248,.45); }
[data-testid="stTab"][aria-selected="true"] {
  background: linear-gradient(180deg, rgba(99,102,241,.42), rgba(99,102,241,.10));
  box-shadow: 0 -2px 18px rgba(129,140,248,.40);
}

[data-testid="stSelectbox"] > div, [data-testid="stTextInput"] [data-baseweb="input"] {
  border-radius: 10px; transition: box-shadow .25s ease;
}
[data-testid="stSelectbox"]:hover > div:last-child,
[data-testid="stSelectbox"]:focus-within > div:last-child,
[data-testid="stTextInput"] [data-baseweb="input"]:hover,
[data-testid="stTextInput"] [data-baseweb="input"]:focus-within { box-shadow: 0 0 16px rgba(129,140,248,.45); }

.stButton button, .stDownloadButton button, [data-testid="stFormSubmitButton"] button, [data-testid="stPopover"] button {
  border-radius: 10px; transition: transform .18s ease, box-shadow .25s ease, filter .25s ease;
}
.stButton button:hover:enabled, .stDownloadButton button:hover:enabled,
[data-testid="stFormSubmitButton"] button:hover, [data-testid="stPopover"] button:hover {
  transform: translateY(-1px); box-shadow: 0 0 18px rgba(129,140,248,.55); filter: brightness(1.1);
}
.stButton button:active:enabled, .stDownloadButton button:active:enabled,
[data-testid="stFormSubmitButton"] button:active {
  transform: translateY(1px) scale(.98); box-shadow: 0 0 28px rgba(56,189,248,.75);
}
@media (prefers-reduced-motion: reduce) { * { transition: none !important; transform: none !important; } }
</style>
"""


def render_header(logo):
    image = ""
    if logo:
        import base64
        image = f'<img alt="logo" src="data:image/png;base64,{base64.b64encode(logo).decode()}">'
    st.markdown(
        f'<div class="mp-hero">{image}<div><div class="mp-title">Math Perfect Studio</div>'
        f'<div class="mp-sub">{html.escape(SITE)} &nbsp;|&nbsp; Grade-Wise Curriculum Worksheets, '
        f'General Olympic &amp; Apex Olympiad</div></div></div>',
        unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# Session state and callbacks
# ---------------------------------------------------------------------------
def init_state():
    defaults = {"cart": [], "verified_user": None, "is_admin": False, "admin_fails": 0,
                "admin_locked_until": 0.0, "session_logo": None, "docx": None}
    for key, value in defaults.items():
        st.session_state.setdefault(key, value)
    # Only the open tab is drawn, so re-assign filter values to stop Streamlit discarding them.
    for prefix in TAB_PREFIXES:
        for name in ("grade", "chapter", "diff", "kw", "pp", "page", "signature"):
            key = f"{prefix}_{name}"
            if key in st.session_state:
                st.session_state[key] = st.session_state[key]


def add_to_cart(questions, limit=None):
    cart = st.session_state.cart
    existing = {q["uid"] for q in cart}
    added = 0
    for q in questions:
        if limit is not None and added >= limit:
            break
        if q["uid"] not in existing:
            cart.append(q)
            existing.add(q["uid"])
            added += 1


def remove_from_cart(uid):
    st.session_state.cart = [q for q in st.session_state.cart if q["uid"] != uid]


def clear_cart():
    st.session_state.cart = []
    st.session_state.docx = None


def change_page(key, step):
    st.session_state[key] += step


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------
def admin_password():
    try:
        value = st.secrets.get("ADMIN_PASSWORD", "")
    except Exception:  # no secrets.toml file
        value = ""
    return str(value or os.environ.get("ADMIN_PASSWORD", ""))


def admin_sidebar():
    with st.expander("🔒 Admin"):
        if st.session_state.is_admin:
            st.success("Admin unlocked. The panel is at the top of the page.")
            if st.button("Lock admin", width="stretch"):
                st.session_state.is_admin = False
                st.rerun()
            return
        password = admin_password()
        if not password:
            st.caption("Admin is switched off. Set ADMIN_PASSWORD in Streamlit secrets to enable it.")
            return
        with st.form("admin_login", clear_on_submit=True):
            attempt = st.text_input("Admin password", type="password")
            submitted = st.form_submit_button("Unlock", width="stretch")
        if not submitted:
            return
        if time.time() < st.session_state.admin_locked_until:
            st.error("Too many attempts. Wait one minute.")
        elif hmac.compare_digest(attempt.encode(), password.encode()):
            st.session_state.is_admin, st.session_state.admin_fails = True, 0
            st.rerun()
        else:
            st.session_state.admin_fails += 1
            if st.session_state.admin_fails >= 5:
                st.session_state.admin_locked_until = time.time() + 60
                st.session_state.admin_fails = 0
            time.sleep(1)
            st.error("Incorrect password.")


def admin_panel(bad_files):
    with st.expander("🛠️ Admin Panel", expanded=True):
        leads_tab, issues_tab, settings_tab = st.tabs(["Leads", "Question feedback", "Settings"])
        for tab, path, empty in ((leads_tab, LEADS_CSV, "No leads yet."),
                                 (issues_tab, ISSUES_CSV, "No question feedback yet.")):
            with tab:
                rows = read_csv(path)
                if not rows:
                    st.info(empty)
                    continue
                st.caption(f"{len(rows):,} record(s). Newest first.")
                st.dataframe(rows[::-1], width="stretch", hide_index=True)
                st.download_button(f"Download {path.name}", data=path.read_bytes(), file_name=path.name,
                                   mime="text/csv", on_click="ignore", key=f"dl_{path.stem}")
        with settings_tab:
            st.warning("On Streamlit Community Cloud, files saved by the app can be erased on restart or "
                       "redeploy. Download the CSV files regularly.")
            upload = st.file_uploader("Set the default logo for all visitors", type=["png", "jpg", "jpeg"],
                                      key="admin_logo")
            c1, c2, c3 = st.columns(3)
            if c1.button("Save as default logo", disabled=upload is None, width="stretch"):
                data = prepare_logo(upload.getvalue())
                if data:
                    (ROOT_DIR / "logo.png").write_bytes(data)
                    st.rerun()
                st.error("That file is not a valid image.")
            if c2.button("Remove default logo", width="stretch"):
                for name in ("logo.png", "logo.jpg", "logo.jpeg"):
                    (ROOT_DIR / name).unlink(missing_ok=True)
                st.rerun()
            if c3.button("Reload question banks", width="stretch"):
                load_all_questions.clear()
                st.rerun()
            if bad_files:
                st.error("These JSON files could not be read: " + ", ".join(bad_files))


# ---------------------------------------------------------------------------
# Sidebar: worksheet builder and download gate
# ---------------------------------------------------------------------------
def download_gate():
    st.subheader("Unlock downloads")
    st.caption("Enter your details once per visit. We store them to follow up and improve the worksheets. "
               "Students under 18: please ask a parent or teacher to fill this in.")
    with st.form("download_gate"):
        name = st.text_input("Name *", max_chars=80)
        email = st.text_input("Email ID *", max_chars=120)
        phone = st.text_input("Phone (optional)", max_chars=20)
        st.caption("Rate your experience (optional)")
        stars = st.feedback("stars", key="gate_stars")
        comment = st.text_area("Quick feedback (optional)", max_chars=500)
        consent = st.checkbox("I agree to Math Perfect storing these details. *")
        submitted = st.form_submit_button("Verify & unlock", type="primary", width="stretch")
    if not submitted:
        return
    name, email, phone = name.strip(), email.strip(), phone.strip()
    errors = []
    if not name:
        errors.append("Please enter your name.")
    if not EMAIL_RE.match(email) or ".." in email:
        errors.append("Please enter a valid email address.")
    if phone and not PHONE_RE.match(phone):
        errors.append("Phone number may contain only digits, spaces, +, - and brackets.")
    if not consent:
        errors.append("Please tick the consent box.")
    if errors:
        for message in errors:
            st.error(message)
        return
    saved = append_csv(LEADS_CSV, LEAD_FIELDS, {
        "timestamp_ist": now_ist(), "name": name, "email": email, "phone": phone,
        "rating": "" if stars is None else stars + 1, "comment": comment,
    })
    if not saved:
        st.error("Your details could not be saved. Please try again.")
        return
    st.session_state.verified_user = {"name": name, "email": email}
    st.rerun()


def export_buttons(title, include_solutions, logo):
    cart = st.session_state.cart
    try:
        pdf_bytes, missing = build_pdf(title, cart, include_solutions, logo)
    except Exception as error:  # show a message instead of crashing the whole page
        st.error(f"PDF could not be created: {error}")
    else:
        st.download_button("⬇️ Download PDF Worksheet", data=pdf_bytes, file_name="math_perfect_worksheet.pdf",
                           mime="application/pdf", type="primary", width="stretch", on_click="ignore")
        if missing:
            st.warning(f"These symbols show as '?' in the PDF: {' '.join(missing)}. "
                       "Please check the PDF, or use the Word file.")

    # A signature lets us discard an old Word file as soon as the worksheet changes.
    signature = hashlib.sha1(json.dumps([title, include_solutions, [q["uid"] for q in cart]]).encode()
                             + (logo or b"")).hexdigest()
    if st.button("Generate Word (.docx)", width="stretch"):
        try:
            st.session_state.docx = (signature, build_docx(title, cart, include_solutions, logo))
        except ImportError:
            st.error("Word export is unavailable because python-docx is not installed. PDF still works.")
        except Exception as error:
            st.error(f"Word file could not be created: {error}")
    if st.session_state.docx and st.session_state.docx[0] == signature:
        st.download_button("⬇️ Download Word Worksheet", data=st.session_state.docx[1],
                           file_name="math_perfect_worksheet.docx", width="stretch", on_click="ignore",
                           mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document")


def sidebar():
    with st.sidebar:
        st.header("Worksheet Builder")
        cart = st.session_state.cart
        st.metric("Selected Questions", len(cart))
        title = st.text_input("Worksheet Title", value="Math Perfect Practice Worksheet", max_chars=90)
        include_solutions = st.checkbox("Include Answer Key & Solutions", value=True)

        with st.expander("🖼️ Brand logo (optional)"):
            upload = st.file_uploader("Logo for your worksheets (this visit only)", type=["png", "jpg", "jpeg"])
            st.session_state.session_logo = prepare_logo_cached(upload.getvalue()) if upload else None
            if upload and not st.session_state.session_logo:
                st.error("That file is not a valid image.")

        if cart:
            st.button("Clear Worksheet", on_click=clear_cart, width="stretch")
            if st.session_state.verified_user:
                st.success(f"Verified: {st.session_state.verified_user['name']}")
                export_buttons(title, include_solutions, current_logo())
            else:
                download_gate()
            st.divider()
            for number, q in enumerate(cart, 1):
                preview = plain_math(q["question"]).replace("\n", " ")
                st.caption(f"**{number}.** [{q['grade']}] {preview[:70]}{'...' if len(preview) > 70 else ''}")
                st.button("Remove", key=f"rm_{q['uid']}", on_click=remove_from_cart, args=(q["uid"],))
        else:
            st.info("Your worksheet is empty. Click **+ Add** or **Quick-Pick 5 Problems** in any tab.")

        st.divider()
        admin_sidebar()


# ---------------------------------------------------------------------------
# Question browser
# ---------------------------------------------------------------------------
@st.fragment
def feedback_controls(q, prefix):
    """A fragment: rating a question reruns only these controls, not the whole page."""
    done = st.session_state.setdefault("rated", {})
    c1, c2 = st.columns([1, 3], vertical_alignment="center")
    with c1:
        choice = st.feedback("thumbs", key=f"{prefix}_rate_{q['uid']}")
    if choice is not None and done.get(q["uid"]) != choice:
        if save_question_feedback(q, "Helpful" if choice == 1 else "Not helpful"):
            done[q["uid"]] = choice
            st.toast("Thanks for the feedback!")
        else:
            st.toast("Feedback could not be saved.")
    with c2:
        with st.popover("🚩 Report issue"):
            with st.form(f"{prefix}_report_{q['uid']}", clear_on_submit=True, border=False):
                kind = st.selectbox("Issue", ISSUE_TYPES)
                note = st.text_input("Details (optional)", max_chars=300)
                if st.form_submit_button("Send report"):
                    if save_question_feedback(q, kind, note):
                        st.success("Report saved. Thank you.")
                    else:
                        st.error("Report could not be saved.")


def question_card(q, number, prefix, in_cart):
    with st.container(border=True, key=f"card_{prefix}_{q['uid']}"):
        left, right = st.columns([4.6, 1.0])
        left.markdown(f"**#{number}** | `{q['grade']}` | **{q['chapter']}** | _{q['difficulty']}_")
        right.button("✓ Added" if in_cart else "+ Add", key=f"{prefix}_add_{q['uid']}", disabled=in_cart,
                     on_click=add_to_cart, args=([q],), width="stretch")
        st.markdown(screen_math(q["question"]))
        if q["options"]:
            columns = st.columns(2)
            for i, option in enumerate(q["options"]):
                label = chr(65 + i) if i < 26 else str(i + 1)
                columns[i % 2].markdown(f"**({label})** {screen_math(option)}")
        if q["answer"] or q["solution"]:
            with st.expander("View Answer & Solution"):
                if q["answer"]:
                    st.markdown(f"**Answer:** {screen_math(q['answer'])}")
                if q["solution"]:
                    st.markdown(f"**Solution:** {screen_math(q['solution'])}")
        feedback_controls(q, prefix)


def keep_valid(key, options):
    if st.session_state.get(key) not in options:
        st.session_state[key] = options[0]


def render_tab(label, prefix, items):
    c1, c2, c3, c4 = st.columns([1.2, 1.6, 1.2, 2.0])
    keep_valid(f"{prefix}_grade", GRADES)
    grade = c1.selectbox("Grade (1-12)", GRADES, key=f"{prefix}_grade")
    scoped = items if grade == "All Grades" else [q for q in items if q["grade"] == grade]

    chapters = ["All Chapters"] + sorted({q["chapter"] for q in scoped})
    keep_valid(f"{prefix}_chapter", chapters)
    chapter = c2.selectbox("Chapter / Topic", chapters, key=f"{prefix}_chapter")
    if chapter != "All Chapters":
        scoped = [q for q in scoped if q["chapter"] == chapter]

    levels = ["All Levels"] + sorted({q["difficulty"] for q in scoped})
    keep_valid(f"{prefix}_diff", levels)
    level = c3.selectbox("Difficulty", levels, key=f"{prefix}_diff")
    if level != "All Levels":
        scoped = [q for q in scoped if q["difficulty"] == level]

    keyword = c4.text_input("Search Keyword", placeholder="Search topic, formula, or keyword...",
                            key=f"{prefix}_kw").strip().lower()
    if keyword:
        scoped = [q for q in scoped if keyword in q["search"]]

    b1, b2, b3 = st.columns([2.3, 1.4, 1.3], vertical_alignment="bottom")
    b1.success(f"**{label}**: **{len(scoped):,}** matching questions (Total in tab: **{len(items):,}**)")
    b2.button("⚡ Quick-Pick 5 Problems", key=f"{prefix}_qp5", on_click=add_to_cart, args=(scoped, 5),
              disabled=not scoped, width="stretch")
    keep_valid(f"{prefix}_pp", PAGE_SIZES)
    per_page = b3.selectbox("Show", PAGE_SIZES, key=f"{prefix}_pp")

    if not scoped:
        st.warning("No questions match this filter combination. Select All Grades or clear the search box.")
        return

    page_key, signature_key = f"{prefix}_page", f"{prefix}_signature"
    signature = f"{grade}|{chapter}|{level}|{keyword}|{per_page}"
    if st.session_state.get(signature_key) != signature:
        st.session_state[signature_key], st.session_state[page_key] = signature, 1
    pages = (len(scoped) - 1) // per_page + 1
    page = min(max(st.session_state.get(page_key, 1), 1), pages)
    st.session_state[page_key] = page

    start = (page - 1) * per_page
    in_cart = {q["uid"] for q in st.session_state.cart}
    for number, q in enumerate(scoped[start:start + per_page], start + 1):
        question_card(q, number, prefix, q["uid"] in in_cart)

    p1, p2, p3 = st.columns([1, 2, 1], vertical_alignment="center")
    p1.button("← Previous", key=f"{prefix}_prev", disabled=page <= 1,
              on_click=change_page, args=(page_key, -1), width="stretch")
    p2.markdown(f"<div style='text-align:center'>Page <b>{page}</b> of <b>{pages:,}</b></div>",
                unsafe_allow_html=True)
    p3.button("Next →", key=f"{prefix}_next", disabled=page >= pages,
              on_click=change_page, args=(page_key, 1), width="stretch")


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------
def main():
    st.set_page_config(page_title=f"Math Perfect Studio | {SITE}", page_icon="📐", layout="wide")
    st.markdown(CSS, unsafe_allow_html=True)
    init_state()
    all_questions, by_tab, bad_files = load_all_questions()

    sidebar()  # runs first so that an uploaded logo appears in the header immediately
    render_header(current_logo())
    if st.session_state.is_admin:
        admin_panel(bad_files)

    columns = st.columns(4)
    columns[0].metric("Total Questions", f"{len(all_questions):,}")
    for i, tab_name in enumerate(TABS, 1):
        columns[i].metric(f"{i}. {tab_name}", f"{len(by_tab[tab_name]):,}")

    if not all_questions:
        st.error("No questions found. Put your JSON question banks in this folder, for example in data/.")
        return

    containers = st.tabs([f"{i}. {name}" for i, name in enumerate(TABS, 1)], key="main_tabs", on_change="rerun")
    for container, name, prefix in zip(containers, TABS, TAB_PREFIXES):
        if container.open:  # draw only the visible tab, which keeps the page fast
            with container:
                render_tab(name, prefix, by_tab[name])


if __name__ == "__main__":
    main()
