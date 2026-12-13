import asyncio
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import AsyncMock, Mock, call, patch
from urllib.error import HTTPError

from rich.console import Console

from morrow import cli, clipboard
from morrow import web_login
from morrow.audio import AudioEngine
from morrow.client import (
    EV_SYSTEM_PING,
    EV_SYSTEM_READY,
    EV_WEBSTUDY_GET_WORD,
    EV_WEBSTUDY_INIT_STUDY,
    EV_WEBSTUDY_SUBMIT_RESPONSE,
    MorrowClient,
    _dec_varint,
    _decode_message,
    _enc_bool,
    _enc_bytes,
    _enc_int32,
    _enc_string,
    encode_envelope,
    parse_envelope,
)
from morrow.config import Config
from morrow.ui import views
from morrow.ui.cards import render_disguise_answer_panel, render_study_answer_card


def word_data(word_id, finished=0):
    word = _enc_string(1, word_id) + _enc_string(3, word_id)
    phrase = _enc_string(3, f"Example for {word_id}.")
    progress = _enc_int32(1, finished) + _enc_int32(2, 2)
    return _enc_bytes(1, word) + _enc_bytes(3, phrase) + _enc_bytes(22, progress)


class StudySocket:
    def __init__(self, on_request, *, ready=True):
        self.on_request = on_request
        self.incoming = asyncio.Queue()
        self.sent = []
        if ready:
            self.incoming.put_nowait(encode_envelope("server", EV_SYSTEM_READY))

    async def send(self, frame):
        request = parse_envelope(frame)
        self.sent.append(request)
        if request["reply_id"]:
            return
        answer = self.on_request(request)
        if isinstance(answer, Exception):
            self.incoming.put_nowait(answer)
        elif answer is not None:
            success, body = answer
            self.incoming.put_nowait(
                _enc_string(2, request["id"]) + _enc_int32(3, request["event"])
                + _enc_bytes(4, body) + _enc_bool(5, success)
            )

    async def recv(self):
        incoming = await self.incoming.get()
        if isinstance(incoming, Exception):
            raise incoming
        return incoming

    async def close(self):
        pass


class AsyncRegressions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Config(Path(tmp.name) / "config.json")
        self.config.set("auto_play_audio", False)
        self.buffer = StringIO()
        self.console = Console(file=self.buffer, width=120)

    async def test_card_clicks_reveal_judge_and_undo(self):
        first = {"id": "a", "spelling": "a"}
        second = {"id": "b", "spelling": "b"}
        client = Mock(progress={}, get_word=AsyncMock(side_effect=[first, first]),
                      submit_response=AsyncMock(return_value=True), last_next_word=second)
        keys = AsyncMock(side_effect=["mouse_right", "mouse_left", "mouse_left", "u",
                                      "mouse_left", "mouse_right", "q"])
        with patch.object(cli, "async_read_key", keys), patch.object(cli, "audio_engine"):
            await cli.run_learning_session(client, self.config, self.console)
        self.assertEqual(client.get_word.await_args_list[-1], call(back=True))
        self.assertEqual([(c.kwargs["word_id"], c.kwargs["response"])
                          for c in client.submit_response.await_args_list],
                         [("a", "FAMILIAR"), ("a", "VAGUE")])

    async def test_continuous_clicks_through_redraw_and_next_card(self):
        import ctypes
        from collections import deque
        from morrow.card_input import Record

        events = deque()
        for flag in (0, 2):
            for buttons in (1, 0):
                record = Record()
                record.kind = 2
                record.event.mouse.buttons = buttons
                record.event.mouse.flags = flag if buttons else 0
                events.append(record)
        for char in "\x1b[<0;12;3M\x1b[<0;12;3mq":
            record = Record()
            record.kind = 1
            record.event.key.down = 1
            record.event.key.char = char
            events.append(record)

        def get_count(handle, count):
            count._obj.value = len(events)
            return True

        def read(handle, record, size, count):
            ctypes.memmove(record, ctypes.byref(events.popleft()), ctypes.sizeof(Record))
            count._obj.value = 1
            return True

        api = Mock()
        api.GetNumberOfConsoleInputEvents.side_effect = get_count
        api.ReadConsoleInputW.side_effect = read
        api.GetConsoleMode.side_effect = lambda h, mode: setattr(mode._obj, 'value', 0x47) or True
        client = Mock(progress={}, get_word=AsyncMock(return_value={"id": "a", "spelling": "a"}),
                      submit_response=AsyncMock(return_value=True), last_next_word={"id": "b", "spelling": "b"})
        self.config.set("ui_mode", "study")
        console = Console(file=self.buffer, force_terminal=True)
        output = Mock()
        with (
            patch.object(cli.sys, "platform", "win32"),
            patch.object(cli.sys, "stdin", Mock()),
            patch.object(cli.sys, "stdout", output),
            patch.dict(cli.sys.modules, {"msvcrt": Mock(get_osfhandle=Mock(return_value=1))}),
            patch.dict(cli.os.environ, {"WT_SESSION": "test"}),
            patch.object(ctypes, "WinDLL", return_value=api, create=True),
            patch.object(cli, "audio_engine"),
            patch.object(cli, "async_read_key", AsyncMock(side_effect=AssertionError("unexpected fallback"))),
            patch.object(cli, "render_study_answer_card") as answer,
            patch.object(cli, "render_study_recall_card") as recall,
        ):
            await asyncio.wait_for(cli.run_learning_session(client, self.config, console), 2)
        self.assertEqual([c.args[1]["id"] for c in recall.call_args_list], ["a", "b"])
        self.assertEqual([c.args[1]["id"] for c in answer.call_args_list], ["a", "b"])
        client.submit_response.assert_awaited_once()
        self.assertEqual(client.submit_response.await_args.kwargs["word_id"], "a")
        self.assertEqual(api.SetConsoleMode.call_count, 2)
        self.assertEqual(api.SetConsoleMode.call_args.args[1], 0x47)
        self.assertEqual(output.write.call_args_list, [call("\x1b[?1000h\x1b[?1006h"), call("\x1b[?1006l\x1b[?1000l")])

    async def test_boss_keys_resume_the_same_learning_stage(self):
        client = Mock(
            progress={},
            get_word=AsyncMock(return_value={"id": "company", "spelling": "company"}),
            submit_response=AsyncMock(),
        )
        keys = AsyncMock(side_effect=["\x1b", " ", "\r", "b", "1", "q"])
        with (
            patch.object(cli, "async_read_key", keys),
            patch.object(cli, "audio_engine") as audio,
            patch.object(cli, "trigger_boss") as boss,
            patch.object(cli, "render_study_recall_card") as recall,
            patch.object(cli, "render_study_answer_card") as answer,
        ):
            await cli.run_learning_session(client, self.config, self.console)
        self.assertEqual(boss.call_args_list, [call(self.console)] * 2)
        self.assertEqual(audio.stop.call_count, 3)
        self.assertEqual(recall.call_count, 2)
        self.assertEqual(answer.call_count, 2)
        client.submit_response.assert_not_awaited()

    async def test_boss_keys_are_available_on_home_and_completion_screens(self):
        with (
            patch.object(cli, "async_read_key", AsyncMock(side_effect=["B", "y", "q"])),
            patch.object(cli, "audio_engine"),
            patch.object(cli, "trigger_boss") as boss,
            patch.object(cli, "show_token_wizard", AsyncMock(return_value=False)) as wizard,
        ):
            await cli._run(self.console, self.config)
        boss.assert_called_once_with(self.console)
        wizard.assert_awaited_once()

        client = Mock(get_word=AsyncMock(return_value={}))
        with (
            patch.object(cli, "async_read_key", AsyncMock(side_effect=["\x1b", "r", "q"])),
            patch.object(cli, "audio_engine"),
            patch.object(cli, "trigger_boss") as boss,
            patch.object(cli, "show_advance_review_modal", AsyncMock()) as add_review,
        ):
            await cli.run_learning_session(client, self.config, self.console)
        boss.assert_called_once_with(self.console)
        add_review.assert_not_awaited()

    async def test_unix_standalone_escape_is_returned_after_filtering_sequences(self):
        fd = 5
        ready, idle = ([fd], [], []), ([], [], [])
        select = Mock(select=Mock(side_effect=[ready, ready, ready, ready, ready, idle]))
        tty = Mock()
        termios = Mock(TCSADRAIN=1, tcgetattr=Mock(return_value="original"))
        stdin = Mock(isatty=Mock(return_value=True), fileno=Mock(return_value=fd))
        with (
            patch.object(cli.sys, "stdin", stdin),
            patch.object(cli.sys, "platform", "linux"),
            patch.dict(cli.sys.modules, {"select": select, "tty": tty, "termios": termios}),
            patch.object(cli.os, "read", side_effect=[b"\x1b", b"[", b"3", b"~", b"\x1b"]),
        ):
            self.assertEqual(await cli.async_read_key(), "\x1b")
        termios.tcsetattr.assert_called_once_with(fd, termios.TCSADRAIN, "original")

    async def test_windows_scroll_keys_are_read_without_triggering_other_commands(self):
        keyboard = Mock(kbhit=Mock(return_value=True), getwch=Mock(side_effect=["\xe0", "P", "\x00", "I"]))
        with (
            patch.object(cli.sys, "stdin", Mock(isatty=Mock(return_value=True))),
            patch.object(cli.sys, "platform", "win32"),
            patch.dict(cli.sys.modules, {"msvcrt": keyboard}),
        ):
            self.assertEqual(await cli.async_read_key(), "down")
            self.assertEqual(await cli.async_read_key(), "page_up")

    async def test_long_answer_scrolls_and_next_word_starts_at_the_top(self):
        word = {
            "id": "greet", "spelling": "greet", "interpretation": "v. 问候；迎接",
            "notes": [{"content": "\n".join(f"助记内容 {i:02}" for i in range(40))}],
        }
        next_word = {"id": "welcome", "spelling": "welcome", "interpretation": "v. 欢迎"}
        client = Mock(progress={}, get_word=AsyncMock(return_value=word),
                      last_next_word=next_word, submit_response=AsyncMock(return_value=True))
        console = Console(file=self.buffer, width=90, height=16, force_terminal=True,
                          legacy_windows=False, color_system=None, _environ={})
        keys = iter([" ", "page_down", "page_down", "page_down", "page_down",
                     "page_up", "page_up", "page_up", "page_up", "page_down", "1", " ", "q"])
        frames = []

        async def read_key():
            frames.append(self.buffer.getvalue().rsplit("\x1b[H", 1)[-1])
            return next(keys)

        with (
            console.screen(hide_cursor=False),
            patch.object(cli, "async_read_key", read_key),
            patch.object(cli, "audio_engine"),
        ):
            await cli.run_learning_session(client, self.config, console)

        self.assertIn("问候；迎接", frames[1])
        self.assertIn("PgUp/PgDn", frames[1])
        self.assertNotIn("助记内容 39", frames[1])
        self.assertIn("助记内容 39", frames[5])
        self.assertIn("[1] 认识", frames[5])
        self.assertEqual(frames[1], frames[9])
        self.assertNotIn("问候；迎接", frames[10])
        self.assertIn("welcome", frames[11])
        self.assertIn("欢迎", frames[12])
        self.assertTrue(all(len(frame.splitlines()) < console.height for frame in frames))
        client.submit_response.assert_awaited_once()

    async def test_disguise_example_keys_play_the_displayed_sentences(self):
        self.config.set("ui_mode", "disguise")
        client = Mock(
            progress={"finished": 301, "total": 500},
            get_word=AsyncMock(return_value={
                "id": "company",
                "spelling": "company",
                "phrases": [{"en": "First."}, {"en": " "}, {"en": "Second."}, {"en": "Third."}],
            }),
        )
        with (
            patch.object(cli, "async_read_key", AsyncMock(side_effect=[" ", "e", "5", "6", "q"])),
            patch.object(cli, "audio_engine") as audio,
        ):
            await cli.run_learning_session(client, self.config, self.console)
        self.assertIn("[4/5/6] examples", self.buffer.getvalue())
        self.assertEqual(audio.speak_sentence.call_args_list, [
            call("First.", accent="US"),
            call("Second.", accent="US"),
            call("Third.", accent="US"),
        ])

    async def test_word_audio_starts_after_reveal_and_replays_in_both_modes(self):
        word = {"id": "company", "spelling": "company", "audio_uk": "https://example.invalid/uk.mp3"}
        client = Mock(progress={}, get_word=AsyncMock(return_value=word))
        for mode, answer_marker in (("study", "MORROW ANSWER"), ("disguise", '"trans":')):
            with self.subTest(mode=mode):
                self.config.set("ui_mode", mode)
                self.config.set("auto_play_audio", True)
                output_start = len(self.buffer.getvalue())
                keys = iter(["t", "\r", " ", "\n", "q"])
                play_counts = []
                audio = Mock()

                async def read_key():
                    if not play_counts:
                        audio.prefetch_word.assert_called_once_with("company", accent="US")
                    play_counts.append(audio.play_word.call_count)
                    return next(keys)

                def play_word(*args, **kwargs):
                    self.assertIn(answer_marker, self.buffer.getvalue()[output_start:])

                audio.play_word.side_effect = play_word
                with patch.object(cli, "async_read_key", read_key), patch.object(cli, "audio_engine", audio):
                    await cli.run_learning_session(client, self.config, self.console)
                self.assertEqual(play_counts, [0, 0, 1, 2, 3])
                self.assertEqual(audio.prefetch_word.call_args_list, [
                    call("company", accent="US"),
                    call("company", accent="UK"),
                ])
                self.assertEqual(audio.play_word.call_args_list, [
                    call("company", accent="UK", example=""),
                ] * 3)

    async def test_reveal_with_both_audio_preferences_and_manual_replay(self):
        self.config.set("auto_play_example", True)
        word = {"id": "company", "spelling": "company", "phrases": [{"en": "First sentence."}]}
        client = Mock(progress={}, get_word=AsyncMock(return_value=word))
        replay = call("company", accent="US", example="First sentence.")
        for timing in ("answer", "recall", "off"):
            with self.subTest(timing=timing):
                self.config.set("auto_play_audio", timing != "off")
                self.config.set("word_audio_timing", timing)
                with (
                    patch.object(cli, "async_read_key", AsyncMock(side_effect=[" ", "\r", "q"])),
                    patch.object(cli, "audio_engine") as audio,
                ):
                    await cli.run_learning_session(client, self.config, self.console)
                self.assertEqual(audio.play_word.call_args_list, [replay] * (1 if timing == "off" else 2))
                audio.speak_sentence.assert_not_called()

    async def test_follow_toggle_persists_and_only_chains_first_example(self):
        word = {"id": "company", "spelling": "company",
                "phrases": [{"en": "First."}, {"en": "Second."}]}
        client = Mock(progress={}, get_word=AsyncMock(return_value=word))
        for expected in ("First.", ""):
            with (
                patch.object(cli, "async_read_key", AsyncMock(side_effect=["A", "p", "q"])),
                patch.object(cli, "audio_engine") as audio,
            ):
                await cli.run_learning_session(client, self.config, self.console)
                audio.play_word.assert_called_once_with("company", accent="US", example=expected)
                self.assertEqual(Config(self.config.config_path).auto_play_example, bool(expected))

    async def test_recall_audio_preference_plays_once_before_reveal(self):
        self.config.set("auto_play_audio", True)
        self.config.set("word_audio_timing", "recall")
        word = {"id": "company", "spelling": "company"}
        client = Mock(progress={}, get_word=AsyncMock(return_value=word))
        keys = iter([" ", "\r", "q"])
        play_counts = []
        audio = Mock()

        async def read_key():
            play_counts.append(audio.play_word.call_count)
            return next(keys)

        with patch.object(cli, "async_read_key", read_key), patch.object(cli, "audio_engine", audio):
            await cli.run_learning_session(client, self.config, self.console)
        self.assertEqual(play_counts, [1, 1, 2])

    async def test_settings_saves_each_word_audio_timing(self):
        for option, expected in (("2", "recall"), ("3", "off"), ("1", "answer")):
            with self.subTest(timing=expected):
                with patch.object(views, "_ask", AsyncMock(side_effect=["5", option, "q"])):
                    await views.show_settings_modal(self.console, self.config)
                self.assertEqual(Config(self.config.config_path).word_audio_timing, expected)

    async def connect(self, socket):
        client = MorrowClient("test+token")
        self.addAsyncCleanup(client.close)
        with patch("morrow.client.websockets.connect", new_callable=AsyncMock, return_value=socket) as connect:
            self.assertTrue(await client.connect(), client.last_error)
            self.assertIn("token=test%2Btoken", connect.call_args.args[0])
            context = connect.call_args.kwargs["ssl"]
            self.assertTrue(context.check_hostname)
        return client

    async def test_judgment_undo_reloads_card_and_updates_summary(self):
        judgments = []

        def server(request):
            event = request["event"]
            if event == EV_WEBSTUDY_INIT_STUDY:
                return True, b""
            if event == EV_WEBSTUDY_GET_WORD:
                return True, word_data("first")
            self.assertEqual(event, EV_WEBSTUDY_SUBMIT_RESPONSE)
            fields = _decode_message(request["data"])
            self.assertEqual(fields[1], [b"first"])
            self.assertNotIn(3, fields)  # English → Chinese is the default protobuf enum.
            judgments.append(fields[2][0])
            if len(judgments) == 1:
                return False, b""
            if len(judgments) == 2:
                return True, _enc_bytes(1, word_data("second", finished=1))
            return True, b""

        socket = StudySocket(server)
        client = await self.connect(socket)
        self.assertTrue(await client.initialize())
        socket.incoming.put_nowait(encode_envelope("ping", EV_SYSTEM_PING))

        keys = AsyncMock(side_effect=[" ", "1", "2", "u", " ", "4", "0", "q"])
        with (
            patch.object(cli, "async_read_key", keys),
            patch.object(cli, "audio_engine") as audio,
        ):
            await cli.run_learning_session(client, self.config, self.console)
        self.assertEqual(judgments, [1, 2, 4])
        self.assertIn("服务端拒绝 WEBSTUDY_SUBMIT_RESPONSE", self.buffer.getvalue())
        self.assertIn("复习/学习总轮次 : 1", self.buffer.getvalue())
        self.assertIn("斩词/熟知永久剔除: 1", self.buffer.getvalue())
        audio.speak_sentence.assert_called_once_with("Example for first.", accent="US")
        get_requests = [item["data"] for item in socket.sent if item["event"] == EV_WEBSTUDY_GET_WORD]
        self.assertEqual(get_requests, [b"", _enc_bool(1, True)])
        self.assertTrue(any(item["reply_id"] == "ping" for item in socket.sent))

    async def test_no_completion_on_rejected_or_malformed_get_word(self):
        for reply in [(False, b""), (True, b"\x0a\x03x")]:
            with self.subTest(reply=reply):
                client = await self.connect(StudySocket(lambda request: reply))
                with self.assertRaises(cli.StudyError):
                    await cli.run_learning_session(client, self.config, self.console)
        self.assertNotIn("CONGRATULATIONS", self.buffer.getvalue())

    async def test_disconnected_submission_is_neither_retried_nor_counted(self):
        def server(request):
            if request["event"] == EV_WEBSTUDY_GET_WORD:
                return True, word_data("first")
            return ConnectionError("test closure")

        socket = StudySocket(server)
        client = await self.connect(socket)
        with (
            patch.object(cli, "async_read_key", AsyncMock(side_effect=[" ", "1"])),
            patch.object(cli, "audio_engine"),
            self.assertRaisesRegex(cli.StudyError, "判答结果未确认"),
        ):
            await cli.run_learning_session(client, self.config, self.console)
        self.assertEqual(
            [item["event"] for item in socket.sent],
            [EV_WEBSTUDY_GET_WORD, EV_WEBSTUDY_SUBMIT_RESPONSE],
        )
        self.assertFalse(client._pending)

    async def test_close_before_ready_unblocks_connection(self):
        socket = StudySocket(lambda request: None, ready=False)
        socket.incoming.put_nowait(ConnectionError("test closure"))
        client = MorrowClient("test")
        with patch("morrow.client.websockets.connect", AsyncMock(return_value=socket)):
            self.assertFalse(await asyncio.wait_for(client.connect(), timeout=1))
        self.assertIn("ConnectionError", client.last_error)
        self.assertIsNone(client.ws)

    async def test_unconfirmed_undo_exits_current_card_for_resync(self):
        socket = StudySocket(
            lambda request: (True, b"\x0a\x03x" if request["data"] else word_data("first"))
        )
        client = await self.connect(socket)
        with (
            patch.object(cli, "async_read_key", AsyncMock(return_value="u")),
            patch.object(cli, "audio_engine"),
            self.assertRaisesRegex(cli.StudyError, "撤回结果未确认"),
        ):
            await cli.run_learning_session(client, self.config, self.console)
        self.assertEqual([item["data"] for item in socket.sent], [b"", _enc_bool(1, True)])

    async def test_request_cancellation_removes_pending_future(self):
        socket = StudySocket(lambda request: None)
        client = await self.connect(socket)
        task = asyncio.create_task(client.get_word())
        await asyncio.sleep(0)
        self.assertEqual(len(client._pending), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(client._pending)

    async def test_review_batches_keep_statistics_and_do_not_recurse(self):
        client = Mock(spec=MorrowClient)
        client.progress = {}
        client.get_word = AsyncMock(side_effect=[{}, {"id": "a"}, {"id": "b"}])
        client.submit_response = AsyncMock(return_value=True)
        client.last_next_word = {}
        with (
            patch.object(cli, "async_read_key", AsyncMock(side_effect=["r", " ", "1", "r", " ", "2", "q"])),
            patch.object(cli, "show_advance_review_modal", AsyncMock(return_value=1)),
            patch.object(cli, "show_completion_screen") as completion,
            patch.object(cli, "audio_engine"),
        ):
            snapshots = []
            completion.side_effect = lambda console, stats: snapshots.append(dict(stats))
            await cli.run_learning_session(client, self.config, self.console)
        self.assertEqual([stats["total"] for stats in snapshots], [0, 1, 2])
        self.assertEqual(client.get_word.await_count, 3)

    async def test_settings_and_bad_token_validation(self):
        with patch.object(views, "_ask", AsyncMock(side_effect=["4", ""])):
            await views.show_settings_modal(self.console, self.config)
        self.assertEqual(Config(self.config.config_path).accent, "UK")
        self.assertIn("[1]", self.buffer.getvalue())

        client = Mock(connect=AsyncMock(return_value=False), close=AsyncMock(), last_error="offline")
        ask = AsyncMock(side_effect=["2", "invalid", ""])
        with patch.object(views, "_ask", ask), patch.object(views, "MorrowClient", return_value=client):
            self.assertFalse(await views.show_token_wizard(self.console, self.config))
        self.assertTrue(ask.call_args_list[1].kwargs["password"])
        self.assertFalse(Config(self.config.config_path).ws_token)
        client.close.assert_awaited_once()

    async def test_web_sign_in_validates_and_saves_without_a_paste_prompt(self):
        ask = AsyncMock(return_value="1")
        client = Mock(connect=AsyncMock(return_value=True), initialize=AsyncMock(return_value=True), close=AsyncMock())
        browser_login = AsyncMock(return_value="browser-token")
        with (
            patch.object(views, "_ask", ask),
            patch.object(views, "sign_in_via_browser", browser_login),
            patch.object(views, "MorrowClient", return_value=client) as make_client,
        ):
            self.assertTrue(await views.show_token_wizard(self.console, self.config))
        ask.assert_awaited_once()
        make_client.assert_called_once_with("browser-token")
        self.assertEqual(Config(self.config.config_path).ws_token, "browser-token")
        self.assertNotIn("browser-token", self.buffer.getvalue())

    async def test_failed_browser_login_accepts_a_full_study_url(self):
        pasted_url = "wss://tc-apis.maimemo.com/study/ws/webstudy?token=manual%2Btoken"
        ask = AsyncMock(side_effect=["1", pasted_url])
        with (
            patch.object(views, "_ask", ask),
            patch.object(views, "sign_in_via_browser", AsyncMock(side_effect=web_login.WebLoginError("test closure"))),
            patch.object(views, "_save_ws_token", AsyncMock(return_value=True)) as save,
        ):
            self.assertTrue(await views.show_token_wizard(self.console, self.config))
        save.assert_awaited_once_with(self.console, self.config, "manual%2Btoken")
        self.assertTrue(ask.call_args.kwargs["password"])

    async def test_rest_setup_opens_official_page_and_imports_copied_token(self):
        token = "synthetic-rest-credential-001"
        client = Mock(fetch_study_progress=Mock(return_value={"finished": 0, "total": 0}))
        with (
            patch.object(views, "_ask", AsyncMock(side_effect=["2", "i", "q"])),
            patch.object(views, "clipboard_sequence", return_value=9),
            patch.object(views, "read_copied_text", return_value=f"Bearer {token}") as read,
            patch.object(views, "_open_in_browser", AsyncMock()) as open_page,
            patch.object(views, "MorrowClient", return_value=client) as make_client,
        ):
            await views.show_settings_modal(self.console, self.config)
        open_page.assert_awaited_once_with(self.console, web_login.OPEN_API_TOKEN_URL)
        read.assert_called_once_with(9)
        make_client.assert_called_once_with(ws_token="", rest_token=token)
        self.assertEqual(Config(self.config.config_path).rest_token, token)
        self.assertNotIn(token, self.buffer.getvalue())

    async def test_failed_rest_validation_keeps_saved_token(self):
        self.config.update(rest_token="old-token")
        client = Mock(fetch_study_progress=Mock(return_value={}), rest_auth_failed=True)
        with (
            patch.object(views, "clipboard_sequence", return_value=None),
            patch.object(views, "_ask", AsyncMock(side_effect=["rejected-token", ""])),
            patch.object(views, "_open_in_browser", AsyncMock()),
            patch.object(views, "MorrowClient", return_value=client),
        ):
            self.assertFalse(await views._update_rest_token(self.console, self.config))
        self.assertEqual(Config(self.config.config_path).rest_token, "old-token")
        self.assertIn("凭证已失效", self.buffer.getvalue())

    async def test_browser_observes_only_the_expected_study_page_and_socket(self):
        events = {}
        page = Mock(on=Mock(side_effect=events.__setitem__), url="https://other.invalid")
        context = Mock(pages=[page], on=Mock(side_effect=events.__setitem__))
        browser = Mock(new_context=AsyncMock(return_value=context))
        target = "wss://tc-apis.maimemo.com/study/ws/webstudy?token="

        async def new_page():
            events["page"](page)
            return page

        async def goto(*args, **kwargs):
            events["websocket"](Mock(url=target + "wrong-origin"))
            page.url = web_login.WEB_STUDY_URL
            events["websocket"](Mock(url="wss://other.invalid/study/ws/webstudy?token=wrong-host"))
            events["websocket"](Mock(url=target + "expected-token"))

        context.new_page = AsyncMock(side_effect=new_page)
        page.goto = AsyncMock(side_effect=goto)
        self.assertEqual(await web_login._wait_for_study_connection(browser, 1), "expected-token")
        browser.new_context.assert_awaited_once_with(no_viewport=True)
        page.goto.assert_awaited_once_with(web_login.WEB_STUDY_URL, wait_until="commit", timeout=25_000)

    async def test_advance_review_reprompts_for_invalid_counts(self):
        client = Mock(add_words=AsyncMock(return_value=5))
        with (
            patch.object(views, "_ask", AsyncMock(side_effect=["²", "2147483648", "0", "５"])),
            patch.object(views.asyncio, "sleep", AsyncMock()),
        ):
            self.assertEqual(await views.show_advance_review_modal(self.console, client), 5)
        client.add_words.assert_awaited_once_with(5)


class CardRegressions(unittest.TestCase):
    def test_each_part_of_speech_gets_its_own_row(self):
        definitions = "n. 柜台；计数器；筹码\r\nv. 反驳；反击\nadj.相反的\ninterj. 哎呀\n1. 保留编号"
        for fields in ({"interpretations": [definitions]}, {"interpretation": definitions}):
            with self.subTest(fields=tuple(fields)):
                output = StringIO()
                render_study_answer_card(Console(file=output, width=100), {"spelling": "counter", **fields}, 0, 1)
                card = output.getvalue()
                self.assertRegex(card, r"\[n\.\] +柜台")
                self.assertRegex(card, r"\[v\.\] +反驳")
                self.assertRegex(card, r"\[adj\.\] +相反的")
                self.assertRegex(card, r"\[interj\.\] +哎呀")
                self.assertRegex(card, r"• +1\. 保留编号")

    def test_disguise_separates_definitions_and_keeps_three_examples(self):
        word = {
            "spelling": "company",
            "phonetic_us": "/ˈkʌmpəni/",
            "interpretations": ["n. 公司；陪伴；同伴；剧团\nv. 陪伴", "用法说明"],
            "phrases": [
                {"en": "It's sad that we have to part company with them.", "cn": "很遗憾我们不得不和他们分开。"},
                {"en": "The company is expanding."},
                {"en": "Thanks for keeping me company.", "cn": "谢谢你陪我。"},
                {"en": "A fourth example."},
            ],
        }
        for width in (54, 120):
            with self.subTest(width=width):
                output = StringIO()
                render_disguise_answer_panel(Console(file=output, width=width), word, 302, 500)
                payload, _, hints = output.getvalue().partition("\n\n")
                data = json.loads(payload)
                self.assertEqual(data["trans"], ["[n.] 公司；陪伴；同伴；剧团", "[v.] 陪伴", "用法说明"])
                self.assertEqual(data["examples"], [
                    "It's sad that we have to part company with them. // 很遗憾我们不得不和他们分开。",
                    "The company is expanding.",
                    "Thanks for keeping me company. // 谢谢你陪我。",
                ])
                self.assertEqual(data["progress"], "302/500")
                self.assertIn("\n    \"[v.] 陪伴\"", payload)
                self.assertIn("[4/5/6]", hints)

    def test_disguise_shows_empty_examples_without_audio_shortcuts(self):
        output = StringIO()
        word = {"spelling": "company", "interpretation": "n. 公司\nv. 陪伴"}
        render_disguise_answer_panel(Console(file=output, width=100), word, 1, 1)
        payload, _, hints = output.getvalue().partition("\n\n")
        self.assertEqual(json.loads(payload)["trans"], ["[n.] 公司", "[v.] 陪伴"])
        self.assertEqual(json.loads(payload)["examples"], [])
        self.assertNotIn("[e]", hints)


class StorageRegressions(unittest.TestCase):
    def test_existing_configs_preserve_audio_opt_out_and_default_to_reveal(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            for enabled, expected in ((False, "off"), (True, "answer")):
                with self.subTest(enabled=enabled):
                    path.write_text(json.dumps({"auto_play_audio": enabled}), encoding="utf-8")
                    self.assertEqual(Config(path).word_audio_timing, expected)

    def test_reads_clipboard_text_only_after_a_new_copy(self):
        api = Mock(
            CF_UNICODETEXT=13,
            GetClipboardSequenceNumber=Mock(return_value=9),
            IsClipboardFormatAvailable=Mock(return_value=True),
            GetClipboardData=Mock(return_value="synthetic-token"),
        )
        with patch.object(clipboard, "win32clipboard", api):
            self.assertEqual(clipboard.read_copied_text(9), "")
            api.GetClipboardData.assert_not_called()
            api.GetClipboardSequenceNumber.return_value = 10
            self.assertEqual(clipboard.read_copied_text(9), "synthetic-token")
        api.GetClipboardData.assert_called_once_with(13)
        self.assertEqual(api.CloseClipboard.call_count, 2)

    def test_progress_distinguishes_auth_failure_from_unavailability(self):
        client = MorrowClient(ws_token="", rest_token="synthetic-token")
        with patch("morrow.client.urllib.request.urlopen", side_effect=HTTPError("", 401, "", None, None)):
            self.assertEqual(client.fetch_study_progress(), {})
            self.assertTrue(client.rest_auth_failed)
        with patch("morrow.client.urllib.request.urlopen", side_effect=OSError("offline")):
            self.assertEqual(client.fetch_study_progress(), {})
            self.assertFalse(client.rest_auth_failed)

    def test_study_url_rejects_ambiguous_or_non_official_credentials(self):
        endpoint = "wss://tc-apis.maimemo.com/study/ws/webstudy"
        self.assertEqual(web_login.token_from_study_url(endpoint + "?token=valid%2Btoken"), "valid%2Btoken")
        for url in (
            endpoint + "?token=one&token=two",
            endpoint + "?token=with%0Aline",
            "https://tc-apis.maimemo.com/study/ws/webstudy?token=wrong-scheme",
            "wss://tc-apis.maimemo.com@other.invalid/study/ws/webstudy?token=wrong-host",
        ):
            with self.subTest(url=url):
                self.assertEqual(web_login.token_from_study_url(url), "")

    def test_config_atomic_update_and_invalid_defaults(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            before = {"ws_token": None, "auto_play_audio": "false", "accent": "other", "future": "preserved"}
            path.write_text(json.dumps(before), encoding="utf-8-sig")
            config = Config(path)
            self.assertEqual(config.ws_token, "")
            self.assertTrue(config.auto_play_audio)
            self.assertEqual(config.accent, "US")
            with patch("morrow.config.os.replace", side_effect=PermissionError("test lock")):
                self.assertFalse(config.update(accent="UK"))
            self.assertEqual(config.accent, "US")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8-sig")), before)
            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertTrue(config.update(accent="UK"))
            self.assertEqual(Config(path).get("future"), "preserved")

    def test_truncated_or_overflowing_varints_cannot_become_progress(self):
        for data in (b"\x80", b"\xff" * 10 + b"\x00"):
            with self.subTest(data=data), self.assertRaises(ValueError):
                _dec_varint(data, 0)

    def test_audio_rejects_invalid_response_and_deduplicates_downloads(self):
        with TemporaryDirectory() as directory:
            audio = AudioEngine(directory)
            url = "https://example.invalid/test.mp3"
            calls = []

            def fetch(actual_url, output_path):
                calls.append(actual_url)
                data = b"<html>" if len(calls) == 1 else b"ID3" + b"x" * 400
                Path(output_path).write_bytes(data)
                return True

            with patch.object(audio, "_download", side_effect=fetch):
                self.assertIsNone(audio.download_url_if_needed(url))
                self.assertEqual(list(Path(directory).iterdir()), [])
                with ThreadPoolExecutor(max_workers=6) as pool:
                    results = list(pool.map(audio.download_url_if_needed, [url] * 6))
            self.assertEqual(len(calls), 2)
            self.assertIsNotNone(results[0])
            self.assertEqual(results, [results[0]] * 6)
            self.assertEqual(list(Path(directory).iterdir()), [Path(results[0])])

    def test_word_and_sentence_share_neural_audio_only(self):
        with TemporaryDirectory() as directory:
            audio = AudioEngine(directory)
            audio._winmm = Mock()
            async def synthesize(text, voice, path):
                Path(path).write_bytes(b"ID3" + b"x" * 400)
                return True

            with (
                patch.object(audio, "_download") as fetch,
                patch.object(audio, "_async_synth_edge", side_effect=synthesize) as synth,
                patch.object(audio, "_play_file_sync", return_value=True) as play,
            ):
                audio.prefetch_word("greet")
                audio.play_word("greet", False)
                audio.speak_sentence("greet", False)
                audio.play_word("greet", False, accent="UK")
                self.assertEqual([c.args[1] for c in synth.call_args_list],
                                 ["en-US-JennyNeural", "en-GB-SoniaNeural"])
                self.assertEqual(play.call_count, 3)
                synth.side_effect = None
                synth.return_value = False
                audio.play_word("uncached", False, example="greet")
                self.assertEqual(play.call_count, 3)
                play.return_value = False
                audio.play_word("greet", False, example="greet")
                self.assertEqual(play.call_count, 4)
                fetch.assert_not_called()

    def test_word_replay_reuses_the_decoded_sound_and_open_channel(self):
        audio = AudioEngine()
        audio._winmm = Mock()
        decoded = threading.Event()
        sound = object()
        channel = Mock(get_busy=Mock(return_value=False))
        mixer = Mock(Channel=Mock(return_value=channel))

        def decode(*, file):
            self.assertEqual(file, "word.mp3")
            decoded.set()
            return sound

        mixer.Sound.side_effect = decode
        example = Mock()
        with (
            patch.dict(cli.sys.modules, {"pygame": Mock(error=RuntimeError, mixer=mixer)}),
            patch.object(audio, "_ensure_sentence_mp3", return_value="word.mp3") as download,
            patch.object(audio, "_play_file_sync") as legacy_play,
            patch.object(audio, "_speak_sentence_sync", example),
            audio.word_output(),
        ):
            order = Mock()
            order.attach_mock(channel.play, "play")
            order.attach_mock(example, "example")
            audio.prefetch_word("word")
            self.assertTrue(decoded.wait(timeout=2))
            channel.play.assert_not_called()

            audio.play_word("word", async_play=False, example="A word.")
            cancelled = audio._cancelled
            audio.play_word("word", async_play=False)

        self.assertEqual(order.mock_calls, [call.play(sound), call.example("A word.", "US", cancelled), call.play(sound)])
        legacy_play.assert_not_called()
        download.assert_called_once_with("word", "US")
        mixer.Sound.assert_called_once_with(file="word.mp3")
        mixer.init.assert_called_once()
        mixer.Channel.assert_called_once_with(0)
        mixer.quit.assert_called_once()

    def test_playback_sequences_example_after_word_and_respects_cancellation(self):
        audio = AudioEngine()
        audio._winmm = Mock()
        playback = Mock()
        playback.word.return_value = True
        with (
            patch.object(audio, "_ensure_sentence_mp3", return_value="word.mp3"),
            patch.object(audio, "_play_file_sync", playback.word),
            patch.object(audio, "_speak_sentence_sync", playback.speak),
        ):
            audio.play_word("word", async_play=False, example="Example.")
            self.assertEqual(playback.mock_calls, [
                call.word("word.mp3", audio._cancelled),
                call.speak("Example.", "US", audio._cancelled),
            ])
            playback.reset_mock()

            def cancel(*args):
                audio.stop()
                return True

            playback.word.side_effect = cancel
            audio.play_word("word", async_play=False, example="Example.")
            playback.speak.assert_not_called()

    def test_stop_interrupts_playback(self):
        audio = AudioEngine()
        started = threading.Event()
        cancelled = audio._cancelled

        def send(command, response, *_):
            if command.startswith("play "):
                started.set()
            elif command.startswith("status "):
                response.value = "playing"
            return 0

        audio._winmm = Mock(mciSendStringW=Mock(side_effect=send))
        with ThreadPoolExecutor(max_workers=1) as pool:
            playback = pool.submit(audio._play_file_sync, "test.mp3", cancelled)
            audio_started = started.wait(timeout=1)
            audio.stop()
            self.assertTrue(audio_started)
            self.assertTrue(playback.result(timeout=1))
        self.assertTrue(audio._winmm.mciSendStringW.call_args.args[0].startswith("close "))


if __name__ == "__main__":
    unittest.main()
