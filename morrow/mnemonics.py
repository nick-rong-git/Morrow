"""Fetch a user's own MaiMemo notes by spelling, without changing study state."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request


BASE_URL = "https://open.maimemo.com/open/api/v1/memo"


class NoteFetchError(Exception):
    def __init__(self, message, *, stop=False):
        super().__init__(message)
        self.stop = stop


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass
class NoteResult:
    notes: list
    source: str  # existing, cache, fetched


def usable_notes(notes):
    return [dict(n) for n in notes or [] if isinstance(n, dict) and str(n.get("content") or "").strip()]


def merge_study_notes(words, cached_words):
    """Prefer the original word's notes, then content obtained during normal study."""
    saved = {w["spelling"].casefold(): usable_notes(w.get("notes")) for w in cached_words if w.get("spelling")}
    return [{**word, "notes": usable_notes(word.get("notes")) or saved.get(word["spelling"].casefold(), [])}
            for word in words]


def load_app_notes(path, spellings):
    """Read actual cached original notes from an accessible MaiMemo SQLite backup.

    NT_TB is used rather than the per-user selection table: the latter may
    contain choices from several accounts. No decryption or device access is
    performed. An app installation template with zero notes returns no content.
    """
    wanted = {spelling.casefold() for spelling in spellings}
    result = {}
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"VOC_TB", "NT_TB"}.issubset(tables):
            raise ValueError("该文件不包含墨墨 VOC_TB、NT_TB 缓存表。")
        for spelling, kind, note in conn.execute(
            'SELECT v.spelling,n.type,n.note FROM NT_TB n JOIN VOC_TB v ON v.id=n.voc_id ORDER BY n.updated_time DESC,n.id'
        ):
            key = str(spelling).casefold()
            if key in wanted and isinstance(note, str) and note.strip():
                entry = {"title": "墨墨缓存 · " + str(kind or "助记"), "content": note, "source": "maimemo-app"}
                notes = result.setdefault(key, [])
                if not any(n["content"] == note for n in notes):
                    notes.append(entry)
    return result


def merge_app_notes(words, path):
    notes = load_app_notes(path, [w["spelling"] for w in words])
    return [{**w, "notes": usable_notes(w.get("notes")) or notes.get(w["spelling"].casefold(), [])} for w in words]


class MnemonicFetcher:
    """Only two documented GET endpoints are allowed. Blank results are cached too.

    The notes endpoint returns notes created by the authenticated user; it is not
    a community/default-note API. Token-scoped caches prevent mixing accounts.
    """

    def __init__(self, token, cache_path, *, clock=time.time, sleep=time.sleep, opener=None):
        self._token = token.strip()
        if not self._token or self._token.startswith("YOUR_MAIMEMO_"):
            raise NoteFetchError("尚未配置开放 API 凭证，请在首页 s → 2 配置。", stop=True)
        self._scope = hashlib.sha256(self._token.encode()).hexdigest()
        self.path = Path(cache_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock, self.sleep = clock, sleep
        self.opener = opener or urllib.request.build_opener(_NoRedirect())
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS mnemonic_cache (scope TEXT, spelling TEXT, notes TEXT NOT NULL, checked REAL NOT NULL, PRIMARY KEY(scope,spelling))")
            conn.execute("CREATE TABLE IF NOT EXISTS mnemonic_requests (scope TEXT, at REAL)")
            conn.execute("CREATE INDEX IF NOT EXISTS mnemonic_requests_time ON mnemonic_requests(scope,at)")

    def _cached(self, spelling):
        with closing(sqlite3.connect(self.path)) as conn:
            row = conn.execute("SELECT notes,checked FROM mnemonic_cache WHERE scope=? AND spelling=?", (self._scope, spelling)).fetchone()
        if row:
            notes = json.loads(row[0])
            ttl = 24 * 3600 if notes else 6 * 3600
            if self.clock() - row[1] < ttl:
                return notes
        return None

    def _pace(self):
        # Persist request times across runs. Space requests beyond the published
        # short windows and stop at 2,000 requests per rolling five hours.
        now = self.clock()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("DELETE FROM mnemonic_requests WHERE at<?", (now - 5 * 3600,))
            count, last = conn.execute("SELECT COUNT(*),MAX(at) FROM mnemonic_requests WHERE scope=?", (self._scope,)).fetchone()
            if count >= 2000:
                raise NoteFetchError("本工具已达到五小时 2000 次请求预算，请稍后继续；已完成的结果已缓存。", stop=True)
            delay = max(0, 1.6 - (now - last)) if last is not None else 0
            if delay:
                self.sleep(delay)
            conn.execute("INSERT INTO mnemonic_requests VALUES (?,?)", (self._scope, self.clock()))

    def _get(self, endpoint, params):
        if endpoint not in ("vocabulary", "notes"):
            raise ValueError("不支持的助记查询接口")
        self._pace()
        url = f"{BASE_URL}/{endpoint}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
        req.add_unredirected_header("Authorization", f"Bearer {self._token}")
        try:
            with self.opener.open(req, timeout=10) as response:
                if response.geturl() != url:
                    raise NoteFetchError("查询接口发生重定向，已停止。", stop=True)
                payload = json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise NoteFetchError("开放 API 凭证失效或缺少权限，请在首页 s → 2 更新。", stop=True) from None
            if exc.code == 429:
                raise NoteFetchError("墨墨接口触发频控，已停止；稍后重试可复用已完成的缓存。", stop=True) from None
            if 300 <= exc.code < 400:
                raise NoteFetchError("查询接口发生重定向，已停止。", stop=True) from None
            raise NoteFetchError(f"助记查询失败（HTTP {exc.code}）。") from None
        except (OSError, ValueError):
            # Do not surface server bodies, request URLs, or credentials.
            raise NoteFetchError("助记查询网络失败或响应不是有效 JSON。") from None
        if not isinstance(payload, dict) or payload.get("success") is False:
            raise NoteFetchError("墨墨未返回成功的查询结果。")
        data = payload.get("data", payload)
        if not isinstance(data, dict):
            raise NoteFetchError("助记查询响应格式异常。")
        return data

    def fetch(self, word, *, online=True):
        existing = usable_notes(word.get("notes"))
        if existing:
            return NoteResult(existing, "existing")
        spelling = word["spelling"].strip()
        key = spelling.casefold()
        cached = self._cached(key)
        if cached is not None:
            return NoteResult(cached, "cache")
        if not online:
            return NoteResult([], "cache")
        voc = self._get("vocabulary", {"spelling": spelling}).get("voc")
        if not isinstance(voc, dict) or not voc.get("id"):
            raise NoteFetchError("未找到对应单词 ID。")
        # Never attach a different headword's notes after a fuzzy match.
        if str(voc.get("spelling", "")).strip().casefold() != key:
            raise NoteFetchError("接口返回的拼写与所查单词不同，未采纳该词助记。")
        raw = self._get("notes", {"voc_id": voc["id"]}).get("notes")
        if not isinstance(raw, list) or any(not isinstance(n, dict) or not isinstance(n.get("note"), str) for n in raw):
            raise NoteFetchError("助记列表格式异常，未缓存本次结果。")
        notes = [{"title": "墨墨自建 · " + str(n.get("note_type") or "助记").strip(),
                  "content": n["note"], "source": "maimemo-own"}
                 for n in raw if n.get("status") != "DELETED" and n["note"].strip()]
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO mnemonic_cache VALUES (?,?,?,?)",
                         (self._scope, key, json.dumps(notes, ensure_ascii=False), self.clock()))
        return NoteResult(notes, "fetched")


def fill_notes(words, fetcher, *, online=False, progress=None):
    """Return enriched copies plus explicit empty/failure counts; never alter inputs."""
    result, report = [], {"existing": 0, "cache": 0, "fetched": 0, "empty": 0, "failed": 0, "error": ""}
    stopped = False
    for index, word in enumerate(words, 1):
        try:
            found = fetcher.fetch(word, online=online and not stopped)
            if stopped and not found.notes:
                report["failed"] += 1
            else:
                report[found.source] += 1
                if not found.notes:
                    report["empty"] += 1
            result.append({**word, "notes": found.notes})
        except NoteFetchError as exc:
            report["failed"] += 1
            report["error"] = str(exc)
            stopped = stopped or exc.stop
            result.append(dict(word))
        if progress:
            progress(index, len(words), report)
    return result, report


def report_text(report):
    return (f"助记：已有 {report['existing']} 词，查询/缓存命中 {report['fetched'] + report['cache'] - report['empty']} 词，"
            f"无可用助记 {report['empty']} 词，未完成 {report['failed']} 词。" + (" " + report["error"] if report["error"] else ""))
