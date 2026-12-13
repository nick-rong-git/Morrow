"""Obsidian vocabulary export with on-demand, strictly selected Edge neural voices.

This module is also copied into the exported bundle as a standalone audio server.
It never imports the learning client or submits any study judgments.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
from datetime import datetime
import hashlib
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sqlite3
import sys
from tempfile import NamedTemporaryFile
import threading
from urllib.parse import urlsplit
from urllib.request import urlopen


VERSION = 1


def text_id(text):
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def valid_mp3(path):
    try:
        with Path(path).open("rb") as stream:
            head = stream.read(4)
            length = stream.seek(0, 2)
        return length > 200 and (head.startswith(b"ID3") or (len(head) == 4 and head[0] == 255 and head[1] & 0xE0 == 0xE0))
    except OSError:
        return False


def atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            pending = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, path)
    finally:
        if pending:
            pending.unlink(missing_ok=True)


def md_text(value):
    value = str(value or "")
    value = re.sub(r"([\\`*_\[\]<>#|])", r"\\\1", value)
    return value.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "  \n")


def read_collection(path):
    path = Path(path).resolve()
    database = path / "collection.db"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
        words = [json.loads(row[0]) for row in conn.execute("SELECT card FROM cards ORDER BY position")]
    if not words:
        raise ValueError("该批次没有可转换的词卡。")
    return words


def create_bundle(collection, destination, *, port=8766):
    from .obsidian_table import create_table_bundle
    return create_table_bundle(collection, destination, port=port)


class AudioCache:
    def __init__(self, bundle, catalog, synthesizer=None):
        self.bundle = Path(bundle).resolve()
        self.catalog = catalog
        self.synthesizer = synthesizer or self._edge_synthesize
        self._lock = threading.Lock()
        self._jobs = {}
        self._slots = threading.BoundedSemaphore(2)

    @staticmethod
    def _edge_synthesize(text, voice, output):
        import edge_tts
        async def generate():
            await asyncio.wait_for(edge_tts.Communicate(text, voice).save(str(output)), timeout=35)
        asyncio.run(generate())

    def path(self, accent, key):
        if accent not in self.catalog['voices'] or key not in self.catalog['texts']:
            raise KeyError("Unknown recording")
        return self.bundle / "audio" / accent / f"{key}.mp3"

    def get(self, accent, key):
        target = self.path(accent, key)
        with self._lock:
            lock = self._jobs.setdefault((accent, key), threading.Lock())
        with lock:
            if valid_mp3(target):
                return target
            target.parent.mkdir(parents=True, exist_ok=True)
            if not self._slots.acquire(timeout=40):
                raise RuntimeError("Too many audio requests; retry shortly")
            pending = None
            try:
                with NamedTemporaryFile(dir=target.parent, suffix=".mp3", delete=False) as stream:
                    pending = Path(stream.name)
                self.synthesizer(self.catalog['texts'][key], self.catalog['voices'][accent], pending)
                if not valid_mp3(pending):
                    raise RuntimeError("The voice service did not return an MP3")
                os.replace(pending, target)
            finally:
                if pending:
                    pending.unlink(missing_ok=True)
                self._slots.release()
            return target


def make_server(bundle, *, synthesizer=None):
    bundle = Path(bundle).resolve()
    catalog = json.loads((bundle / "audio-catalog.json").read_text(encoding="utf-8"))
    if catalog.get('version') != VERSION or not set(catalog.get('voices', {})) or not set(catalog.get('voices', {})).issubset({'US', 'UK'}):
        raise ValueError("Unsupported audio catalog")
    cache = AudioCache(bundle, catalog, synthesizer)
    prefix = '/' + catalog['token']

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass  # Do not print catalog access keys or sentence text into logs.

        def send_data(self, status, data, content_type, *, extra=()):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Access-Control-Allow-Origin', '*')
            for key, value in extra:
                self.send_header(key, value)
            self.end_headers()
            if self.command != 'HEAD':
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            host = self.headers.get('Host', '').split(':')[0]
            if host not in ('127.0.0.1', 'localhost'):
                self.send_data(403, b'Local access only', 'text/plain')
                return
            path = urlsplit(self.path).path
            if path == prefix + '/health':
                self.send_data(200, json.dumps({'app': 'Morrow markdown audio', 'voices': catalog['voices'],
                                              'word_count': catalog['word_count']}).encode(), 'application/json')
                return
            match = re.fullmatch(re.escape(prefix) + r'/(audio|play)/(US|UK)/([a-f0-9]{64})(\.mp3)?', path)
            if not match or match[3] not in catalog['texts'] or match[2] not in catalog['voices']:
                self.send_data(404, b'Unknown recording', 'text/plain')
                return
            kind, accent, key = match[1], match[2], match[3]
            if kind == 'play':
                text = catalog['texts'][key]
                audio_url = prefix + f'/audio/{accent}/{key}.mp3'
                html = ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
                        '<title>Morrow 发音</title><style>body{font:18px/1.7 system-ui;max-width:700px;margin:60px auto;padding:24px}audio{width:100%}</style>'
                        f'<h1>{escape(text)}</h1><p>{escape(catalog["voices"][accent])} · 与 Morrow 例句相同的微软声线</p>'
                        f'<audio id="voice" controls autoplay src="{audio_url}"></audio><p id="status">首次播放可能需要等待联网生成。若未自动播放，请按 ▶。</p>'
                        '<script>const a=document.querySelector("audio");a.addEventListener("canplay",()=>{document.querySelector("#status").textContent="已就绪；音频已缓存。"});'
                        'a.addEventListener("error",()=>{document.querySelector("#status").textContent="生成失败，请检查发音服务的联网状态后刷新。不会自动换成其他声音。"});a.play().catch(()=>{});</script></html>')
                self.send_data(200, html.encode('utf-8'), 'text/html; charset=utf-8')
                return
            try:
                target = cache.path(accent, key)
                if self.command == 'HEAD' and not valid_mp3(target):
                    self.send_data(200, b'', 'audio/mpeg', extra=[('Cache-Control', 'no-store')])
                    return
                target = cache.get(accent, key)
                data = target.read_bytes()
            except Exception as exc:
                # Error type is diagnostic enough; never switch provider/voice.
                self.send_data(503, ('Microsoft voice unavailable: ' + type(exc).__name__).encode(), 'text/plain', extra=[('Retry-After','3')])
                return
            total = len(data)
            range_header = self.headers.get('Range')
            if range_header:
                interval = re.fullmatch(r'bytes=(\d*)-(\d*)', range_header)
                if not interval or (not interval[1] and not interval[2]):
                    self.send_data(416, b'', 'audio/mpeg', extra=[('Content-Range',f'bytes */{total}')])
                    return
                if interval[1]:
                    start = int(interval[1])
                    end = min(int(interval[2]) if interval[2] else total - 1, total - 1)
                else:
                    start, end = max(0, total - int(interval[2])), total - 1
                if start >= total or start > end:
                    self.send_data(416, b'', 'audio/mpeg', extra=[('Content-Range',f'bytes */{total}')])
                    return
                self.send_data(206, data[start:end+1], 'audio/mpeg', extra=[('Accept-Ranges','bytes'),('Content-Range',f'bytes {start}-{end}/{total}')])
                return
            self.send_data(200, data, 'audio/mpeg', extra=[('Accept-Ranges','bytes'),('Cache-Control','private, max-age=86400')])

    class LocalAudioServer(ThreadingHTTPServer):
        allow_reuse_address = os.name != 'nt'

        def server_bind(self):
            if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    server = LocalAudioServer(('127.0.0.1', catalog['port']), Handler)
    server.daemon_threads = True
    server.audio_cache = cache
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description="将 Morrow 缓存转成可播放发音的 Obsidian Markdown")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--export-markdown', type=Path, metavar='DIRECTORY')
    mode.add_argument('--serve-md-audio', type=Path, metavar='DIRECTORY')
    parser.add_argument('--collection', type=Path)
    parser.add_argument('--port', type=int, default=8766)
    args = parser.parse_args(argv)
    try:
        if args.export_markdown:
            if not args.collection:
                parser.error('导出需要 --collection 指定已有缓存目录。')
            catalog = create_bundle(args.collection, args.export_markdown, port=args.port)
            print(f"已导出 {catalog['word_count']} 词、{catalog['example_count']} 条例句；独立发音文本 {len(catalog['texts'])} 条。")
            print(args.export_markdown.resolve())
        else:
            try:
                server = make_server(args.serve_md_audio)
            except OSError:
                catalog = json.loads((args.serve_md_audio / 'audio-catalog.json').read_text(encoding='utf-8'))
                health_url = f"http://127.0.0.1:{catalog['port']}/{catalog['token']}/health"
                try:
                    with urlopen(health_url, timeout=2) as response:
                        health = json.load(response)
                    if health.get('app') == 'Morrow markdown audio' and all(health.get('voices', {}).get(accent) == voice for accent, voice in catalog['voices'].items()):
                        print('本份资料的发音服务已在运行，可以直接点击播放器。', flush=True)
                        return
                except (OSError, ValueError):
                    pass
                raise
            print(f"Morrow 发音服务已启动：127.0.0.1:{server.server_port}。Ctrl+C 停止。", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                server.server_close()
    except (OSError, ValueError, sqlite3.Error, ImportError) as exc:
        parser.exit(1, f"操作失败：{exc}\n")


if __name__ == '__main__':
    main()
