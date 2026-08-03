import html
import json
import re
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Type
from urllib.parse import quote, urlencode, unquote, urljoin, urlparse

from aiohttp import ClientSession, ClientTimeout, web
from maubot import MessageEvent, Plugin
from maubot.handlers import command, event, web as web_handler
from mautrix.types import EventType, MessageType, TextMessageEventContent
from mautrix.util.config import BaseProxyConfig, ConfigUpdateHelper
from sqlalchemy import text


URL_RE = re.compile(r"https?://[^\s<>\"]+")
TRAILING_PUNCT = ".,;:!?)]}'\""
IMAGE_EXTENSIONS = {".apng", ".avif", ".gif", ".jpeg", ".jpg", ".png", ".webp"}
BAD_TITLE_PARTS = (
    "access denied",
    "attention required",
    "blocked",
    "enable javascript",
    "just a moment",
    "making sure you're not a bot",
    "origin dns error",
    "please wait for verification",
)
PACIFIC_STANDARD = timezone(timedelta(hours=-8))
PACIFIC_DAYLIGHT = timezone(timedelta(hours=-7))


class URLMetadata:
    def __init__(self, title: str | None = None, description: str | None = None, image_url: str | None = None) -> None:
        self.title = title
        self.description = description
        self.image_url = image_url


class TitleParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.in_title = False
        self.parts: list[str] = []
        self.meta: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag.lower() == "title":
            self.in_title = True
        if tag.lower() != "meta":
            return
        values = {str(key).lower(): str(value) for key, value in attrs if value is not None}
        name = values.get("property") or values.get("name")
        content = values.get("content")
        if name and content:
            self.meta[name.lower()] = " ".join(content.split())

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.parts.append(data)

    @property
    def title(self) -> str | None:
        value = " ".join(" ".join(self.parts).split())
        return value or None

    def first_meta(self, *names: str) -> str | None:
        for name in names:
            value = self.meta.get(name.lower())
            if value:
                return value
        return None


class Config(BaseProxyConfig):
    def do_update(self, helper: ConfigUpdateHelper) -> None:
        helper.copy("monitored_rooms")
        helper.copy("ignored_users")
        helper.copy("enable_auto_monitoring")
        helper.copy("url_timeout")
        helper.copy("max_title_length")
        helper.copy("web_title")


class URLCacheDB:
    def __init__(self, engine) -> None:
        self.engine = engine
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS cached_urls (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        room_id TEXT NOT NULL,
                        room_name TEXT,
                        user_id TEXT NOT NULL,
                        displayname TEXT NOT NULL,
                        url TEXT NOT NULL,
                        title TEXT,
                        description TEXT,
                        image_url TEXT,
                        domain TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
                )
            )
            conn.execute(text("CREATE INDEX IF NOT EXISTS cached_urls_room_idx ON cached_urls(room_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS cached_urls_user_idx ON cached_urls(displayname)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS cached_urls_created_idx ON cached_urls(created_at)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS cached_urls_domain_idx ON cached_urls(domain)"))

            try:
                conn.execute(text("ALTER TABLE cached_urls ADD COLUMN room_name TEXT"))
            except Exception:
                pass
            for column in ("description", "image_url"):
                try:
                    conn.execute(text(f"ALTER TABLE cached_urls ADD COLUMN {column} TEXT"))
                except Exception:
                    pass

            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS cached_messages (
                        event_id TEXT PRIMARY KEY,
                        room_id TEXT NOT NULL,
                        room_name TEXT,
                        user_id TEXT NOT NULL,
                        displayname TEXT NOT NULL,
                        msgtype TEXT NOT NULL,
                        body TEXT,
                        created_at TEXT NOT NULL
                    )
                    """
                )
            )
            conn.execute(text("CREATE INDEX IF NOT EXISTS cached_messages_room_created_idx ON cached_messages(room_id, created_at)"))

            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS cached_images (
                        event_id TEXT PRIMARY KEY,
                        room_id TEXT NOT NULL,
                        room_name TEXT,
                        user_id TEXT NOT NULL,
                        displayname TEXT NOT NULL,
                        mxc_url TEXT NOT NULL,
                        body TEXT,
                        mimetype TEXT,
                        created_at TEXT NOT NULL
                    )
                    """
                )
            )
            conn.execute(text("CREATE INDEX IF NOT EXISTS cached_images_room_created_idx ON cached_images(room_id, created_at)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS cached_images_user_idx ON cached_images(displayname)"))

    def add(self, room_id: str, room_name: str | None, user_id: str, displayname: str, url: str, metadata: URLMetadata) -> None:
        domain = urlparse(url).netloc.lower()
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO cached_urls (room_id, room_name, user_id, displayname, url, title, description, image_url, domain, created_at)
                    VALUES (:room_id, :room_name, :user_id, :displayname, :url, :title, :description, :image_url, :domain, :created_at)
                    """
                ),
                {
                    "room_id": room_id,
                    "room_name": room_name,
                    "user_id": user_id,
                    "displayname": displayname,
                    "url": url,
                    "title": metadata.title,
                    "description": metadata.description,
                    "image_url": metadata.image_url,
                    "domain": domain,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
            )

    def add_message(
        self,
        event_id: str,
        room_id: str,
        room_name: str | None,
        user_id: str,
        displayname: str,
        msgtype: str,
        body: str | None,
        created_at: str | None = None,
    ) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT OR REPLACE INTO cached_messages
                    (event_id, room_id, room_name, user_id, displayname, msgtype, body, created_at)
                    VALUES (:event_id, :room_id, :room_name, :user_id, :displayname, :msgtype, :body, :created_at)
                    """
                ),
                {
                    "event_id": event_id,
                    "room_id": room_id,
                    "room_name": room_name,
                    "user_id": user_id,
                    "displayname": displayname,
                    "msgtype": msgtype,
                    "body": body,
                    "created_at": created_at or datetime.now(timezone.utc).isoformat(),
                },
            )

    def add_image(
        self,
        event_id: str,
        room_id: str,
        room_name: str | None,
        user_id: str,
        displayname: str,
        mxc_url: str,
        body: str | None,
        mimetype: str | None,
        created_at: str | None = None,
    ) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT OR REPLACE INTO cached_images
                    (event_id, room_id, room_name, user_id, displayname, mxc_url, body, mimetype, created_at)
                    VALUES (:event_id, :room_id, :room_name, :user_id, :displayname, :mxc_url, :body, :mimetype, :created_at)
                    """
                ),
                {
                    "event_id": event_id,
                    "room_id": room_id,
                    "room_name": room_name,
                    "user_id": user_id,
                    "displayname": displayname,
                    "mxc_url": mxc_url,
                    "body": body,
                    "mimetype": mimetype,
                    "created_at": created_at or datetime.now(timezone.utc).isoformat(),
                },
            )

    def recent(self, room_id: str | None = None, limit: int = 25, offset: int = 0) -> list[dict]:
        where = "WHERE room_id = :room_id" if room_id else ""
        params = {"limit": limit, "offset": offset}
        if room_id:
            params["room_id"] = room_id
        return self._rows(
            f"""
            SELECT id, room_id, room_name, user_id, displayname, url, title, description, image_url, domain, created_at
            FROM cached_urls
            {where}
            ORDER BY created_at DESC
            LIMIT :limit
            OFFSET :offset
            """,
            params,
        )

    def by_user(self, room_id: str, username: str, limit: int) -> list[dict]:
        return self._rows(
            """
            SELECT id, room_id, room_name, user_id, displayname, url, title, description, image_url, domain, created_at
            FROM cached_urls
            WHERE room_id = :room_id AND lower(displayname) LIKE :username
            ORDER BY created_at DESC
            LIMIT :limit
            """,
            {"room_id": room_id, "username": f"%{username.lower()}%", "limit": limit},
        )

    def search(self, query: str, room_id: str | None = None, limit: int = 50, offset: int = 0) -> list[dict]:
        where_room = "AND room_id = :room_id" if room_id else ""
        params = {"query": f"%{query.lower()}%", "limit": limit, "offset": offset}
        if room_id:
            params["room_id"] = room_id
        return self._rows(
            f"""
            SELECT id, room_id, room_name, user_id, displayname, url, title, description, image_url, domain, created_at
            FROM cached_urls
            WHERE (lower(url) LIKE :query OR lower(coalesce(title, '')) LIKE :query
                   OR lower(displayname) LIKE :query)
            {where_room}
            ORDER BY created_at DESC
            LIMIT :limit
            OFFSET :offset
            """,
            params,
        )

    def count(self, query: str = "", room_id: str | None = None) -> int:
        where_room = "AND room_id = :room_id" if room_id and query else "WHERE room_id = :room_id" if room_id else ""
        params: dict[str, str] = {}
        if room_id:
            params["room_id"] = room_id
        if query:
            params["query"] = f"%{query.lower()}%"
            sql = f"""
            SELECT count(*) AS count
            FROM cached_urls
            WHERE (lower(url) LIKE :query OR lower(coalesce(title, '')) LIKE :query
                   OR lower(displayname) LIKE :query)
            {where_room}
            """
        else:
            sql = f"SELECT count(*) AS count FROM cached_urls {where_room}"
        rows = self._rows(sql, params)
        return int(rows[0]["count"]) if rows else 0

    def images(self, room_id: str | None = None, limit: int = 50, offset: int = 0) -> list[dict]:
        where = "WHERE room_id = :room_id" if room_id else ""
        params = {"limit": limit, "offset": offset}
        if room_id:
            params["room_id"] = room_id
        return self._rows(
            f"""
            SELECT event_id, room_id, room_name, user_id, displayname, mxc_url, body, mimetype, created_at
            FROM cached_images
            {where}
            ORDER BY created_at DESC
            LIMIT :limit
            OFFSET :offset
            """,
            params,
        )

    def count_images(self, room_id: str | None = None) -> int:
        where = "WHERE room_id = :room_id" if room_id else ""
        params = {"room_id": room_id} if room_id else {}
        rows = self._rows(f"SELECT count(*) AS count FROM cached_images {where}", params)
        return int(rows[0]["count"]) if rows else 0

    def image_context(self, row: dict) -> tuple[dict | None, dict | None]:
        before = self._rows(
            """
            SELECT event_id, displayname, body, created_at
            FROM cached_messages
            WHERE room_id = :room_id AND created_at < :created_at
            ORDER BY created_at DESC
            LIMIT 1
            """,
            {"room_id": row["room_id"], "created_at": row["created_at"]},
        )
        after = self._rows(
            """
            SELECT event_id, displayname, body, created_at
            FROM cached_messages
            WHERE room_id = :room_id AND created_at > :created_at
            ORDER BY created_at ASC
            LIMIT 1
            """,
            {"room_id": row["room_id"], "created_at": row["created_at"]},
        )
        return (before[0] if before else None, after[0] if after else None)

    def mimetype_for_mxc(self, mxc_url: str) -> str | None:
        rows = self._rows(
            """
            SELECT mimetype
            FROM cached_images
            WHERE mxc_url = :mxc_url AND mimetype IS NOT NULL AND mimetype != ''
            ORDER BY created_at DESC
            LIMIT 1
            """,
            {"mxc_url": mxc_url},
        )
        return rows[0]["mimetype"] if rows else None

    def room_id_for_name(self, room_name: str) -> str | None:
        rows = self._rows(
            """
            SELECT room_id, count(*) AS count
            FROM cached_urls
            WHERE lower(coalesce(room_name, '')) = :room_name
            GROUP BY room_id
            ORDER BY count DESC
            LIMIT 1
            """,
            {"room_name": room_name.lower()},
        )
        return rows[0]["room_id"] if rows else None

    def _rows(self, sql: str, params: dict) -> list[dict]:
        with self.engine.begin() as conn:
            result = conn.execute(text(sql), params)
            keys = list(result.keys())
            rows = result.fetchall()
        return [dict(zip(keys, row)) for row in rows]


class URLCacheBot(Plugin):
    async def start(self) -> None:
        self.config.load_and_update()
        self.db = URLCacheDB(self.database)

    @classmethod
    def get_config_class(cls) -> Type[BaseProxyConfig]:
        return Config

    def _monitored_rooms(self) -> set[str]:
        return set(self.config["monitored_rooms"] or [])

    def _ignored_users(self) -> set[str]:
        return set(self.config["ignored_users"] or [])

    def _should_monitor(self, evt: MessageEvent) -> bool:
        if str(evt.sender) in self._ignored_users() or str(evt.sender) == str(self.client.mxid):
            return False
        monitored = self._monitored_rooms()
        if monitored:
            return str(evt.room_id) in monitored
        return bool(self.config["enable_auto_monitoring"])

    async def _send_text(self, evt: MessageEvent, body: str) -> None:
        await evt.respond(TextMessageEventContent(msgtype=MessageType.TEXT, body=body), reply=True)

    def _extract_urls(self, text_value: str) -> list[str]:
        urls = []
        for match in URL_RE.findall(text_value or ""):
            url = match.rstrip(TRAILING_PUNCT)
            if url and url not in urls:
                urls.append(url)
        return urls

    async def _displayname(self, evt: MessageEvent) -> str:
        try:
            members = await self.client.get_joined_members(evt.room_id)
            member = members.get(evt.sender) or members.get(str(evt.sender))
            displayname = " ".join((getattr(member, "displayname", "") or "").split())
            if displayname:
                return displayname
        except Exception:
            pass
        sender = str(evt.sender)
        return sender[1:].split(":", 1)[0] if sender.startswith("@") and ":" in sender else sender

    async def _room_name(self, evt: MessageEvent) -> str | None:
        try:
            state = await self.client.get_state_event(evt.room_id, EventType.ROOM_NAME)
            name = " ".join((getattr(state, "name", None) or state.get("name", "")).split())
            if name:
                return name
        except Exception:
            pass
        try:
            state = await self.client.get_state_event(evt.room_id, EventType.ROOM_CANONICAL_ALIAS)
            alias = getattr(state, "canonical_alias", None) or state.get("alias") or state.get("canonical_alias")
            if alias:
                return alias
        except Exception:
            pass
        return None

    def _content_value(self, content, key: str, default=None):
        if isinstance(content, dict):
            return content.get(key, default)
        return getattr(content, key, default)

    def _content_info_value(self, content, key: str, default=None):
        info = self._content_value(content, "info", {}) or {}
        if isinstance(info, dict):
            return info.get(key, default)
        return getattr(info, key, default)

    def _direct_image(self, url: str) -> str | None:
        path = urlparse(url).path.lower()
        return url if any(path.endswith(ext) for ext in IMAGE_EXTENSIONS) else None

    def _reddit_slug_title(self, url: str) -> str | None:
        path = urlparse(url).path
        match = re.search(r"/comments/[^/]+/([^/?#]+)/?", path)
        if match:
            value = unquote(match.group(1)).replace("_", " ").replace("-", " ")
        elif re.search(r"/r/[^/]+/s/[^/]+", path):
            subreddit = path.strip("/").split("/", 2)[1]
            value = f"Reddit r/{subreddit} short link"
        elif path.startswith("/user/"):
            user = path.strip("/").split("/", 1)[1]
            value = f"Reddit user {user}"
        else:
            return "Reddit link"
        value = " ".join(value.split())
        return value[:1].upper() + value[1:] if value else None

    def _path_fallback_title(self, url: str, domain: str) -> str | None:
        parts = [unquote(part) for part in urlparse(url).path.split("/") if part]
        if not parts:
            return None
        value = parts[-1]
        if value.lower() in {"index", "home", "main", "default"} and len(parts) > 1:
            value = parts[-2]
        value = re.sub(r"\.[a-z0-9]{1,6}$", "", value, flags=re.I)
        value = re.sub(r"[-_+]+", " ", value)
        value = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", value)
        value = " ".join(value.split())
        if not value or len(value) < 3 or value.lower() == domain.lower():
            return None
        return value[:1].upper() + value[1:]

    def _good_title(self, title: str | None, domain: str) -> str | None:
        if not title:
            return None
        title = " ".join(title.split())
        lower = title.lower()
        if lower == domain.lower() or any(part in lower for part in BAD_TITLE_PARTS):
            return None
        return title

    def _plain_tweet_text(self, value: str) -> str:
        value = re.sub(r"<br\s*/?>", " ", value, flags=re.I)
        value = re.sub(r"<[^>]+>", " ", value)
        value = html.unescape(value)
        value = re.sub(r"\s+", " ", value).strip()
        return value[:300]

    async def _fetch_oembed(self, session: ClientSession, endpoint: str) -> dict | None:
        try:
            async with session.get(endpoint, headers={"User-Agent": "Mozilla/5.0"}) as response:
                if response.status >= 400:
                    return None
                return json.loads(await response.text())
        except Exception:
            return None

    async def _fetch_metadata(self, url: str) -> URLMetadata:
        image_url = self._direct_image(url)
        metadata = URLMetadata(image_url=image_url)
        parsed = urlparse(url)
        domain = parsed.netloc.lower().removeprefix("www.")
        try:
            timeout = ClientTimeout(total=int(self.config["url_timeout"] or 10))
            async with ClientSession(timeout=timeout) as session:
                if domain in {"youtube.com", "m.youtube.com", "youtu.be"}:
                    data = await self._fetch_oembed(
                        session,
                        f"https://www.youtube.com/oembed?url={quote(url, safe='')}&format=json",
                    )
                    if data:
                        return URLMetadata(
                            title=data.get("title"),
                            description=data.get("author_name"),
                            image_url=data.get("thumbnail_url") or image_url,
                        )

                if domain in {"x.com", "twitter.com"}:
                    oembed_url = re.sub(r"/photo/\d+/?$", "", url.split("?", 1)[0])
                    data = await self._fetch_oembed(
                        session,
                        f"https://publish.twitter.com/oembed?url={quote(oembed_url, safe='')}",
                    )
                    if data:
                        return URLMetadata(
                            title=f"X: {data.get('author_name')}" if data.get("author_name") else "X",
                            description=self._plain_tweet_text(data.get("html", "")),
                            image_url=image_url,
                        )

                async with session.get(url, headers={"User-Agent": "DiatribeURLCache/1.0"}) as response:
                    if response.status >= 400:
                        if domain == "reddit.com":
                            metadata.title = self._reddit_slug_title(url)
                        metadata.title = metadata.title or self._path_fallback_title(url, domain)
                        return metadata
                    content_type = response.headers.get("content-type", "")
                    if "html" not in content_type.lower():
                        metadata.title = metadata.title or self._path_fallback_title(url, domain)
                        return metadata
                    parser = TitleParser()
                    parser.feed(await response.text(errors="ignore"))
                    title = parser.first_meta("og:title", "twitter:title") or parser.title
                    description = parser.first_meta("og:description", "twitter:description", "description")
                    page_image = parser.first_meta("og:image", "twitter:image", "twitter:image:src")
                    title = self._good_title(title, domain)
                    if domain == "reddit.com" and not title:
                        title = self._reddit_slug_title(url)
                    if not title:
                        title = self._path_fallback_title(url, domain)
                    max_length = int(self.config["max_title_length"] or 200)
                    metadata.title = title[:max_length] if title else metadata.title
                    metadata.description = description[:300] if description else None
                    metadata.image_url = urljoin(url, page_image) if page_image else metadata.image_url
                    return metadata
        except Exception as e:
            self.log.debug(f"Could not fetch metadata for {url}: {e}")
            if domain == "reddit.com":
                metadata.title = self._reddit_slug_title(url)
            metadata.title = metadata.title or self._path_fallback_title(url, domain)
            return metadata

    @event.on(EventType.ROOM_MESSAGE)
    async def on_message(self, evt: MessageEvent) -> None:
        if not self._should_monitor(evt):
            return

        msgtype = self._content_value(evt.content, "msgtype")
        if msgtype not in {MessageType.TEXT, MessageType.NOTICE, MessageType.IMAGE}:
            return

        displayname = await self._displayname(evt)
        room_name = await self._room_name(evt)
        body = self._content_value(evt.content, "body", "")
        event_id = str(getattr(evt, "event_id", "") or f"{evt.room_id}:{evt.sender}:{datetime.now(timezone.utc).isoformat()}")

        if msgtype in {MessageType.TEXT, MessageType.NOTICE}:
            self.db.add_message(event_id, str(evt.room_id), room_name, str(evt.sender), displayname, str(msgtype), body)
            urls = self._extract_urls(body)
            for url in urls:
                metadata = await self._fetch_metadata(url)
                self.db.add(str(evt.room_id), room_name, str(evt.sender), displayname, url, metadata)
            return

        mxc_url = self._content_value(evt.content, "url")
        if msgtype == MessageType.IMAGE and mxc_url:
            mimetype = self._content_info_value(evt.content, "mimetype")
            self.db.add_image(event_id, str(evt.room_id), room_name, str(evt.sender), displayname, mxc_url, body, mimetype)

    def _format_entry(self, row: dict) -> str:
        title = f" - {row['title']}" if row.get("title") else ""
        posted = self._short_time(row["created_at"])
        return f"{posted} - {row['displayname']}: {row['url']}{title}"

    def _format_rows(self, rows: list[dict], heading: str) -> str:
        if not rows:
            return "No URLs found."
        lines = [heading]
        for row in rows:
            lines.append(f"- {self._format_entry(row)}")
        return "\n".join(lines)

    def _web_url(self, room_name: str | None = None, view: str | None = None) -> str:
        if not self.webapp_url:
            return "Web UI is not enabled."
        if room_name:
            base = str(self.webapp_url / self._room_path(room_name))
        else:
            base = f"{self.webapp_url}/"
        return f"{base}?{urlencode({'view': view})}" if view else base

    def _room_path(self, room_name: str | None) -> str:
        if not room_name:
            return ""
        normalized = room_name.strip().lower()
        while True:
            unquoted = unquote(normalized)
            if unquoted == normalized:
                break
            normalized = unquoted
        normalized = normalized.removeprefix("#")
        return normalized

    @command.new("url", require_subcommand=False, must_consume_args=False, help="Search cached URLs.")
    @command.argument("args_text", pass_raw=True, required=False)
    async def url(self, evt: MessageEvent, args_text: str = "") -> None:
        args_text = (args_text or "").strip()
        parts = args_text.split()
        room_id = str(evt.room_id)

        if not args_text:
            await self._send_text(evt, self._web_url(await self._room_name(evt)))
            return

        if args_text == "help":
            await self._send_text(
                evt,
                "Usage: !url | !url 10 | !url username [count] | !url search query | !url web | !url images"
            )
            return

        if args_text == "web":
            await self._send_text(evt, self._web_url(await self._room_name(evt)))
            return

        if args_text in {"images", "gallery"}:
            await self._send_text(evt, self._web_url(await self._room_name(evt), view="images"))
            return

        if parts[0] == "search":
            query = args_text[len("search") :].strip()
            if not query:
                await self._send_text(evt, "Usage: !url search query")
                return
            await self._send_text(evt, self._format_rows(self.db.search(query, room_id, 10), f"URL search: {query}"))
            return

        if len(parts) == 1 and parts[0].isdigit():
            count = max(1, min(20, int(parts[0])))
            await self._send_text(evt, self._format_rows(self.db.recent(room_id, count), f"Recent {count} URLs:"))
            return

        username = parts[0]
        count = 5
        if len(parts) > 1 and parts[1].isdigit():
            count = max(1, min(20, int(parts[1])))
        await self._send_text(evt, self._format_rows(self.db.by_user(room_id, username, count), f"URLs from {username}:"))

    @web_handler.get("/")
    async def web_index(self, request: web.Request) -> web.Response:
        view = request.query.get("view", "urls").strip().lower()
        query = request.query.get("q", "").strip()
        room_id = request.query.get("room", "").strip() or None
        page_size = self._page_size(request)
        page = self._page(request)
        if view == "images":
            total = self.db.count_images(room_id)
            page = self._clamp_page(page, page_size, total)
            offset = (page - 1) * page_size
            rows = self.db.images(room_id, page_size, offset)
            response_html = self._render_images_html(rows, room_id, page=page, page_size=page_size, total=total, base_path="")
        else:
            total = self.db.count(query, room_id)
            page = self._clamp_page(page, page_size, total)
            offset = (page - 1) * page_size
            rows = self.db.search(query, room_id, page_size, offset) if query else self.db.recent(room_id, page_size, offset)
            response_html = self._render_html(rows, query, room_id, page=page, page_size=page_size, total=total, base_path="")
        return web.Response(
            text=response_html,
            content_type="text/html",
        )

    @web_handler.get("/media")
    async def web_media(self, request: web.Request) -> web.Response:
        mxc_url = request.query.get("mxc", "").strip()
        parsed = urlparse(mxc_url)
        if parsed.scheme != "mxc" or not parsed.netloc or not parsed.path.strip("/"):
            return web.Response(status=400, text="Invalid Matrix media URL")
        try:
            data = await self.client.download_media(mxc_url)
        except Exception as e:
            self.log.warning(f"Could not proxy Matrix media {mxc_url}: {e}")
            return web.Response(status=502, text="Could not fetch Matrix media")
        return web.Response(
            body=data,
            content_type=self.db.mimetype_for_mxc(mxc_url) or "application/octet-stream",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @web_handler.get("/{room_name}")
    async def web_room(self, request: web.Request) -> web.Response:
        room_name = request.match_info["room_name"].strip()
        room_id = self.db.room_id_for_name(room_name)
        if not room_id and not room_name.startswith("#"):
            room_id = self.db.room_id_for_name(f"#{room_name}")
        if not room_id:
            return web.Response(status=404, text=f"No cached URLs for room {room_name}")
        view = request.query.get("view", "urls").strip().lower()
        query = request.query.get("q", "").strip()
        page_size = self._page_size(request)
        page = self._page(request)
        if view == "images":
            total = self.db.count_images(room_id)
            page = self._clamp_page(page, page_size, total)
            offset = (page - 1) * page_size
            rows = self.db.images(room_id, page_size, offset)
            response_html = self._render_images_html(rows, room_id, room_name, page, page_size, total, self._encoded_room_path(room_name))
        else:
            total = self.db.count(query, room_id)
            page = self._clamp_page(page, page_size, total)
            offset = (page - 1) * page_size
            rows = self.db.search(query, room_id, page_size, offset) if query else self.db.recent(room_id, page_size, offset)
            response_html = self._render_html(rows, query, room_id, room_name, page, page_size, total, self._encoded_room_path(room_name))
        return web.Response(
            text=response_html,
            content_type="text/html",
        )

    def _page_size(self, request: web.Request) -> int:
        value = request.query.get("limit", "").strip().lower()
        if value.isdigit():
            return max(1, min(500, int(value)))
        return 200

    def _page(self, request: web.Request) -> int:
        value = request.query.get("page", "").strip()
        if value.isdigit():
            return max(1, int(value))
        return 1

    def _clamp_page(self, page: int, page_size: int, total: int) -> int:
        total_pages = max(1, (total + page_size - 1) // page_size)
        return min(max(1, page), total_pages)

    def _page_href(self, base_path: str, query: str, page: int, page_size: int, view: str = "urls") -> str:
        params = {"page": str(page), "limit": str(page_size)}
        if view != "urls":
            params["view"] = view
        if query:
            params["q"] = query
        suffix = urlencode(params)
        return f"{base_path}?{suffix}" if suffix else base_path

    def _pagination_html(self, base_path: str, query: str, page: int, page_size: int, total: int, view: str = "urls") -> str:
        total_pages = max(1, (total + page_size - 1) // page_size)
        start = 0 if total == 0 else (page - 1) * page_size + 1
        end = min(total, page * page_size)
        prev_link = f"<a href='{html.escape(self._page_href(base_path, query, page - 1, page_size, view))}'>Prev</a>" if page > 1 else "<span>Prev</span>"
        next_link = f"<a href='{html.escape(self._page_href(base_path, query, page + 1, page_size, view))}'>Next</a>" if page < total_pages else "<span>Next</span>"
        action = html.escape(base_path)
        q_input = f"<input type='hidden' name='q' value='{html.escape(query)}'>" if query else ""
        view_input = f"<input type='hidden' name='view' value='{html.escape(view)}'>" if view != "urls" else ""
        return (
            "<nav class='pager'>"
            f"{prev_link}"
            f"<form class='pager-form' method='get' action='{action}'>"
            f"{q_input}"
            f"{view_input}"
            f"<input type='hidden' name='limit' value='{page_size}'>"
            f"<label>Page <input name='page' type='number' min='1' max='{total_pages}' value='{page}' onchange='this.form.requestSubmit()'></label>"
            f"<span>of {total_pages}</span>"
            "</form>"
            f"<span>{start}-{end} of {total}</span>"
            f"{next_link}"
            "</nav>"
        )

    def _render_html(
        self,
        rows: list[dict],
        query: str,
        room_id: str | None,
        room_name: str | None = None,
        page: int = 1,
        page_size: int = 200,
        total: int = 0,
        base_path: str | None = None,
    ) -> str:
        title_text = room_name or self.config["web_title"] or "URL Cache"
        title = html.escape(title_text)
        q = html.escape(query)
        limit_value = html.escape(str(page_size))
        room_view = room_name is not None
        items = "\n".join(self._render_row(row, include_room=not room_view) for row in rows) or f"<tr><td colspan='{4 if room_view else 5}'>No URLs found.</td></tr>"
        base_path = base_path if base_path is not None else self._encoded_room_path(room_name) if room_name else ""
        pagination = self._pagination_html(base_path, query, page, page_size, total)
        tabs = self._tabs_html(base_path, "urls", page_size)
        search_form = f"""
    <form class="search" method="get">
      <input name="q" placeholder="Search URL, title, user" value="{q}">
      <input type="hidden" name="limit" value="{limit_value}">
      <input type="hidden" name="page" value="1">
      <button type="submit">Search</button>
    </form>"""
        headers = "<tr><th>Date</th><th>User</th><th>URL</th><th>Title</th></tr>" if room_view else "<tr><th>Date</th><th>User</th><th>Room</th><th>URL</th><th>Title</th></tr>"
        return f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title}</title>
  <style>
    body {{ font-family: system-ui, -apple-system, Segoe UI, sans-serif; margin: 0; background: #f6f7f9; color: #1f2933; }}
    header {{ background: #243447; color: white; padding: 18px 24px; }}
    main {{ margin: 0 auto; padding: 18px; }}
    form.search {{ display: grid; grid-template-columns: 1fr auto; gap: 8px; margin-bottom: 14px; max-width: 1180px; }}
    input, button {{ font: inherit; padding: 10px 12px; border: 1px solid #ccd3dd; border-radius: 6px; }}
    button {{ background: #1f7a8c; color: white; border-color: #1f7a8c; cursor: pointer; }}
    .tabs {{ display: flex; gap: 8px; margin: 0 0 14px; }}
    .tabs a {{ padding: 8px 12px; border: 1px solid #cbd5e1; border-radius: 6px; background: white; color: #095d7e; text-decoration: none; }}
    .tabs a.active {{ background: #1f7a8c; border-color: #1f7a8c; color: white; }}
    .pager {{ display: flex; align-items: center; gap: 12px; margin: 12px 0; color: #475467; }}
    .pager a, .pager span {{ padding: 6px 8px; }}
    .pager a {{ border: 1px solid #cbd5e1; border-radius: 6px; background: white; text-decoration: none; }}
    .pager span {{ color: #667085; }}
    .pager-form {{ display: flex; align-items: center; gap: 6px; margin: 0; }}
    .pager-form input {{ width: 3.2ch; padding: 4px 5px; text-align: right; }}
    .table-wrap {{ overflow-x: auto; }}
    table {{ min-width: 100%; width: max-content; border-collapse: collapse; background: white; border: 1px solid #d8dee8; }}
    th, td {{ text-align: left; padding: 10px; border-bottom: 1px solid #edf0f4; vertical-align: middle; white-space: nowrap; }}
    th {{ background: #eef2f7; font-size: 13px; }}
    a {{ color: #095d7e; }}
    .muted {{ color: #667085; font-size: 13px; }}
    td.url {{ width: 560px; max-width: 560px; }}
    td.url .url-inner {{ position: relative; display: flex; align-items: center; gap: 8px; max-width: 560px; }}
    td.url a {{ display: block; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
    .thumb {{ width: 42px; height: 32px; flex: 0 0 auto; object-fit: cover; border-radius: 4px; border: 1px solid #d8dee8; background: #eef2f7; }}
    .preview {{ display: none; position: absolute; z-index: 20; left: 50px; top: 34px; max-width: 420px; max-height: 300px; border: 1px solid #b9c2cf; border-radius: 6px; box-shadow: 0 12px 30px rgba(15, 23, 42, 0.25); background: white; }}
    td.url .url-inner:hover .preview {{ display: block; }}
    td.title {{ white-space: normal; }}
    .title-text, .description {{ display: block; white-space: nowrap; }}
    .description {{ margin-top: 4px; color: #475467; }}
    td.room {{ max-width: 220px; white-space: normal; overflow-wrap: anywhere; }}
    @media (max-width: 760px) {{ form.search {{ grid-template-columns: 1fr; }} table {{ font-size: 14px; }} }}
  </style>
</head>
<body>
  <header><h1>{title}</h1></header>
  <main>
    {tabs}
    {search_form}
    {pagination}
    <div class="table-wrap">
      <table>
        <thead>{headers}</thead>
        <tbody>{items}</tbody>
      </table>
    </div>
    {pagination}
  </main>
</body>
</html>"""

    def _render_images_html(
        self,
        rows: list[dict],
        room_id: str | None,
        room_name: str | None = None,
        page: int = 1,
        page_size: int = 200,
        total: int = 0,
        base_path: str | None = None,
    ) -> str:
        title_text = room_name or self.config["web_title"] or "URL Cache"
        title = html.escape(title_text)
        room_view = room_name is not None
        base_path = base_path if base_path is not None else self._encoded_room_path(room_name) if room_name else ""
        pagination = self._pagination_html(base_path, "", page, page_size, total, view="images")
        tabs = self._tabs_html(base_path, "images", page_size)
        cards = []
        for row in rows:
            before, after = self.db.image_context(row)
            cards.append(self._render_image_card(row, before, after, include_room=not room_view))
        items = "\n".join(cards) or "<p class='empty'>No images found.</p>"
        return f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title} Images</title>
  <style>
    body {{ font-family: system-ui, -apple-system, Segoe UI, sans-serif; margin: 0; background: #f6f7f9; color: #1f2933; }}
    header {{ background: #243447; color: white; padding: 18px 24px; }}
    main {{ margin: 0 auto; padding: 18px; }}
    a {{ color: #095d7e; }}
    .tabs {{ display: flex; gap: 8px; margin: 0 0 14px; }}
    .tabs a {{ padding: 8px 12px; border: 1px solid #cbd5e1; border-radius: 6px; background: white; color: #095d7e; text-decoration: none; }}
    .tabs a.active {{ background: #1f7a8c; border-color: #1f7a8c; color: white; }}
    .pager {{ display: flex; align-items: center; gap: 12px; margin: 12px 0; color: #475467; }}
    .pager a, .pager span {{ padding: 6px 8px; }}
    .pager a {{ border: 1px solid #cbd5e1; border-radius: 6px; background: white; text-decoration: none; }}
    .pager span {{ color: #667085; }}
    .pager-form {{ display: flex; align-items: center; gap: 6px; margin: 0; }}
    .pager-form input {{ width: 3.2ch; padding: 4px 5px; text-align: right; }}
    .gallery {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 14px; }}
    .image-card {{ background: white; border: 1px solid #d8dee8; border-radius: 6px; overflow: hidden; display: flex; flex-direction: column; min-width: 0; }}
    .image-card img {{ width: 100%; aspect-ratio: 1 / 1; object-fit: cover; background: #eef2f7; }}
    .image-meta {{ padding: 10px; display: grid; gap: 7px; }}
    .posted {{ color: #667085; font-size: 13px; }}
    .caption {{ font-weight: 600; overflow-wrap: anywhere; }}
    .context {{ border-top: 1px solid #edf0f4; padding-top: 7px; color: #475467; font-size: 13px; display: grid; gap: 5px; }}
    .context div, .room {{ overflow-wrap: anywhere; }}
    .empty {{ background: white; border: 1px solid #d8dee8; border-radius: 6px; padding: 18px; }}
  </style>
</head>
<body>
  <header><h1>{title} Images</h1></header>
  <main>
    {tabs}
    {pagination}
    <section class="gallery">{items}</section>
    {pagination}
  </main>
</body>
</html>"""

    def _render_row(self, row: dict, include_room: bool = True) -> str:
        title = html.escape(row.get("title") or row["domain"])
        description = html.escape(row.get("description") or "")
        url = html.escape(row["url"])
        image_url = html.escape(row.get("image_url") or self._direct_image(row["url"]) or "")
        image_html = ""
        if image_url:
            image_html = f"<img class='thumb' src='{image_url}' loading='lazy' alt=''><img class='preview' src='{image_url}' loading='lazy' alt=''>"
        room_cell = ""
        if include_room:
            room_name = row.get("room_name") or row["room_id"]
            room_href = self._web_url(room_name) if row.get("room_name") else self._web_url()
            room_cell = f"<td class='room'><a href='{html.escape(room_href)}'>{html.escape(room_name)}</a></td>"
        title_html = f"<span class='title-text'>{title}</span>"
        if description:
            title_html += f"<div class='description'>{description}</div>"
        return (
            "<tr>"
            f"<td class='muted'>{html.escape(self._short_time(row['created_at']))}</td>"
            f"<td>{html.escape(row['displayname'])}</td>"
            f"{room_cell}"
            f"<td class='url'><div class='url-inner'>{image_html}<a href='{url}' rel='noopener noreferrer'>{url}</a></div></td>"
            f"<td class='title'>{title_html}</td>"
            "</tr>"
        )

    def _render_image_card(self, row: dict, before: dict | None = None, after: dict | None = None, include_room: bool = True) -> str:
        image_url = html.escape(self._mxc_download_url(row["mxc_url"]))
        caption = html.escape(row.get("body") or "Image")
        posted = html.escape(self._short_time(row["created_at"]))
        sender = html.escape(row["displayname"])
        room_html = ""
        if include_room:
            room_name = row.get("room_name") or row["room_id"]
            room_href = self._web_url(room_name, view="images") if row.get("room_name") else self._web_url(view="images")
            room_html = f"<div class='room'><a href='{html.escape(room_href)}'>{html.escape(room_name)}</a></div>"
        before_html = self._context_line("Before", before)
        after_html = self._context_line("After", after)
        return (
            "<article class='image-card'>"
            f"<a href='{image_url}'><img src='{image_url}' loading='lazy' alt=''></a>"
            "<div class='image-meta'>"
            f"<div class='posted'>{posted} - {sender}</div>"
            f"{room_html}"
            f"<div class='caption'>{caption}</div>"
            f"<div class='context'>{before_html}{after_html}</div>"
            "</div>"
            "</article>"
        )

    def _context_line(self, label: str, row: dict | None) -> str:
        if not row or not row.get("body"):
            return f"<div><strong>{html.escape(label)}:</strong> <span class='muted'>none cached</span></div>"
        body = html.escape(" ".join(str(row["body"]).split()))
        sender = html.escape(row.get("displayname") or "")
        return f"<div><strong>{html.escape(label)}:</strong> {sender}: {body}</div>"

    def _tabs_html(self, base_path: str, active: str, page_size: int) -> str:
        urls_href = html.escape(self._page_href(base_path, "", 1, page_size))
        images_href = html.escape(self._page_href(base_path, "", 1, page_size, view="images"))
        urls_class = " class='active'" if active == "urls" else ""
        images_class = " class='active'" if active == "images" else ""
        return f"<nav class='tabs'><a{urls_class} href='{urls_href}'>URLs</a><a{images_class} href='{images_href}'>Images</a></nav>"

    def _mxc_download_url(self, mxc_url: str) -> str:
        parsed = urlparse(mxc_url)
        if parsed.scheme != "mxc" or not parsed.netloc or not parsed.path.strip("/"):
            return mxc_url
        if not self.webapp_url:
            return mxc_url
        return f"{str(self.webapp_url).rstrip('/')}/media?{urlencode({'mxc': mxc_url})}"

    def _short_time(self, value: str) -> str:
        try:
            dt = _parse_stored_time(value)
            dt = dt.astimezone(_pacific_timezone(dt))
            return f"{dt.month}/{dt.day}/{dt.strftime('%y')} - {dt.strftime('%-I:%M %p')} PT"
        except Exception:
            return str(value)

    def _encoded_room_path(self, room_name: str | None) -> str:
        path = self._room_path(room_name)
        return quote(path, safe="") if path else ""


def _parse_stored_time(value: str) -> datetime:
    dt = datetime.fromisoformat(str(value))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _pacific_timezone(dt: datetime) -> timezone:
    utc = dt.astimezone(timezone.utc)
    year = utc.year
    dst_start = _nth_weekday_utc(year, 3, 6, 2, 10)
    dst_end = _nth_weekday_utc(year, 11, 6, 1, 9)
    return PACIFIC_DAYLIGHT if dst_start <= utc < dst_end else PACIFIC_STANDARD


def _nth_weekday_utc(year: int, month: int, weekday: int, nth: int, hour: int) -> datetime:
    first = datetime(year, month, 1, hour, tzinfo=timezone.utc)
    days = (weekday - first.weekday()) % 7 + (nth - 1) * 7
    return first + timedelta(days=days)
