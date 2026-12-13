from contextlib import closing
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from morrow.mnemonics import MnemonicFetcher, NoteFetchError, fill_notes, load_app_notes, merge_study_notes


class JsonResponse(BytesIO):
    def __init__(self, request, value):
        super().__init__(json.dumps(value).encode())
        self.url = request.full_url

    def geturl(self):
        return self.url


class MnemonicTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name) / "notes.db"
        self.now = 100000
        self.requests = []
        self.opener = Mock()
        self.opener.open.side_effect = self.respond
        self.raw_notes = [{"note_type": "联想", "note": "出门旅行。", "status": "PUBLISHED"}]

    def respond(self, request, timeout):
        self.requests.append(request)
        payload = {"voc": {"id": "voc-trip", "spelling": "trip"}} if urlsplit(request.full_url).path.endswith('/vocabulary') else {"notes": self.raw_notes}
        return JsonResponse(request, {"success": True, "data": payload})

    def fetcher(self, token="test-token"):
        return MnemonicFetcher(token, self.cache, clock=lambda: self.now,
                               sleep=lambda seconds: setattr(self, "now", self.now + seconds), opener=self.opener)

    def test_spelling_lookup_get_only_preserves_original_and_caches_across_runs(self):
        found = self.fetcher().fetch({"spelling": "trip"})
        self.assertEqual(found.notes[0]["content"], "出门旅行。")
        self.assertEqual(found.notes[0]["source"], "maimemo-own")
        self.assertEqual(len(self.requests), 2)
        self.assertTrue(all(r.get_method() == 'GET' and r.data is None for r in self.requests))
        self.assertEqual(parse_qs(urlsplit(self.requests[-1].full_url).query), {"voc_id": ["voc-trip"]})
        self.assertEqual(self.fetcher().fetch({"spelling": "Trip"}).source, "cache")
        self.assertEqual(len(self.requests), 2)
        self.assertNotIn(b"test-token", self.cache.read_bytes())
        self.assertGreaterEqual(self.now, 100001.6)

    def test_empty_notes_are_cached_and_expire_without_becoming_successful_content(self):
        self.raw_notes = []
        self.assertEqual(self.fetcher().fetch({"spelling": "trip"}).notes, [])
        self.fetcher().fetch({"spelling": "trip"})
        self.assertEqual(len(self.requests), 2)
        self.now += 6 * 3600 + 1
        self.fetcher().fetch({"spelling": "trip"})
        self.assertEqual(len(self.requests), 4)

    def test_existing_notes_and_offline_cache_do_not_request_network(self):
        f = self.fetcher()
        f.fetch({"spelling": "trip", "notes": [{"content": "原版学习缓存"}]})
        f.fetch({"spelling": "absent"}, online=False)
        self.assertEqual(self.requests, [])

    def test_credentials_scope_cache_to_each_token(self):
        self.fetcher('first').fetch({"spelling": "trip"})
        self.fetcher('second').fetch({"spelling": "trip"})
        self.assertEqual(len(self.requests), 4)

    def test_auth_rate_limit_and_redirect_stop_without_leaking_tokens(self):
        for code in (401, 403, 429, 302):
            with self.subTest(code=code):
                self.opener.open.side_effect = HTTPError('url', code, 'secret-test-token', {}, None)
                words, report = fill_notes([{"spelling": "trip"}, {"spelling": "apple"}], self.fetcher(), online=True)
                self.assertEqual(report['failed'], 2)
                self.assertNotIn('secret-test-token', report['error'])
                self.assertFalse(any(w.get('notes') for w in words))
                self.assertEqual(self.opener.open.call_count, 1)
                self.opener.open.reset_mock()

    def test_wrong_headword_and_malformed_notes_are_not_cached(self):
        self.opener.open.side_effect = lambda req,timeout: JsonResponse(req, {"voc": {"id": "x", "spelling": "trips"}})
        with self.assertRaises(NoteFetchError):
            self.fetcher().fetch({"spelling": "trip"})
        self.opener.open.side_effect = self.respond
        self.raw_notes = [{"content": "wrong-field"}]
        with self.assertRaises(NoteFetchError):
            self.fetcher().fetch({"spelling": "trip"})
        self.assertIsNone(self.fetcher()._cached('trip'))

    def test_original_learning_cache_is_merged_without_mutating_words(self):
        words = [{"spelling": "Trip", "notes": []}]
        result = merge_study_notes(words, [{"spelling": "trip", "notes": [{"content": "学习页原文"}]}])
        self.assertEqual(result[0]['notes'][0]['content'], '学习页原文')
        self.assertEqual(words[0]['notes'], [])

    def test_app_notes_are_read_by_exact_spelling_without_modifying_backup(self):
        path = Path(self.tmp.name) / 'app.db'
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executescript('CREATE TABLE VOC_TB(id,spelling);CREATE TABLE NT_TB(id,voc_id,type,note,updated_time);'
                               "INSERT INTO VOC_TB VALUES('one','trip');INSERT INTO VOC_TB VALUES('two','trips');"
                               "INSERT INTO NT_TB VALUES('n1','one','联想','原版一',1);INSERT INTO NT_TB VALUES('n2','two','联想','复数助记',1);")
        before = path.read_bytes()
        notes = load_app_notes(path, ['TRIP'])
        self.assertEqual(notes['trip'][0]['content'], '原版一')
        self.assertNotIn('trips', notes)
        self.assertEqual(path.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
