import asyncio
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

from morrow.collector import (
    CollectionError, CollectionStore, cache_pronunciations, collect_queue,
    collection_main, run_connected_collection,
)
from morrow.config import Config


def card(spelling):
    return {"id": spelling + "-id", "spelling": spelling, "phonetic_us": "trɪp",
            "interpretation": "测试释义", "phrases": [{"en": "A trip.", "cn": "一次旅行。"}],
            "notes": [{"title": "测试原文", "content": "服务端返回的文本。"}],
            "speeches": {"US": "https://audio.example/" + spelling + "-us.mp3",
                         "UK": "https://audio.example/" + spelling + "-uk.mp3"}}


class CollectorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = CollectionStore(Path(self.tmp.name) / "batch")
        self.mp3 = Path(self.tmp.name) / "source.mp3"
        self.mp3.write_bytes(b"ID3" + b"a" * 600)
        self.engine = Mock(download_url_if_needed=Mock(return_value=str(self.mp3)))
        self.sleep = patch("morrow.collector.asyncio.sleep", AsyncMock())
        self.sleep.start()
        self.addCleanup(self.sleep.stop)

    def client(self, words):
        words = iter(words)
        first = next(words)
        client = Mock(get_word=AsyncMock(return_value=first), last_next_word=None,
                      progress={"finished": 0, "total": 10}, last_error="", last_request_rejected=False)

        async def submit(**kwargs):
            # This assertion executes at the exact external write boundary.
            cached, _, _ = self.store.contents()
            current = next(w for w in cached if w["id"] == kwargs["word_id"])
            self.assertEqual(set(current["local_audio"]), {"US", "UK"})
            self.assertTrue(all(self.store.local_audio(a).is_file() for a in current["local_audio"].values()))
            self.assertEqual(kwargs["response"], "FAMILIAR")
            client.progress['finished'] += 1
            client.last_next_word = next(words, {})
            return True

        client.submit_response = AsyncMock(side_effect=submit)
        return client

    async def test_cache_before_judgment_preserves_order_and_original_notes(self):
        client = self.client([card('trip'), card('apple'), card('trip')])
        result = await collect_queue(client, self.store, self.engine)
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(client.submit_response.await_count, 3)
        words, attempts, _ = self.store.contents()
        self.assertEqual([w['spelling'] for w in words], ['trip', 'apple'])
        self.assertEqual(words[0]['notes'][0]['content'], '服务端返回的文本。')
        self.assertEqual(attempts, {'confirmed': 3})
        self.assertEqual(self.engine.download_url_if_needed.call_count, 4)
        client.add_words.assert_not_called()

    async def test_urls_only_persists_recordings_before_judgment_without_downloading(self):
        word = card('trip')
        client = self.client([word])
        async def submit(**kwargs):
            cached = self.store.contents()[0][0]
            self.assertEqual(cached['speeches'], word['speeches'])
            self.assertEqual(cached['local_audio'], {})
            self.assertEqual(cached['notes'], word['notes'])
            client.last_next_word = {}
            return True
        client.submit_response.side_effect = submit
        result = await collect_queue(client, self.store, self.engine, audio_mode='urls')
        self.assertEqual(result['status'], 'complete')
        self.engine.download_url_if_needed.assert_not_called()
        with patch('morrow.collector.export_pdf'):
            manifest = self.store.export()
        self.assertEqual(manifest['audio_urls_cached'], 1)
        self.assertEqual(manifest['audio_complete'], 0)
        urls = json.loads((self.store.directory / 'audio_urls.json').read_text(encoding='utf-8'))
        self.assertEqual(urls[0]['US'], word['speeches']['US'])

    async def test_failed_audio_stops_without_judgment_and_can_resume(self):
        client = self.client([card('trip')])
        self.engine.download_url_if_needed.return_value = None
        result = await collect_queue(client, self.store, self.engine)
        self.assertEqual(result['status'], 'error')
        client.submit_response.assert_not_awaited()
        self.assertEqual(len(self.store.contents()[0]), 1)
        self.engine.download_url_if_needed.return_value = str(self.mp3)
        result = await collect_queue(client, self.store, self.engine)
        self.assertEqual(result['status'], 'complete')
        client.submit_response.assert_awaited_once()

    async def test_unconfirmed_send_is_not_retried_on_same_card_after_restart(self):
        client = self.client([card('trip')])
        client.progress = {}
        client.submit_response.side_effect = None
        client.submit_response.return_value = False
        client.last_error = 'timeout'
        result = await collect_queue(client, self.store, self.engine)
        self.assertEqual(result['status'], 'error')
        self.assertEqual(self.store.contents()[1], {'uncertain': 1})
        fresh_store = CollectionStore(self.store.directory)
        result = await collect_queue(client, fresh_store, self.engine)
        self.assertEqual(result['status'], 'error')
        self.assertEqual(client.submit_response.await_count, 1)

    async def test_resume_same_card_only_when_server_counter_proves_it_did_not_advance(self):
        word = card('trip')
        self.store.save_card(word)
        attempt = self.store.begin_attempt(word, {'finished': 5})
        self.store.finish_attempt(attempt, 'uncertain')
        client = self.client([word])
        client.progress['finished'] = 5
        result = await collect_queue(client, self.store, self.engine)
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(self.store.contents()[1], {'confirmed': 1, 'not_advanced': 1})
        client.submit_response.assert_awaited_once()

    async def test_resume_resynchronizes_to_a_different_server_card(self):
        first = card('trip')
        self.store.save_card(first)
        attempt = self.store.begin_attempt(first, {'finished': 0})
        self.store.finish_attempt(attempt, 'uncertain')
        client = self.client([card('apple')])
        result = await collect_queue(client, self.store, self.engine)
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(self.store.contents()[1], {'confirmed': 1, 'resynced': 1})
        self.assertEqual(client.submit_response.call_args.kwargs['word_id'], 'apple-id')

    async def test_response_next_card_is_saved_before_limit_stops(self):
        client = self.client([card('trip'), card('apple')])
        result = await collect_queue(client, self.store, self.engine, max_steps=1)
        self.assertEqual(result['status'], 'limited')
        self.assertEqual([w['spelling'] for w in self.store.contents()[0]], ['trip', 'apple'])
        self.assertEqual(self.store.assets('apple'), {})
        client.submit_response.assert_awaited_once()

    async def test_requesting_stop_during_audio_prevents_next_judgment(self):
        client = self.client([card('trip')])
        stop = asyncio.Event()
        def stop_when_cached(*args):
            stop.set()
        with patch('morrow.collector.cache_pronunciations', stop_when_cached):
            result = await collect_queue(client, self.store, self.engine, stop=stop)
        self.assertEqual(result['status'], 'stopped')
        client.submit_response.assert_not_awaited()

    async def test_cancel_during_submit_preserves_uncertain_attempt(self):
        client = self.client([card('trip')])
        client.submit_response.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await collect_queue(client, self.store, self.engine)
        self.assertEqual(self.store.contents()[1], {'uncertain': 1})

    async def test_completed_batch_does_not_start_another_learning_session(self):
        self.store.set_status('complete')
        config = Config(Path(self.tmp.name) / 'config.json')
        with patch('morrow.collector.MorrowClient') as constructor:
            result = await run_connected_collection(config, self.store)
        self.assertEqual(result['status'], 'complete')
        constructor.assert_not_called()

    async def test_no_automatic_retry_after_explicit_rejection(self):
        client = self.client([card('trip')])
        client.submit_response.side_effect = None
        client.submit_response.return_value = False
        client.last_request_rejected = True
        result = await collect_queue(client, self.store, self.engine)
        self.assertEqual(result['status'], 'error')
        self.assertEqual(self.store.contents()[1], {'rejected': 1})
        client.submit_response.assert_awaited_once()


class CollectionFilesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = CollectionStore(Path(self.tmp.name) / 'batch')
        self.mp3 = Path(self.tmp.name) / 'source.mp3'
        self.mp3.write_bytes(b'ID3' + b'a' * 600)

    def test_partial_audio_is_reported_as_incomplete_and_corruption_is_repaired(self):
        word = card('trip')
        self.store.save_card(word)
        engine = Mock(download_url_if_needed=Mock(side_effect=[str(self.mp3), None]))
        with self.assertRaises(CollectionError):
            cache_pronunciations(self.store, word, engine)
        with patch('morrow.collector.export_pdf'):
            manifest = self.store.export()
        self.assertEqual(manifest['audio_complete'], 0)
        self.assertEqual(manifest['audio_incomplete'], ['trip'])
        engine.download_url_if_needed.side_effect = None
        engine.download_url_if_needed.return_value = str(self.mp3)
        cache_pronunciations(self.store, word, engine)
        first_asset = next(iter(self.store.assets('trip').values()))
        (self.store.directory / first_asset['path']).write_bytes(b'bad')
        cache_pronunciations(self.store, word, engine)
        self.assertTrue(all(self.store.local_audio(a) for a in self.store.assets('trip').values()))

    def test_exported_player_references_real_offline_files_and_pdf_has_original_content(self):
        from pypdf import PdfReader
        word = card('trip')
        self.store.save_card(word)
        cache_pronunciations(self.store, word, Mock(download_url_if_needed=Mock(return_value=str(self.mp3))))
        manifest = self.store.export()
        self.assertEqual(manifest['audio_complete'], 1)
        text = ''.join(p.extract_text() for p in PdfReader(self.store.directory / 'words.pdf').pages)
        self.assertIn('服务端返回的文本', text)
        self.assertIn('一次旅行', text)
        player = (self.store.directory / 'audio.html').read_text(encoding='utf-8')
        for asset in manifest['words'][0]['audio'].values():
            self.assertIn(asset['path'], player)
            self.assertTrue((self.store.directory / asset['path']).is_file())

    def test_collection_cli_requires_explicit_write_intent(self):
        with patch('sys.stderr', StringIO()), self.assertRaises(SystemExit) as error:
            collection_main(['--collect', str(self.store.directory)])
        self.assertEqual(error.exception.code, 2)

    def test_exclusive_lock_prevents_two_collectors_on_one_batch(self):
        with self.store.exclusive():
            with self.assertRaises(CollectionError):
                with self.store.exclusive():
                    self.fail('Second collector acquired the same batch')


if __name__ == '__main__':
    unittest.main()
