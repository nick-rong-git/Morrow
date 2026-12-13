import hashlib
from contextlib import closing
import importlib.util
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from morrow.pdf_export import ExportOptions, cache_word, export_pdf, load_cached_words, load_local_words


class SourceTests(unittest.TestCase):
    def test_cache_only_stores_learning_content_and_replaces_duplicates(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "cache.db"
            cache_word(path, {"spelling": "Trip", "interpretation": "旅行", "ws_token": "secret", "progress": {"finished": 10}})
            cache_word(path, {"spelling": "trip", "interpretation": "绊倒", "phrases": []})
            self.assertEqual(load_cached_words(path), [{"spelling": "trip", "interpretation": "绊倒", "phrases": []}])
            self.assertNotIn(b"secret", path.read_bytes())

    def test_source_database_and_progress_are_unchanged(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "words.db"
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.executescript("CREATE TABLE dict_word(spelling,translation,phonetic_us,phonetic_uk,examples);"
                                   "CREATE TABLE book_word(book_id,spelling,order_num);"
                                   "CREATE TABLE user_study_progress(spelling,review_count);")
                conn.executemany("INSERT INTO dict_word VALUES (?,?,?,?,?)", [
                    ("trip", "旅行", "trɪp", "", json.dumps([{"en": "A trip.", "cn": "一次旅行。"}])),
                    ("apple", "苹果", "", "", "[]"),
                ])
                conn.executemany("INSERT INTO book_word VALUES (?,?,?)", [("mine", "trip", 1), ("mine", "apple", 0)])
                conn.execute("INSERT INTO user_study_progress VALUES ('trip',7)")
            before = hashlib.sha256(path.read_bytes()).digest()
            with patch("socket.socket", side_effect=AssertionError("Export must remain offline")):
                words = load_local_words(path, book="mine")
            self.assertEqual([w["spelling"] for w in words], ["apple", "trip"])
            self.assertEqual(words[1]["phrases"][0]["cn"], "一次旅行。")
            self.assertEqual(before, hashlib.sha256(path.read_bytes()).digest())
            missing = Path(tmp) / "absent.db"
            with self.assertRaises(sqlite3.OperationalError):
                load_local_words(missing)
            self.assertFalse(missing.exists())


@unittest.skipUnless(importlib.util.find_spec("pypdf"), "PDF extraction checks need optional pypdf")
class PdfTests(unittest.TestCase):
    def test_long_notes_escape_markup_paginate_and_preserve_final_content(self):
        from pypdf import PdfReader
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "long.pdf"
            words = [{"spelling": "trip", "phonetic_us": "trɪp", "interpretation": "旅行 <>&",
                      "notes": [{"title": "联想", "content": "笔记长内容。" * 700 + "END_OF_NOTE"}],
                      "phrases": [{"en": "A trip & <test>.", "cn": "一次旅行。"}]}]
            with patch("socket.socket", side_effect=AssertionError("Export must remain offline")):
                export_pdf(words, path)
            reader = PdfReader(path)
            text = "".join(p.extract_text() for p in reader.pages)
            self.assertGreater(len(reader.pages), 1)
            self.assertIn("END_OF_NOTE", text)
            self.assertIn("一次旅行", text)
            self.assertIn("<test>", text)

    def test_double_column_hidden_content_deduplication_and_monochrome(self):
        from pypdf import PdfReader
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "hidden.pdf"
            word = {"spelling": "secretword", "interpretation": "私密释义", "phrases": [{"en": "A secretword!", "cn": "私密例句"}]}
            export_pdf([word, word], path, options=ExportOptions(word=False, meaning=False, phonetic=False,
                       mnemonic=False, monochrome=True, columns=2))
            text = "".join(p.extract_text() for p in PdfReader(path).pages)
            self.assertNotIn("secretword", text)
            self.assertNotIn("私密", text)
            self.assertIn("________", text)
            self.assertIn("1 词", text)


if __name__ == "__main__":
    unittest.main()
