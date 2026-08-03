import random
import time
from pathlib import Path
from typing import Type

from maubot import MessageEvent, Plugin
from maubot.handlers import command
from mautrix.types import MessageType, TextMessageEventContent
from mautrix.util.config import BaseProxyConfig, ConfigUpdateHelper


class Config(BaseProxyConfig):
    def do_update(self, helper: ConfigUpdateHelper) -> None:
        helper.copy("quote_file")


class QuoteBot(Plugin):
    async def start(self) -> None:
        self.config.load_and_update()
        self.recent_quotes: list[tuple[float, str]] = []

    @classmethod
    def get_config_class(cls) -> Type[BaseProxyConfig]:
        return Config

    def _quote_path(self) -> Path:
        return Path(self.config["quote_file"] or "/data/quotes/quote.txt")

    def _read_quotes(self) -> list[str]:
        path = self._quote_path()
        if not path.exists():
            return []
        return [line.strip() for line in path.read_text(errors="replace").splitlines() if line.strip()]

    def _append_quote(self, quote: str) -> None:
        path = self._quote_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as file:
            file.write(f"{quote.strip()}\n")

    async def _send_text(self, evt: MessageEvent, text: str) -> None:
        await evt.respond(TextMessageEventContent(msgtype=MessageType.TEXT, body=text), reply=True)

    def _choose_quote(self, quotes: list[str]) -> str | None:
        if not quotes:
            return None
        now = time.monotonic()
        self.recent_quotes = [(when, quote) for when, quote in self.recent_quotes if now - when < 600]
        recent = {quote for _, quote in self.recent_quotes}
        candidates = [quote for quote in quotes if quote not in recent] or quotes
        quote = random.choice(candidates)
        self.recent_quotes.append((now, quote))
        return quote

    @command.new("quote", require_subcommand=False, must_consume_args=False, help="Show or add quotes.")
    @command.argument("args_text", pass_raw=True, required=False)
    async def quote(self, evt: MessageEvent, args_text: str = "") -> None:
        args_text = (args_text or "").strip()
        if args_text.lower().startswith("add "):
            quote = args_text[4:].strip()
            if not quote:
                await self._send_text(evt, "Usage: !quote add quote text")
                return
            self._append_quote(quote)
            await self._send_text(evt, "Quote added.")
            return
        if args_text.lower().startswith("search "):
            query = args_text[7:].strip().lower()
            if not query:
                await self._send_text(evt, "Usage: !quote search text")
                return
            quotes = [quote for quote in self._read_quotes() if query in quote.lower()]
            quote = self._choose_quote(quotes)
            if not quote:
                await self._send_text(evt, "No matching quotes.")
                return
            await self._send_text(evt, quote)
            return

        quote = self._choose_quote(self._read_quotes())
        if not quote:
            await self._send_text(evt, "No quotes configured.")
            return
        await self._send_text(evt, quote)
