"""Batch capture UI. Q requests a graceful stop before the next judgment."""

import asyncio
from datetime import datetime
import sqlite3

from rich.text import Text

from .views import _ask
from ..collector import CollectionStore, CollectionError, run_connected_collection


async def show_collection_modal(console, config, read_key):
    console.clear()
    console.print(Text("  批量采集原版词卡和发音 → PDF", style="bold #50fa7b"))
    console.print(Text("  将对服务器当前学习队列逐词提交「认识」，影响真实学习记录。\n  默认先保存词卡和英美发音地址，不下载音频。\n  完成或停止后生成 PDF 和地址清单；运行时按 q 停止。"))
    root = config.config_path.parent / "output/collections"
    existing = sorted(root.glob("*/collection.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    directory = None
    if existing:
        console.print(Text(f"  最近批次：{existing[0].parent}"))
        choice = await _ask(console, "  1 续采最近批次  2 新建批次  q 返回", choices=["1", "2", "q"], default="q")
        if choice == "q":
            return ""
        if choice == "1":
            directory = existing[0].parent
    confirm = await _ask(console, "  开始自动提交认识并采集？y 开始 / n 返回", choices=["y", "n"], default="n")
    if confirm != "y":
        return ""
    audio_choice = await _ask(console, "  发音：1 只保存地址 2 下载原始 MP3 后再判答", choices=["1", "2"], default="1")
    audio_mode = "urls" if audio_choice == "1" else "download"
    directory = directory or root / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    store = CollectionStore(directory)
    stop = asyncio.Event()

    async def watch_stop():
        try:
            while True:
                if (await read_key()).lower() in ("q", "\x1b"):
                    stop.set()
                    console.print(Text("  正在停止，当前请求处理完即保存和导出…", style="yellow"))
                    return
        except EOFError:
            stop.set()

    task = None
    try:
        with store.exclusive():
            console.print(Text(f"  批次目录：{directory}"))
            task = asyncio.create_task(watch_stop())
            result = None
            try:
                def progress(spelling, count, server_progress):
                    console.print(Text(f"  已确认 {count} 轮 · 当前词卡与发音信息已保存：{spelling} · {server_progress.get('finished','?')}/{server_progress.get('total','?')}"))
                result = await run_connected_collection(config, store, stop=stop, progress=progress, audio_mode=audio_mode)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                console.print(Text("  正在从缓存生成 PDF 和离线发音页…"))
                manifest = store.export()
            return (f"{result['message']}\n  词卡 {manifest['cards']}，发音地址 {manifest['audio_urls_cached']} 词，音频完整 {manifest['audio_complete']} 词。"
                    f"\n  {directory / 'words.pdf' if manifest['pdf'] else directory / 'manifest.json'}\n  发音地址：{directory / 'audio_urls.json'}")
    except (OSError, ValueError, CollectionError, sqlite3.Error, ImportError) as exc:
        return f"采集停止：{exc}。缓存目录：{directory}"
    finally:
        if task and not task.done():
            task.cancel()
