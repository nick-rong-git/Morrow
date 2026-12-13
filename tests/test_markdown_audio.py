from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from morrow.markdown_audio import AudioCache, create_bundle, make_server, text_id


class MarkdownAudioTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.voices = {'US': 'en-US-JennyNeural', 'UK': 'en-GB-SoniaNeural'}
        self.text = 'A <trip> & return.'
        self.key = text_id(self.text)
        self.catalog = {'version': 1, 'token': 'test-access-key', 'port': 0,
                        'voices': self.voices, 'word_count': 1, 'texts': {self.key: self.text}}
        (self.root/'audio-catalog.json').write_text(json.dumps(self.catalog), encoding='utf-8')
        self.calls = []

    def synth(self, text, voice, output):
        self.calls.append((text, voice))
        Path(output).write_bytes(b'ID3' + b'x' * 600)

    def server(self, synth=None):
        server = make_server(self.root, synthesizer=synth or self.synth)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        def close():
            server.shutdown()
            server.server_close()
            worker.join(timeout=3)
        self.addCleanup(close)
        return f'http://127.0.0.1:{server.server_port}/test-access-key'

    def test_concurrent_requests_generate_once_and_cached_file_needs_no_network(self):
        cache = AudioCache(self.root, self.catalog, self.synth)
        with ThreadPoolExecutor(max_workers=4) as pool:
            paths = list(pool.map(lambda _: cache.get('US', self.key), range(4)))
        self.assertEqual(len(set(paths)), 1)
        self.assertEqual(self.calls, [(self.text, self.voices['US'])])
        cache.synthesizer = lambda *args: self.fail('A cached recording must not be regenerated')
        self.assertTrue(cache.get('US', self.key).is_file())

    def test_voice_selection_is_exact_and_failure_never_uses_another_provider(self):
        cache = AudioCache(self.root, self.catalog, self.synth)
        cache.get('UK', self.key)
        self.assertEqual(self.calls[0][1], 'en-GB-SoniaNeural')
        def fail(*args):
            raise RuntimeError('provider failed')
        cache.synthesizer = fail
        with self.assertRaises(RuntimeError):
            cache.get('US', self.key)
        self.assertFalse(cache.path('US', self.key).exists())
        with self.assertRaises(KeyError):
            cache.get('US', '../not-in-catalog')

    def test_head_is_lazy_and_audio_range_can_be_played_and_seeked(self):
        base = self.server()
        url = f'{base}/audio/US/{self.key}.mp3'
        with urlopen(Request(url, method='HEAD')) as response:
            self.assertEqual(response.status, 200)
        self.assertEqual(self.calls, [])
        with urlopen(Request(url, headers={'Range': 'bytes=0-20'})) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(len(response.read()), 21)
            self.assertEqual(response.headers['Content-Range'], 'bytes 0-20/603')
        with urlopen(Request(url, headers={'Range': 'bytes=-12'})) as response:
            self.assertEqual(len(response.read()), 12)
        with self.assertRaises(HTTPError) as error:
            urlopen(Request(url, headers={'Range': 'bytes=9999-'}))
        self.assertEqual(error.exception.code, 416)
        self.assertEqual(len(self.calls), 1)

    def test_unknown_catalog_entries_bad_host_and_bad_access_key_are_rejected(self):
        base = self.server()
        for url in [base+'/audio/US/'+'0'*64+'.mp3', base.replace('test-access-key','wrong')+'/health']:
            with self.assertRaises(HTTPError) as error:
                urlopen(url)
            self.assertEqual(error.exception.code, 404)
        with self.assertRaises(HTTPError) as error:
            urlopen(Request(base+'/health', headers={'Host': 'other.example'}))
        self.assertEqual(error.exception.code, 403)
        self.assertEqual(self.calls, [])

    def test_american_only_catalog_rejects_british_routes(self):
        self.catalog['voices'] = {'US': self.voices['US']}
        (self.root/'audio-catalog.json').write_text(json.dumps(self.catalog), encoding='utf-8')
        base = self.server()
        with self.assertRaises(HTTPError) as error:
            urlopen(f'{base}/play/UK/{self.key}')
        self.assertEqual(error.exception.code, 404)
        self.assertEqual(self.calls, [])

    def test_only_one_audio_service_can_listen_on_the_same_port(self):
        base = self.server()
        self.catalog['port'] = int(base.split(':')[2].split('/')[0])
        (self.root/'audio-catalog.json').write_text(json.dumps(self.catalog), encoding='utf-8')
        with self.assertRaises(OSError):
            make_server(self.root, synthesizer=self.synth)

    def test_play_page_escapes_example_text_and_media_failures_are_explicit(self):
        def fail(*args):
            raise RuntimeError('private detail')
        base = self.server(fail)
        with urlopen(f'{base}/play/UK/{self.key}') as response:
            html = response.read().decode()
        self.assertIn('A &lt;trip&gt; &amp; return.', html)
        with self.assertRaises(HTTPError) as error:
            urlopen(f'{base}/audio/UK/{self.key}.mp3')
        self.assertEqual(error.exception.code, 503)
        self.assertNotIn('private detail', error.exception.read().decode())

    def test_export_preserves_both_examples_and_notes_and_valid_obsidian_navigation(self):
        source = self.root/'source'
        source.mkdir()
        words = [
            {'spelling': 'trip?', 'interpretation': '旅行', 'notes': [{'title': '原文', 'content': '<script>[[text]]</script>'}],
             'phrases': [{'en': self.text, 'cn': '一次旅行。'}, {'en': 'A second example.', 'cn': '第二句。'}]},
            {'spelling': 'CON', 'interpretation': '测试', 'notes': [], 'phrases': []},
        ]
        with closing(sqlite3.connect(source/'collection.db')) as conn, conn:
            conn.execute('CREATE TABLE cards(position,card)')
            conn.executemany('INSERT INTO cards VALUES (?,?)', [(i,json.dumps(w)) for i,w in enumerate(words)])
        before=(source/'collection.db').read_bytes()
        destination=self.root/'bundle'
        result=create_bundle(source,destination)
        self.assertEqual((result['word_count'],result['example_count']), (2,2))
        notes=list((destination/'单词').glob('*.md'))
        self.assertEqual(len(notes),2)
        first=(destination/'单词'/'morrow-0001-trip_.md').read_text(encoding='utf-8')
        self.assertIn(self.key,first)
        self.assertIn('第二句',first)
        self.assertIn('\\<script\\>\\[\\[text\\]\\]\\</script\\>',first)
        self.assertIn('[[单词/morrow-0002-CON|下一个 →]]',first)
        self.assertNotIn('<audio controls',first)
        self.assertEqual(first.count('/play/US/'),3)
        self.assertNotIn('/UK/',first)
        self.assertEqual(result['voices'],{'US':'en-US-JennyNeural'})
        self.assertNotIn('<table',first)
        self.assertIn('单词 / 释义',first)
        self.assertIn('| 1 | [**trip?** ▶]',first)
        self.assertEqual((source/'collection.db').read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
