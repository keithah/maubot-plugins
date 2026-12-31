import asyncio
import importlib.util
import sys
import types
import unittest
from pathlib import Path


class _NoOpDecorator:
    def __call__(self, func):
        return func

    def argument(self, *args, **kwargs):
        return _NoOpDecorator()


class _Command:
    @staticmethod
    def new(*args, **kwargs):
        return _NoOpDecorator()

    @staticmethod
    def argument(*args, **kwargs):
        return _NoOpDecorator()


class _Web:
    @staticmethod
    def post(*args, **kwargs):
        return _NoOpDecorator()

    @staticmethod
    def get(*args, **kwargs):
        return _NoOpDecorator()


def _install_stubs():
    aiohttp = types.ModuleType("aiohttp")
    aiohttp.BasicAuth = object
    aiohttp.ClientSession = object
    aiohttp.web = types.SimpleNamespace(Request=object, Response=object)
    sys.modules["aiohttp"] = aiohttp

    android = types.ModuleType("android_sms_gateway")
    android.client = types.SimpleNamespace(Client=object, AsyncAPIClient=object)
    android.domain = types.SimpleNamespace(Message=object, MessageState=object, TextMessage=object, Device=object)
    android.enums = types.SimpleNamespace(ProcessState=object, BatteryState=object)
    sys.modules["android_sms_gateway"] = android

    maubot = types.ModuleType("maubot")
    maubot.MessageEvent = object
    maubot.Plugin = object
    sys.modules["maubot"] = maubot

    handlers = types.ModuleType("maubot.handlers")
    handlers.command = _Command
    handlers.web = _Web
    sys.modules["maubot.handlers"] = handlers

    mautrix_types = types.ModuleType("mautrix.types")
    mautrix_types.MessageType = types.SimpleNamespace(
        TEXT="m.text", NOTICE="m.notice", IMAGE="m.image", VIDEO="m.video", AUDIO="m.audio", FILE="m.file"
    )
    mautrix_types.RoomCreatePreset = types.SimpleNamespace(PRIVATE="private")
    mautrix_types.TextMessageEventContent = lambda **kwargs: kwargs
    sys.modules["mautrix.types"] = mautrix_types

    config = types.ModuleType("mautrix.util.config")
    config.BaseProxyConfig = object
    config.ConfigUpdateHelper = object
    sys.modules["mautrix.util.config"] = config
    sys.modules["mautrix"] = types.ModuleType("mautrix")
    sys.modules["mautrix.util"] = types.ModuleType("mautrix.util")

    sqlalchemy = types.ModuleType("sqlalchemy")
    sqlalchemy.text = lambda value: value
    sys.modules["sqlalchemy"] = sqlalchemy


def _load_pagerbot():
    _install_stubs()
    path = Path(__file__).resolve().parents[1] / "pagerbot" / "__init__.py"
    spec = importlib.util.spec_from_file_location("pagerbot_under_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _FakeLog:
    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class _FakeEvt:
    def __init__(self, sender="@alice:example.org", room_id="!room:example.org"):
        self.sender = sender
        self.room_id = room_id
        self.content = types.SimpleNamespace(url=None)
        self.reactions = []
        self.responses = []

    async def respond(self, content, reply=True):
        self.responses.append(content)

    async def react(self, reaction):
        self.reactions.append(reaction)


class _FakeState:
    def __init__(self, value, id="msg-1"):
        self.state = types.SimpleNamespace(value=value)
        self.id = id


class _FakeDB:
    def __init__(self, phone="+15555550123"):
        self.phone = phone

    def get_contact(self, username):
        return self.phone


class PagerBotReactionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = _load_pagerbot()

    def _bot(self, *, allowed=True, sms_config=True, contact="+15555550123"):
        bot = object.__new__(self.module.PagerBot)
        bot.log = _FakeLog()
        bot.config = {"message_prefix": "", "sms_gate.endpoint": "", "sms_gate.username": "u" if sms_config else "", "sms_gate.password": "p" if sms_config else "", "sms_gate.device_id": "", "sms_gate.access_token": "", "sms_gate.refresh_token": "", "sms_gate.token_expires_at": "", "matrix_media_base_url": "", "inbound_room_id": "", "webhook_secret": "", "admins": [], "allowed_users": [], "allowed_rooms": []}
        bot.db = _FakeDB(contact)
        bot._require_page_permission = _make_async(allowed)
        bot._sender_label = _make_async("Alice")
        return bot

    def _run(self, bot, evt, args_text="bob hello there"):
        asyncio.run(bot._page_contact(evt, args_text))

    def test_thumbs_up_when_send_is_already_delivered(self):
        bot = self._bot()
        bot._send_sms = _make_async((True, _FakeState("Delivered")))
        evt = _FakeEvt()
        self._run(bot, evt)
        self.assertEqual(evt.reactions, ["👍"])
        self.assertEqual(evt.responses, [])

    def test_thumbs_up_after_polling_to_sent(self):
        bot = self._bot()
        bot._send_sms = _make_async((True, _FakeState("Pending")))
        bot._wait_for_terminal_state = _make_async(("Sent", "Sent"))
        evt = _FakeEvt()
        self._run(bot, evt)
        self.assertEqual(evt.reactions, ["👍"])

    def test_thumbs_down_when_poll_reports_failed(self):
        bot = self._bot()
        bot._send_sms = _make_async((True, _FakeState("Pending")))
        bot._wait_for_terminal_state = _make_async(("Failed", "no signal"))
        evt = _FakeEvt()
        self._run(bot, evt)
        self.assertEqual(evt.reactions, ["👎"])
        self.assertEqual(len(evt.responses), 1)
        self.assertIn("Failed to page bob", evt.responses[0]["body"])

    def test_thumbs_down_when_poll_times_out(self):
        bot = self._bot()
        bot._send_sms = _make_async((True, _FakeState("Pending")))
        bot._wait_for_terminal_state = _make_async(("Pending", "Pending"))
        evt = _FakeEvt()
        self._run(bot, evt)
        self.assertEqual(evt.reactions, ["👎"])
        self.assertIn("Could not confirm", evt.responses[0]["body"])

    def test_thumbs_down_when_send_returns_failed_state(self):
        bot = self._bot()
        bot._send_sms = _make_async((True, _FakeState("Failed")))
        evt = _FakeEvt()
        self._run(bot, evt)
        self.assertEqual(evt.reactions, ["👎"])

    def test_thumbs_up_when_send_returns_sent_state(self):
        bot = self._bot()
        bot._send_sms = _make_async((True, _FakeState("Sent")))
        evt = _FakeEvt()
        self._run(bot, evt)
        self.assertEqual(evt.reactions, ["👍"])

    def test_poll_loop_returns_sent_without_stubbing_wait(self):
        bot = self._bot()
        states = iter([("Pending", "Pending"), ("Pending", "Pending"), ("Sent", "Sent")])
        bot._get_message_state = _make_async_sequence(states)
        sleeps = []
        original_sleep = self.module.asyncio.sleep
        self.module.asyncio.sleep = _make_async_capture(sleeps)
        try:
            state, detail = asyncio.run(bot._wait_for_terminal_state("msg-1"))
        finally:
            self.module.asyncio.sleep = original_sleep
        self.assertEqual((state, detail), ("Sent", "Sent"))
        self.assertEqual(len(sleeps), 2)

    def test_poll_loop_stops_after_last_attempt_without_sleeping(self):
        bot = self._bot()
        bot._get_message_state = _make_async(("Pending", "Pending"))
        sleeps = []
        original_sleep = self.module.asyncio.sleep
        self.module.asyncio.sleep = _make_async_capture(sleeps)
        try:
            state, detail = asyncio.run(bot._wait_for_terminal_state("msg-1"))
        finally:
            self.module.asyncio.sleep = original_sleep
        self.assertEqual((state, detail), ("Pending", "Pending"))
        self.assertEqual(len(sleeps), 11)

    def test_thumbs_down_when_send_returns_error(self):
        bot = self._bot()
        bot._send_sms = _make_async((False, "boom"))
        evt = _FakeEvt()
        self._run(bot, evt)
        self.assertEqual(evt.reactions, ["👎"])

    def test_thumbs_down_without_permission(self):
        bot = self._bot(allowed=False)
        evt = _FakeEvt()
        self._run(bot, evt)
        self.assertEqual(evt.reactions, ["👎"])

    def test_thumbs_down_when_sms_not_configured(self):
        bot = self._bot(sms_config=False)
        evt = _FakeEvt()
        self._run(bot, evt)
        self.assertEqual(evt.reactions, ["👎"])

    def test_thumbs_down_on_usage_error(self):
        bot = self._bot()
        evt = _FakeEvt()
        self._run(bot, evt, "")
        self.assertEqual(evt.reactions, ["👎"])

    def test_thumbs_down_on_unknown_contact(self):
        bot = self._bot(contact=None)
        evt = _FakeEvt()
        self._run(bot, evt)
        self.assertEqual(evt.reactions, ["👎"])
        self.assertIn("No pager contact", evt.responses[0]["body"])


def _make_async(value):
    async def _fn(*args, **kwargs):
        return value
    return _fn


def _make_async_sequence(iterator):
    async def _fn(*args, **kwargs):
        return next(iterator)
    return _fn


def _make_async_capture(calls):
    async def _fn(delay):
        calls.append(delay)
    return _fn


if __name__ == "__main__":
    unittest.main()
