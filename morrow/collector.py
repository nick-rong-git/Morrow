"""Collect the current server study queue, acknowledging cards only after durable caching."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import closing, contextmanager
from datetime import datetime
import hashlib
from html import escape
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
import time

from .audio import AudioEngine
from .client import MorrowClient
from .config import Config
from .pdf_export import ExportOptions, ROOT, export_pdf


CARD_FIELDS = (
    "id", "voc_id", "spelling", "phonetic_us", "phonetic_uk", "hyphenation",
    "interpretation", "interpretations", "interp_tags", "phrases", "notes",
    "speeches", "audio_us", "audio_uk",
)


class CollectionError(Exception):
    pass


def _atomic_write(path, data):
    path = Path(path)
    pending = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            pending = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


class CollectionStore:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        (self.directory / "audio").mkdir(exist_ok=True)
        self.db_path = self.directory / "collection.db"
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.executescript(
                "CREATE TABLE IF NOT EXISTS cards (position INTEGER PRIMARY KEY AUTOINCREMENT, "
                "spelling TEXT UNIQUE NOT NULL, card TEXT NOT NULL, audio TEXT NOT NULL DEFAULT '{}');"
                "CREATE TABLE IF NOT EXISTS attempts (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "card_id TEXT NOT NULL, spelling TEXT NOT NULL, before_finished INTEGER, "
                "state TEXT NOT NULL, created TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY,value TEXT NOT NULL);"
            )

    @contextmanager
    def exclusive(self, lock_path=None):
        # Hold an OS lock for the whole run, including audio and network awaits.
        # A DB transaction alone cannot prevent two collectors from judging twice.
        lock_path = Path(lock_path) if lock_path else self.directory / ".collector.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as stream:
            stream.seek(0, 2)
            if stream.tell() == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            locked = False
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError:
                raise CollectionError("该批次正被另一个采集进程使用。") from None
            try:
                yield
            finally:
                if locked:
                    stream.seek(0)
                    if os.name == "nt":
                        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _save_card(conn, word):
        if not word.get("id") or not str(word.get("spelling") or "").strip():
            raise CollectionError("词卡缺少单词 ID 或拼写，已停止。")
        payload = {key: word[key] for key in CARD_FIELDS if key in word}
        previous = conn.execute("SELECT card FROM cards WHERE spelling=?", (word["spelling"].strip().casefold(),)).fetchone()
        if previous:
            previous = json.loads(previous[0])
            for key in CARD_FIELDS:
                if not payload.get(key) and previous.get(key):
                    payload[key] = previous[key]
        conn.execute(
            "INSERT INTO cards(spelling,card) VALUES (?,?) ON CONFLICT(spelling) DO UPDATE SET card=excluded.card",
            (word["spelling"].strip().casefold(), json.dumps(payload, ensure_ascii=False)),
        )

    def save_card(self, word):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            self._save_card(conn, word)

    def assets(self, spelling):
        with closing(sqlite3.connect(self.db_path)) as conn:
            row = conn.execute("SELECT audio FROM cards WHERE spelling=?", (spelling.strip().casefold(),)).fetchone()
        return json.loads(row[0]) if row else {}

    def save_assets(self, spelling, assets):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("UPDATE cards SET audio=? WHERE spelling=?", (json.dumps(assets), spelling.strip().casefold()))

    def local_audio(self, asset):
        path = (self.directory / asset["path"]).resolve()
        if not path.is_relative_to(self.directory / "audio"):
            raise CollectionError("缓存中的音频路径无效。")
        if not AudioEngine._is_mp3(str(path)):
            return None
        if hashlib.sha256(path.read_bytes()).hexdigest() != asset["sha256"]:
            return None
        return path

    def import_audio(self, source):
        source = Path(source)
        if not AudioEngine._is_mp3(str(source)):
            raise CollectionError("下载的文件不是有效 MP3，未提交认识。")
        data = source.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        target = self.directory / "audio" / f"{digest}.mp3"
        if not target.exists() or target.read_bytes() != data:
            _atomic_write(target, data)
        return {"path": f"audio/{digest}.mp3", "sha256": digest, "bytes": len(data)}

    def begin_attempt(self, word, progress):
        finished = progress.get("finished")
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            cursor = conn.execute(
                "INSERT INTO attempts(card_id,spelling,before_finished,state,created) VALUES (?,?,?,'pending',?)",
                (str(word["id"]), word["spelling"], finished if type(finished) is int else None, datetime.now().isoformat()),
            )
            return cursor.lastrowid

    def finish_attempt(self, attempt, state, next_word=None):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("UPDATE attempts SET state=? WHERE id=?", (state, attempt))
            # Save the next card returned with the acknowledgment in this same
            # transaction, before downloads, cancellation, or another GET.
            if next_word and next_word.get("id"):
                self._save_card(conn, next_word)

    def reconcile(self, word, progress):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            rows = conn.execute("SELECT id,card_id,before_finished FROM attempts WHERE state IN ('pending','uncertain')").fetchall()
            for attempt, card_id, before in rows:
                if word.get("id") and str(word["id"]) == card_id:
                    # A fresh authoritative snapshot that has not advanced is
                    # evidence this card remains pending. Without a comparable
                    # counter, the earlier send is still ambiguous: stop.
                    finished = progress.get("finished")
                    if type(finished) is int and type(before) is int and finished == before:
                        conn.execute("UPDATE attempts SET state='not_advanced' WHERE id=?", (attempt,))
                        continue
                    raise CollectionError("上次判答结果未确认，服务器仍返回同一个词且无法确认进度未推进。请在墨墨中核对/处理此词后再续采；程序不会盲目重发判答。")
                conn.execute("UPDATE attempts SET state='resynced' WHERE id=?", (attempt,))

    def set_status(self, status, message=""):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            for key, value in (("status", status), ("message", message), ("updated", datetime.now().isoformat())):
                conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))

    def contents(self):
        with closing(sqlite3.connect(self.db_path)) as conn:
            rows = conn.execute("SELECT position,card,audio FROM cards ORDER BY position").fetchall()
            attempts = dict(conn.execute("SELECT state,COUNT(*) FROM attempts GROUP BY state"))
            meta = dict(conn.execute("SELECT key,value FROM meta"))
        return [{**json.loads(card), "position": index, "local_audio": json.loads(audio)}
                for index, (_, card, audio) in enumerate(rows, 1)], attempts, meta

    def export(self):
        words, attempts, meta = self.contents()
        complete, incomplete = [], []
        for word in words:
            assets = word["local_audio"]
            required = {a for a in ("US", "UK") if (word.get("speeches") or {}).get(a) or word.get(f"audio_{a.lower()}")}
            if assets and required.issubset(assets) and all(self.local_audio(asset) is not None for asset in assets.values()):
                complete.append(word)
            else:
                incomplete.append(word["spelling"])
        # A received next card can be saved before we have its audio. Preserve
        # its text too, and explicitly report it as unfinished in the manifest.
        pdf = self.directory / "words.pdf"
        if words:
            export_pdf(words, pdf, title="Morrow 原版学习词卡", options=ExportOptions())
        rows, audio_urls = [], []
        for word in words:
            urls = {accent: (word.get("speeches") or {}).get(accent) or word.get(f"audio_{accent.lower()}") or "" for accent in ("US", "UK")}
            audio_urls.append({"spelling": word["spelling"], "id": word["id"], **urls})
            players = []
            for accent, asset in word["local_audio"].items():
                if self.local_audio(asset) is not None:
                    players.append(f'<label>{escape(accent)}<audio controls preload="none" src="{escape(asset["path"], quote=True)}"></audio></label>')
            note_html = "".join(f'<p>{escape(str(n.get("title") or ""))}<br>{escape(str(n.get("content") or ""))}</p>' for n in word.get("notes", []) if isinstance(n, dict))
            rows.append(f'<article><h2>{word["position"]}. {escape(word["spelling"])}</h2>'
                        f'<p>{escape(str(word.get("interpretation") or ""))}</p>{note_html}'
                        f'{"".join(players) or "<p>仅保存发音地址，音频尚未下载。</p>"}</article>')
        html = ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
                '<title>Morrow 离线发音</title><style>body{font:16px/1.7 system-ui;margin:32px auto;padding:0 20px;max-width:900px;color:#234}'
                'article{border-top:1px solid #acd;padding:16px 0}h2{color:#278e7e}p{white-space:pre-wrap}label{display:inline-flex;gap:12px;align-items:center;margin:8px 24px 8px 0}audio{width:260px}</style>'
                f'<h1>Morrow 离线发音</h1><p>词卡 {len(words)} · 音频完整 {len(complete)} · 正文见同目录 words.pdf</p>{"".join(rows)}</html>')
        _atomic_write(self.directory / "audio.html", html.encode("utf-8"))
        _atomic_write(self.directory / "audio_urls.json", json.dumps(audio_urls, ensure_ascii=False, indent=2).encode("utf-8"))
        manifest = {"version": 1, **meta, "cards": len(words), "audio_complete": len(complete),
                    "audio_incomplete": incomplete, "attempts": attempts,
                    "audio_urls_file": "audio_urls.json", "audio_urls_cached": sum(bool(w['US'] or w['UK']) for w in audio_urls),
                    "audio_urls_missing": [w['spelling'] for w in audio_urls if not w['US'] and not w['UK']],
                    "notes_present": sum(bool(w.get('notes')) for w in words),
                    "pdf": "words.pdf" if words else None, "audio_player": "audio.html",
                    "words": [{"spelling": w["spelling"], "position": w["position"], "audio": w["local_audio"]} for w in words]}
        _atomic_write(self.directory / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"))
        return manifest


def cache_pronunciations(store, word, engine):
    """Require every advertised US/UK recording to be copied and verified locally."""
    speeches = word.get("speeches") or {}
    urls = {accent: speeches.get(accent) or word.get(f"audio_{accent.lower()}") for accent in ("US", "UK")}
    urls = {accent: url for accent, url in urls.items() if url}
    assets = store.assets(word["spelling"])
    if not urls and not assets:
        raise CollectionError(f"{word['spelling']} 没有服务器提供的英美发音地址，已保留词卡并停止，未提交认识。")
    for accent in sorted(urls.keys() | assets.keys()):
        asset = assets.get(accent)
        if asset and store.local_audio(asset) is not None:
            continue
        url = urls.get(accent)
        source = engine.download_url_if_needed(url) if url else None
        if not source:
            raise CollectionError(f"{word['spelling']} 的 {accent} 发音下载失败，未提交认识；续采会重试下载。")
        assets[accent] = store.import_audio(source)
        store.save_assets(word["spelling"], assets)
    if not assets or not all(store.local_audio(a) is not None for a in assets.values()):
        raise CollectionError("本地音频校验失败，未提交认识。")


async def collect_queue(client, store, engine, *, max_steps=10000, delay=1.0, stop=None, progress=None, audio_mode="download"):
    """Use only the current server queue. No adds, advances, undo, or word removal."""
    if max_steps < 1 or delay < 1:
        raise ValueError("采集次数须大于 0，提交间隔至少 1 秒。")
    if audio_mode not in ("download", "urls"):
        raise ValueError("发音模式须为 download 或 urls。")
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('audio_mode',?)", (audio_mode,))
    attempts = 0
    status, message = "stopped", ""
    active_attempt = None
    try:
        word = await client.get_word()
        if word is None:
            raise CollectionError(client.last_error or "无法取得当前词卡。")
        store.reconcile(word, client.progress)
        repeated, previous_id = 0, None
        while word.get("id"):
            store.save_card(word)
            if stop and stop.is_set():
                message = "已按要求停止，收到的词卡已保存。"
                break
            if attempts >= max_steps:
                status, message = "limited", f"已达到本次 {max_steps} 次判答上限；可用同一目录续采。"
                break
            repeated = repeated + 1 if word["id"] == previous_id else 1
            previous_id = word["id"]
            if repeated > 5:
                raise CollectionError("服务器连续重复返回同一单词，已停止以避免无效判答。")
            started = time.monotonic()
            if audio_mode == "download":
                await asyncio.to_thread(cache_pronunciations, store, word, engine)
            if progress:
                progress(word["spelling"], attempts, client.progress)
            if stop:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
                if stop.is_set():
                    message = "已停止，当前词的文字和发音信息已缓存，尚未提交认识。"
                    break
            else:
                await asyncio.sleep(delay)
            active_attempt = store.begin_attempt(word, client.progress)
            ok = await client.submit_response(
                word_id=word["id"], response="FAMILIAR", study_method="STUDY_EN_CN",
                recall_duration=300, study_duration=max(300, int((time.monotonic() - started) * 1000) - 300),
            )
            if not ok:
                state = "rejected" if client.last_request_rejected else "uncertain"
                store.finish_attempt(active_attempt, state)
                active_attempt = None
                raise CollectionError((client.last_error or "判答失败。") + (" 判答结果未确认，已停止且不会自动重发。" if state == "uncertain" else " 已停止。"))
            next_word = client.last_next_word
            store.finish_attempt(active_attempt, "confirmed", next_word)
            active_attempt = None
            attempts += 1
            word = next_word if next_word is not None else await client.get_word()
            if word is None:
                raise CollectionError(client.last_error or "上一词已确认，但无法取得下一词；可续采。")
        else:
            status, message = "complete", "服务器当前学习队列已完成。"
    except asyncio.CancelledError:
        if active_attempt is not None:
            store.finish_attempt(active_attempt, "uncertain")
        store.set_status("stopped", "采集已中断；发送中的判答如未确认，续采时先核对服务端。")
        raise
    except (CollectionError, OSError, sqlite3.Error) as exc:
        if active_attempt is not None:
            store.finish_attempt(active_attempt, "uncertain")
        status, message = "error", str(exc)
    store.set_status(status, message)
    return {"status": status, "message": message, "confirmed_this_run": attempts}


async def run_connected_collection(config, store, *, max_steps=10000, delay=1.0, stop=None, progress=None, audio_mode="download"):
    if store.contents()[2].get("status") == "complete":
        return {"status": "complete", "message": "此批次已完成，直接使用缓存重新导出。", "confirmed_this_run": 0}
    with store.exclusive(config.config_path.parent / config.data_dir / ".collector-session.lock"):
        client = MorrowClient(config.ws_token, config.rest_token)
        engine = AudioEngine(str(config.config_path.parent / config.data_dir / "audio_cache"))
        try:
            if not await client.connect() or not await client.initialize():
                message = (client.last_error or "学习连接失败。") + " 请在首页 s → 1 更新背词凭证后，用同一目录续采。"
                store.set_status("error", message)
                return {"status": "error", "message": message, "confirmed_this_run": 0}
            return await collect_queue(client, store, engine, max_steps=max_steps, delay=delay, stop=stop, progress=progress, audio_mode=audio_mode)
        finally:
            await client.close()


def collection_main(argv):
    parser = argparse.ArgumentParser(description="顺序缓存当前墨墨学习队列的原版词卡及发音，并真实提交认识。")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--collect", nargs="?", const="", metavar="DIRECTORY", help="采集到此目录；已有批次目录自动续采")
    group.add_argument("--export-collection", type=Path, help="仅从已有批次离线重新生成 PDF 和发音索引")
    parser.add_argument("--yes", action="store_true", help="确认真实提交当前队列的认识判答")
    parser.add_argument("--max-steps", type=int, default=10000)
    parser.add_argument("--delay", type=float, default=1.0)
    parser.add_argument("--audio-mode", choices=["urls", "download"], default="urls", help="urls 仅存英美发音地址（默认）；download 要求原始 MP3 下载成功再判答")
    args = parser.parse_args(argv)
    if args.max_steps < 1 or not 1 <= args.delay <= 60:
        parser.error("--max-steps 必须大于 0，--delay 须为 1 到 60 秒。")
    if args.collect is not None and not args.yes:
        parser.error("该功能会真实提交认识判答。确定采集当前队列时请加 --yes；离线重导出不需要此参数。")
    directory = args.export_collection or args.collect or ROOT / "output/collections" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    directory = Path(directory).resolve()
    if args.export_collection and not (directory / "collection.db").is_file():
        parser.error("目录中不存在 collection.db。")
    try:
        store = CollectionStore(directory)
        with store.exclusive():
            result = None
            try:
                if args.collect is not None:
                    config = Config(ROOT / "config.json")
                    print(f"批次目录：{directory}\n将按服务器当前队列真实提交认识；Ctrl+C 停止。", flush=True)
                    def progress(spelling, done, server_progress):
                        print(f"已确认 {done} 轮 | 已缓存当前词及发音信息：{spelling} | 服务器进度 {server_progress.get('finished','?')}/{server_progress.get('total','?')}", flush=True)
                    result = asyncio.run(run_connected_collection(config, store, max_steps=args.max_steps, delay=args.delay, progress=progress, audio_mode=args.audio_mode))
            except KeyboardInterrupt:
                print("已中断，正在从已保存缓存生成文件。", flush=True)
            finally:
                manifest = store.export()
                print(f"词卡 {manifest['cards']}，发音地址 {manifest['audio_urls_cached']} 词，音频文件完整 {manifest['audio_complete']} 词；PDF：{directory / 'words.pdf' if manifest['pdf'] else '暂无词卡'}\n发音地址清单：{directory / 'audio_urls.json'}", flush=True)
            if result:
                print(result["message"], flush=True)
                if result["status"] == "error":
                    raise SystemExit(1)
    except (OSError, ValueError, sqlite3.Error, CollectionError, ImportError) as exc:
        parser.exit(1, f"采集失败：{exc}\n")
