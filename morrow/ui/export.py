"""Interactive local PDF export, separate from the online learning client."""

import asyncio
from datetime import datetime
import sqlite3

from rich.text import Text

from .views import _ask
from ..pdf_export import (
    ExportOptions, default_database, export_pdf, list_books, load_cached_words, load_local_words,
)
from ..mnemonics import MnemonicFetcher, NoteFetchError, merge_study_notes, merge_app_notes, report_text


async def show_export_modal(console, config):
    console.clear()
    console.print(Text("  PDF 导出 · 本地排版，可选查询自建助记", style="bold #50fa7b"))
    console.print(Text("  1 控制台学习缓存（从启用此功能后积累）\n  2 本地词本\n  回车返回"))
    source = (await _ask(console, "  选择数据源", default="", show_default=False)).strip()
    if source not in ("1", "2"):
        return ""
    try:
        if source == "1":
            words = await asyncio.to_thread(load_cached_words, config.config_path.parent / config.data_dir / "export_words.db")
            title = "Morrow 控制台学习词条"
        else:
            db = default_database()
            books = await asyncio.to_thread(list_books, db)
            for index, book in enumerate(books, 1):
                console.print(Text(f"  {index}  {book['name']}  ({book['count']} 词)"))
            choice = (await _ask(console, "  词本编号（回车取消）", default="", show_default=False)).strip()
            if not choice.isdigit() or not 1 <= int(choice) <= len(books):
                return "已取消导出。"
            book = books[int(choice) - 1]
            title = book["name"]
            words = await asyncio.to_thread(load_local_words, db, book=book["id"])
        if not words:
            return "没有可导出的词条。先正常背词建立缓存，或选择本地词本。"
        console.print(Text(f"  共 {len(words)} 词。缺少的助记、例句将留空。"))
        count = (await _ask(console, "  导出前多少词（回车全部，q 取消）", default="", show_default=False)).strip()
        if count.lower() == "q":
            return "已取消导出。"
        if count:
            if not count.isdigit() or int(count) < 1:
                return "数量必须为正整数。"
            words = words[:int(count)]
        content = (await _ask(console, "  内容：1 单词 2 释义 3 音标 4 助记（填写保留的编号，如 1234）", default="1234")).strip()
        if not content or any(c not in "1234" for c in content):
            return "内容选项请输入 1 到 4 的组合。"
        examples = await _ask(console, "  例句：1 英中 2 英文 3 中文 4 笔记区 5 隐藏", choices=["1", "2", "3", "4", "5"], default="1")
        monochrome = await _ask(console, "  配色：1 彩色 2 黑白", choices=["1", "2"], default="1")
        columns = await _ask(console, "  排版：1 单列 2 双列", choices=["1", "2"], default="1")
        options = ExportOptions(word="1" in content, meaning="2" in content, phonetic="3" in content,
                                mnemonic="4" in content, examples={"1": "both", "2": "en", "3": "cn", "4": "notes", "5": "none"}[examples],
                                monochrome=monochrome == "2", columns=int(columns), accent=config.accent)
        data_path = config.config_path.parent / config.data_dir
        study_cache = await asyncio.to_thread(load_cached_words, data_path / "export_words.db")
        words = merge_study_notes(words, study_cache)
        if options.mnemonic and config.get("maimemo_notes_db"):
            words = await asyncio.to_thread(merge_app_notes, words, config.config_path.parent / config.get("maimemo_notes_db"))
        summary = ""
        if options.mnemonic:
            console.print(Text("  开放 API 只能读取你自己创建的助记；学习缓存优先保留。"))
            mode = await _ask(console, "  助记：1 联网补充自建助记 2 仅用已有缓存", choices=["1", "2"], default="1")
            if not config.rest_token:
                console.print(Text("  未配置开放 API 凭证，使用现有内容；可在首页 s → 2 配置。", style="yellow"))
            else:
                fetcher = MnemonicFetcher(config.rest_token, data_path / "mnemonics.db")
                report = {"existing": 0, "cache": 0, "fetched": 0, "empty": 0, "failed": 0, "error": ""}
                stopped = False
                enriched = []
                for i, word in enumerate(words, 1):
                    try:
                        found = await asyncio.to_thread(fetcher.fetch, word, online=mode == "1" and not stopped)
                        if stopped and not found.notes:
                            report["failed"] += 1
                        else:
                            report[found.source] += 1
                            report["empty"] += not bool(found.notes)
                        enriched.append({**word, "notes": found.notes})
                    except NoteFetchError as exc:
                        report["failed"] += 1
                        report["error"] = str(exc)
                        stopped = stopped or exc.stop
                        enriched.append(word)
                    if mode == "1" and (i == 1 or i % 10 == 0 or i == len(words)):
                        console.print(Text(f"  助记查询 {i}/{len(words)}，有内容 {i - report['empty'] - report['failed']} 词"))
                words = enriched
                summary = report_text(report)
                console.print(Text("  " + summary))
        output = config.config_path.parent / "output/pdf" / f"Morrow-{datetime.now():%Y%m%d-%H%M%S-%f}.pdf"
        console.print(Text("  正在本地排版生成 PDF…"))
        await asyncio.to_thread(export_pdf, words, output, title=title, options=options)
        return f"已导出 {len(words)} 词：{output}" + (f"\n  {summary}" if summary else "")
    except (OSError, ValueError, sqlite3.Error, ImportError, NoteFetchError) as exc:
        return f"导出失败：{exc}"
