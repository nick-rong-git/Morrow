"""Offline vocabulary export. No account, network or study mutations are used here."""

from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from html import escape
import json
import os
from pathlib import Path
import re
import sqlite3
import unicodedata
from tempfile import NamedTemporaryFile

from .mnemonics import MnemonicFetcher, NoteFetchError, fill_notes, merge_study_notes, merge_app_notes, report_text


ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class ExportOptions:
    word: bool = True
    meaning: bool = True
    phonetic: bool = True
    mnemonic: bool = True
    examples: str = "both"  # both, en, cn, notes, none
    monochrome: bool = False
    columns: int = 1
    accent: str = "US"


def default_database() -> Path:
    for path in (ROOT / "words.db", ROOT.parent / "StealthVocab/words.db", ROOT.parent / "words.db"):
        if path.is_file():
            return path
    raise FileNotFoundError("未找到本地 words.db，请用 --db 指定词库。")


def _read_db(path):
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def list_books(path):
    with closing(_read_db(path)) as conn:
        return [dict(row) for row in conn.execute(
            "SELECT b.id,b.name,COUNT(w.spelling) AS count FROM book b "
            "LEFT JOIN book_word w ON w.book_id=b.id GROUP BY b.id ORDER BY b.name"
        )]


def load_local_words(path, *, book=None, spellings=None):
    """Read existing StealthVocab dictionaries without modifying their schema or progress."""
    with closing(_read_db(path)) as conn:
        if book:
            rows = conn.execute(
                "SELECT d.* FROM book_word b JOIN dict_word d ON d.spelling=b.spelling "
                "WHERE b.book_id=? ORDER BY b.order_num,b.spelling", (book,)
            )
        else:
            rows = conn.execute("SELECT * FROM dict_word ORDER BY spelling")
        words = []
        wanted = {s.casefold() for s in spellings} if spellings is not None else None
        for row in rows:
            if wanted is not None and row["spelling"].casefold() not in wanted:
                continue
            try:
                examples = json.loads(row["examples"] or "[]")
            except (TypeError, ValueError):
                examples = []
            words.append({
                "spelling": row["spelling"], "interpretation": row["translation"],
                "phonetic_us": row["phonetic_us"] or "", "phonetic_uk": row["phonetic_uk"] or "",
                "phrases": examples if isinstance(examples, list) else [], "notes": [],
            })
    return words


def cache_word(path, word):
    """Persist only displayed learning content, never tokens or judgement/progress state."""
    if not word.get("spelling"):
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = ("spelling", "phonetic_us", "phonetic_uk", "interpretation", "phrases", "notes")
    payload = {key: word[key] for key in fields if key in word}
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS export_words (spelling TEXT PRIMARY KEY, content TEXT NOT NULL)")
        conn.execute("INSERT OR REPLACE INTO export_words VALUES (?,?)", (
            word["spelling"].casefold(), json.dumps(payload, ensure_ascii=False),
        ))


def load_cached_words(path):
    if not Path(path).is_file():
        return []
    with closing(_read_db(path)) as conn:
        return [json.loads(row[0]) for row in conn.execute("SELECT content FROM export_words ORDER BY rowid")]


def _register_fonts():
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    def register_fallbacks():
        font_dir = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
        for name, filename in (("MorrowSymbols", "seguisym.ttf"), ("MorrowKorean", "malgun.ttf")):
            path = font_dir / filename
            if path.is_file() and name not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont(name, str(path)))

    if "MorrowText" in pdfmetrics.getRegisteredFontNames():
        register_fallbacks()
        return
    candidates = [
        os.environ.get("MORROW_PDF_FONT", ""),
        str(Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/msyh.ttc"),
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/System/Library/Fonts/PingFang.ttc",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            try:
                pdfmetrics.registerFont(TTFont("MorrowText", candidate, subfontIndex=0))
                latin = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/arial.ttf"
                pdfmetrics.registerFont(TTFont("MorrowPhonetic", str(latin) if latin.is_file() else candidate, subfontIndex=0))
                register_fallbacks()
                return
            except Exception:
                continue
    raise ValueError("需要含中文和音标的 TrueType 字体。请设置 MORROW_PDF_FONT 为字体路径。")


def export_pdf(words, output, *, title="Morrow 单词本", options=None):
    """Render an atomic PDF with embedded fonts, repeated headings and splittable rows."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import BaseDocTemplate, Frame, LongTable, PageTemplate, Paragraph, TableStyle

    options = options or ExportOptions()
    if options.columns not in (1, 2) or options.examples not in ("both", "en", "cn", "notes", "none"):
        raise ValueError("无效的 PDF 版式选项。")
    # Stable deduplication: repeated learning rounds must not duplicate PDF entries.
    words = list({w["spelling"].casefold(): w for w in words if w.get("spelling")}.values())
    if not words:
        raise ValueError("没有可导出的单词。先正常背词建立缓存，或选择本地词本。")
    _register_fonts()
    from reportlab.pdfbase import pdfmetrics
    primary_glyphs = pdfmetrics.getFont("MorrowText").face.charWidths
    fallback_glyphs = [(name, pdfmetrics.getFont(name).face.charWidths)
                       for name in ("MorrowPhonetic", "MorrowSymbols", "MorrowKorean")
                       if name in pdfmetrics.getRegisteredFontNames()]
    ink = "#222222" if options.monochrome else "#278e7e"
    grid = colors.HexColor("#bbbbbb" if options.monochrome else "#9accc1")
    size = 8 if options.columns == 2 else 9
    style = ParagraphStyle("cell", fontName="MorrowText", fontSize=size, leading=size * 1.55,
                           textColor=colors.HexColor("#444444"), wordWrap="CJK", splitLongWords=True)
    head_style = ParagraphStyle("head", parent=style, textColor=colors.HexColor("#222222"))
    number_style = ParagraphStyle("number", parent=style, alignment=TA_CENTER, textColor=colors.HexColor(ink))

    def text(value):
        # Escape all data: notes and examples may contain literal markup or URLs.
        result = []
        for char in str(value or ""):
            if unicodedata.category(char) == "Cf":
                continue  # Formatting controls have no painted glyph; retain them in the source cache.
            rendered = escape(char)
            if ord(char) not in primary_glyphs:
                for name, glyphs in fallback_glyphs:
                    if ord(char) in glyphs:
                        rendered = f'<font name="{name}">{rendered}</font>'
                        break
            result.append(rendered)
        return "".join(result).replace("\n", "<br/>")

    def para(value):
        return Paragraph(value or "&#160;", style)

    def example_en(sentence, spelling):
        parts = re.split(r"(?<!\w)(" + re.escape(spelling) + r")(?!\w)", str(sentence), flags=re.I)
        return "".join(
            (f'<font color="{ink if options.monochrome else "#db655a"}">{text(p)}</font>'
             if options.word else "________") if i % 2 else text(p)
            for i, p in enumerate(parts)
        )

    headers = ["", "单词 / 释义"]
    if options.mnemonic:
        headers.append("助记")
    if options.examples != "none":
        headers.append("笔记区" if options.examples == "notes" else "例句")
    data = [[Paragraph(text(h), head_style) for h in headers]]
    for index, word in enumerate(words, 1):
        main = []
        if options.word:
            main.append(f'<font color="{ink}" size="{size + 2}">{text(word["spelling"])}</font>')
        if options.phonetic:
            phonetic = word.get("phonetic_uk" if options.accent == "UK" else "phonetic_us") or word.get("phonetic_us") or word.get("phonetic_uk")
            if phonetic:
                main.append(f'<font name="MorrowPhonetic">{text(phonetic)}</font>')
        if options.meaning:
            main.append(text(word.get("interpretation", "")))
        row = [Paragraph(str(index), number_style), para("<br/>".join(main))]
        if options.mnemonic:
            notes = ["<br/>".join(filter(None, (text(n.get("title")), text(n.get("content")))))
                     for n in word.get("notes", []) if isinstance(n, dict)]
            row.append(para("<br/><br/>".join(notes)))
        if options.examples != "none":
            examples = []
            if options.examples == "notes":
                examples = ["____________________<br/><br/>____________________"]
            else:
                for phrase in word.get("phrases", []):
                    if not isinstance(phrase, dict):
                        continue
                    lines = []
                    if options.examples in ("both", "en") and phrase.get("en"):
                        lines.append(example_en(phrase["en"], word["spelling"]))
                    if options.meaning and options.examples in ("both", "cn") and phrase.get("cn"):
                        lines.append(text(phrase["cn"]))
                    if lines:
                        examples.append("<br/>".join(lines))
            row.append(para("<br/><br/>".join(examples)))
        data.append(row)

    margin, gap = 32, 18
    width = (A4[0] - margin * 2 - gap * (options.columns - 1)) / options.columns
    number_width = max(22, pdfmetrics.stringWidth(str(len(words)), "MorrowText", size) + 8)
    available = width - number_width
    shares = [0.30] + ([0.30] if options.mnemonic else []) + ([0.40] if options.examples != "none" else [])
    widths = [number_width] + [available * share / sum(shares) for share in shares]
    frame_height = A4[1] - 84

    class PageTable(LongTable):
        def split(self, availWidth, availHeight):
            # Move ordinary rows to the next frame intact. Only split a row that
            # is taller than an entire frame, preserving even very long notes.
            previous = self.splitInRow
            if availHeight < frame_height - 1:
                self.splitInRow = 0
            try:
                return super().split(availWidth, availHeight)
            finally:
                self.splitInRow = previous

    table = PageTable(data, colWidths=widths, repeatRows=1, splitByRow=1, splitInRow=1,
                      minRowHeights=[22] + [56] * len(words), hAlign="LEFT")
    commands = [
        ("FONTNAME", (0, 0), (-1, -1), "MorrowText"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), .45, grid), ("BOX", (0, 0), (-1, -1), .9, colors.HexColor(ink)),
        ("LEFTPADDING", (0, 0), (-1, -1), 7), ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 8), ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("LEFTPADDING", (0, 0), (0, -1), 2), ("RIGHTPADDING", (0, 0), (0, -1), 2),
        ("BACKGROUND", (0, 0), (1, 0), colors.HexColor("#eeeeee" if options.monochrome else "#a9d8cd")),
    ]
    if options.mnemonic:
        commands.append(("BACKGROUND", (2, 0), (2, 0), colors.HexColor("#eeeeee" if options.monochrome else "#f1ca7e")))
    if options.examples != "none":
        commands.append(("BACKGROUND", (-1, 0), (-1, 0), colors.HexColor("#eeeeee" if options.monochrome else "#e89a7b")))
    table.setStyle(TableStyle(commands))

    def decorate(canvas, doc):
        canvas.saveState()
        canvas.setFont("MorrowText", 10)
        canvas.setFillColor(colors.HexColor(ink))
        canvas.drawString(margin, A4[1] - 25, title[:65])
        canvas.setFont("MorrowText", 8)
        canvas.setFillColor(colors.HexColor("#777777"))
        canvas.drawString(margin, 22, f"Morrow | {len(words)} 词 | {datetime.now():%Y-%m-%d} | 本地生成")
        canvas.drawRightString(A4[0] - margin, 22, str(doc.page))
        canvas.restoreState()

    output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    pending = None
    try:
        with NamedTemporaryFile(dir=output.parent, suffix=".pdf", delete=False) as stream:
            pending = Path(stream.name)
        doc = BaseDocTemplate(str(pending), pagesize=A4, title=title, author="Morrow")
        frames = [Frame(margin + i * (width + gap), 40, width, frame_height,
                        leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
                  for i in range(options.columns)]
        doc.addPageTemplates(PageTemplate(id="vocabulary", frames=frames, onPage=decorate))
        doc.build([table])
        os.replace(pending, output)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)
    return output


def export_main(argv):
    parser = argparse.ArgumentParser(description="本地生成单词 PDF；可选只读查询墨墨自建助记。")
    parser.add_argument("--export-pdf", nargs="?", const="", required=True, metavar="FILE")
    parser.add_argument("--source", choices=["cache", "local"], default="cache")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--book", help="本地词本 ID；省略时导出本地全部词条")
    parser.add_argument("--words", type=Path, help="UTF-8 单词文件，每行一词或短语，从所选数据源中筛选")
    parser.add_argument("--limit", type=int, help="只导出前 N 词")
    parser.add_argument("--title", default="Morrow 单词本")
    parser.add_argument("--monochrome", action="store_true")
    parser.add_argument("--columns", type=int, choices=[1, 2], default=1)
    parser.add_argument("--examples", choices=["both", "en", "cn", "notes", "none"], default="both")
    parser.add_argument("--accent", choices=["US", "UK"], default="US")
    parser.add_argument("--fetch-notes", action="store_true", help="联网按单词补充自己在墨墨创建的助记（不含全部社区助记）")
    parser.add_argument("--maimemo-db", type=Path, help="从已有的可读墨墨 App SQLite 备份按拼写读取原版缓存助记")
    for field in ("word", "meaning", "phonetic", "mnemonic"):
        parser.add_argument(f"--no-{field}", action="store_true")
    args = parser.parse_args(argv)
    try:
        config_path = ROOT / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8-sig")) if config_path.exists() else {}
        data_path = ROOT / (config.get("data_dir") or "data")
        study_cache = load_cached_words(data_path / "export_words.db")
        if args.limit is not None and args.limit < 1:
            raise ValueError("--limit 必须大于 0。")
        if args.source == "local":
            words = load_local_words(args.db or default_database(), book=args.book)
        else:
            # Read config without creating or rewriting it; this command works without login.
            words = study_cache
        if args.words:
            wanted = {s.strip().casefold() for s in args.words.read_text(encoding="utf-8-sig").splitlines() if s.strip()}
            present = {w["spelling"].casefold() for w in words}
            missing = wanted - present
            if missing:
                raise ValueError(f"所选数据源缺少 {len(missing)} 个词：" + ", ".join(sorted(missing)[:8]))
            words = [w for w in words if w["spelling"].casefold() in wanted]
        if args.limit:
            words = words[:args.limit]
        words = merge_study_notes(words, study_cache)
        app_db = args.maimemo_db or (ROOT / config["maimemo_notes_db"] if config.get("maimemo_notes_db") else None)
        if app_db and not args.no_mnemonic:
            words = merge_app_notes(words, app_db)
            print(f"本地/墨墨缓存已有助记 {sum(bool(w.get('notes')) for w in words)}/{len(words)} 词", flush=True)
        if args.fetch_notes and args.no_mnemonic:
            raise ValueError("--fetch-notes 不能与 --no-mnemonic 同时使用。")
        token = str(config.get("rest_token") or "").strip()
        if args.fetch_notes and (not token or token.startswith("YOUR_MAIMEMO_")):
            raise ValueError("尚未配置开放 API 凭证，请在控制台首页 s → 2 配置。")
        if words and token and not args.no_mnemonic:
            fetcher = MnemonicFetcher(token, data_path / "mnemonics.db")
            def progress(done, total, report):
                if args.fetch_notes and (done == 1 or done % 10 == 0 or done == total):
                    print(f"助记查询 {done}/{total}，有内容 {done - report['empty'] - report['failed']} 词", flush=True)
            words, report = fill_notes(words, fetcher, online=args.fetch_notes, progress=progress)
            if args.fetch_notes:
                print(report_text(report), flush=True)
        options = ExportOptions(**{field: not getattr(args, f"no_{field}") for field in ("word", "meaning", "phonetic", "mnemonic")},
                                examples=args.examples, monochrome=args.monochrome, columns=args.columns, accent=args.accent)
        output = args.export_pdf or ROOT / "output/pdf" / f"Morrow-{datetime.now():%Y%m%d-%H%M%S-%f}.pdf"
        result = export_pdf(words, output, title=args.title, options=options)
    except (OSError, ValueError, sqlite3.Error, ImportError, NoteFetchError) as exc:
        parser.exit(1, f"导出失败：{exc}\n")
    print(f"已本地导出 {len(words)} 词：{result}")
