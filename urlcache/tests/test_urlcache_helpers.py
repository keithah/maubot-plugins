import importlib.util
import sys
import types
import unittest
from datetime import timezone
from pathlib import Path
from urllib.parse import quote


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


class _Event:
    @staticmethod
    def on(*args, **kwargs):
        return _NoOpDecorator()


class _Web:
    @staticmethod
    def get(*args, **kwargs):
        return _NoOpDecorator()


class _FakeURL:
    def __init__(self, value):
        self.value = value.rstrip("/")

    def __truediv__(self, segment):
        return _FakeURL(f"{self.value}/{quote(segment, safe='')}")

    def __str__(self):
        return self.value


def _install_stubs():
    aiohttp = types.ModuleType("aiohttp")
    aiohttp.ClientSession = object
    aiohttp.ClientTimeout = object
    aiohttp.web = types.SimpleNamespace(Request=object, Response=object)
    sys.modules["aiohttp"] = aiohttp

    maubot = types.ModuleType("maubot")
    maubot.MessageEvent = object
    maubot.Plugin = object
    sys.modules["maubot"] = maubot

    handlers = types.ModuleType("maubot.handlers")
    handlers.command = _Command
    handlers.event = _Event
    handlers.web = _Web
    sys.modules["maubot.handlers"] = handlers

    mautrix_types = types.ModuleType("mautrix.types")
    mautrix_types.EventType = types.SimpleNamespace(ROOM_MESSAGE="m.room.message", ROOM_NAME="m.room.name", ROOM_CANONICAL_ALIAS="m.room.canonical_alias")
    mautrix_types.MessageType = types.SimpleNamespace(TEXT="m.text", NOTICE="m.notice", IMAGE="m.image")
    mautrix_types.TextMessageEventContent = object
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


def _load_urlcache():
    _install_stubs()
    path = Path(__file__).resolve().parents[1] / "urlcache" / "__init__.py"
    spec = importlib.util.spec_from_file_location("urlcache_under_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class URLCacheHelperTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = _load_urlcache()

    def setUp(self):
        self.bot = object.__new__(self.module.URLCacheBot)
        self.bot.webapp_url = _FakeURL("https://matrix.example.org/_matrix/maubot/plugin/urlcache")
        self.bot.config = {"web_title": "URL Cache"}

    def test_room_alias_web_url_is_encoded_once(self):
        self.assertEqual(
            self.bot._web_url("#feer"),
            "https://matrix.example.org/_matrix/maubot/plugin/urlcache/feer",
        )

    def test_bare_web_url_has_trailing_slash(self):
        self.assertEqual(
            self.bot._web_url(),
            "https://matrix.example.org/_matrix/maubot/plugin/urlcache/",
        )

    def test_matrix_reply_includes_pacific_post_time(self):
        row = {
            "displayname": "alice",
            "url": "https://example.test/story",
            "title": "Example Story",
            "created_at": "2026-07-07T20:30:00+00:00",
        }
        self.assertEqual(
            self.bot._format_entry(row),
            "7/7/26 - 1:30 PM PT - alice: https://example.test/story - Example Story",
        )

    def test_naive_stored_utc_time_formats_as_pacific(self):
        self.assertEqual(self.bot._short_time("2026-01-15T08:05:00"), "1/15/26 - 12:05 AM PT")
        parsed = self.module._parse_stored_time("2026-01-15T08:05:00")
        self.assertEqual(parsed.tzinfo, timezone.utc)

    def test_mxc_url_renders_as_plugin_media_proxy_url(self):
        self.assertEqual(
            self.bot._mxc_download_url("mxc://example.com/abcDEF123"),
            "https://matrix.example.org/_matrix/maubot/plugin/urlcache/media?mxc=mxc%3A%2F%2Fexample.com%2FabcDEF123",
        )

    def test_image_card_includes_context_and_media_url(self):
        row = {
            "event_id": "$image",
            "room_id": "!room:example.org",
            "room_name": "#feer",
            "displayname": "alice",
            "mxc_url": "mxc://example.com/abcDEF123",
            "body": "photo caption",
            "created_at": "2026-07-07T20:30:00+00:00",
        }
        before = {"displayname": "bob", "body": "before <message", "created_at": "2026-07-07T20:29:00+00:00"}
        after = {"displayname": "carol", "body": "after message", "created_at": "2026-07-07T20:31:00+00:00"}
        rendered = self.bot._render_image_card(row, before, after, include_room=False)

        self.assertIn("https://matrix.example.org/_matrix/maubot/plugin/urlcache/media?mxc=mxc%3A%2F%2Fexample.com%2FabcDEF123", rendered)
        self.assertIn("photo caption", rendered)
        self.assertIn("before &lt;message", rendered)
        self.assertIn("after message", rendered)
        self.assertIn("7/7/26 - 1:30 PM PT", rendered)


if __name__ == "__main__":
    unittest.main()
