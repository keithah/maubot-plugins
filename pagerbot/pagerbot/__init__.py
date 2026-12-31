import base64
import io
import mimetypes
import re
import asyncio
import secrets
from datetime import datetime, timedelta, timezone
from typing import Type

from aiohttp import BasicAuth, ClientSession, web
from android_sms_gateway import client as sms_client
from android_sms_gateway import domain as sms_domain
from android_sms_gateway import enums as sms_enums
from maubot import MessageEvent, Plugin
from maubot.handlers import command, web as web_handler
from mautrix.types import MessageType, RoomCreatePreset, TextMessageEventContent
from mautrix.util.config import BaseProxyConfig, ConfigUpdateHelper
from sqlalchemy import text


USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,32}$")
PHONE_RE = re.compile(r"^\+[1-9][0-9]{6,14}$")
MMS_EVENTS = {"sms:received", "mms:received", "mms:downloaded"}


class Config(BaseProxyConfig):
    def do_update(self, helper: ConfigUpdateHelper) -> None:
        helper.copy("sms_gate.endpoint")
        helper.copy("sms_gate.username")
        helper.copy("sms_gate.password")
        helper.copy("sms_gate.device_id")
        helper.copy("sms_gate.access_token")
        helper.copy("sms_gate.refresh_token")
        helper.copy("sms_gate.token_expires_at")
        helper.copy("matrix_media_base_url")
        helper.copy("inbound_room_id")
        helper.copy("webhook_secret")
        helper.copy("admins")
        helper.copy("allowed_users")
        helper.copy("allowed_rooms")
        helper.copy("message_prefix")


class PagerDatabase:
    def __init__(self, engine) -> None:
        self.engine = engine
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS pager_contacts (
                        username TEXT PRIMARY KEY,
                        phone_number TEXT NOT NULL,
                        added_by TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS pager_aliases (
                        alias TEXT PRIMARY KEY,
                        target_username TEXT NOT NULL,
                        added_by TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
                )
            )

    def add_contact(self, username: str, phone_number: str, added_by: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO pager_contacts (username, phone_number, added_by, created_at)
                    VALUES (:username, :phone_number, :added_by, :created_at)
                    ON CONFLICT(username) DO UPDATE SET
                        phone_number = excluded.phone_number,
                        added_by = excluded.added_by,
                        created_at = excluded.created_at
                    """
                ),
                {
                    "username": username,
                    "phone_number": phone_number,
                    "added_by": added_by,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
            )

    def remove_contact(self, username: str) -> bool:
        with self.engine.begin() as conn:
            result = conn.execute(
                text("DELETE FROM pager_contacts WHERE username = :username"),
                {"username": username},
            )
            conn.execute(
                text("DELETE FROM pager_aliases WHERE alias = :username OR target_username = :username"),
                {"username": username},
            )
            return result.rowcount > 0

    def add_alias(self, alias: str, target_username: str, added_by: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO pager_aliases (alias, target_username, added_by, created_at)
                    VALUES (:alias, :target_username, :added_by, :created_at)
                    ON CONFLICT(alias) DO UPDATE SET
                        target_username = excluded.target_username,
                        added_by = excluded.added_by,
                        created_at = excluded.created_at
                    """
                ),
                {
                    "alias": alias,
                    "target_username": target_username,
                    "added_by": added_by,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
            )

    def remove_alias(self, alias: str) -> bool:
        with self.engine.begin() as conn:
            result = conn.execute(
                text("DELETE FROM pager_aliases WHERE alias = :alias"),
                {"alias": alias},
            )
            return result.rowcount > 0

    def resolve_username(self, username: str) -> str:
        current = username
        seen = {current}
        with self.engine.begin() as conn:
            for _ in range(10):
                row = conn.execute(
                    text("SELECT target_username FROM pager_aliases WHERE alias = :alias"),
                    {"alias": current},
                ).first()
                if not row:
                    return current
                current = row.target_username
                if current in seen:
                    return username
                seen.add(current)
        return current

    def contact_exists(self, username: str) -> bool:
        with self.engine.begin() as conn:
            row = conn.execute(
                text("SELECT 1 FROM pager_contacts WHERE username = :username"),
                {"username": username},
            ).first()
            return bool(row)

    def get_contact(self, username: str) -> str | None:
        username = self.resolve_username(username)
        with self.engine.begin() as conn:
            row = conn.execute(
                text("SELECT phone_number FROM pager_contacts WHERE username = :username"),
                {"username": username},
            ).first()
            return row.phone_number if row else None

    def get_username_by_phone(self, phone_number: str) -> str | None:
        digits = re.sub(r"\D", "", phone_number)
        with self.engine.begin() as conn:
            row = conn.execute(
                text(
                    """
                    SELECT username FROM pager_contacts
                    WHERE phone_number = :phone_number
                       OR phone_number = :digits
                       OR phone_number = :plus_digits
                       OR phone_number = :plus_us_digits
                    """
                ),
                {
                    "phone_number": phone_number,
                    "digits": digits,
                    "plus_digits": f"+{digits}" if digits else "",
                    "plus_us_digits": f"+1{digits}" if len(digits) == 10 else "",
                },
            ).first()
            return row.username if row else None

    def list_contacts(self) -> list[tuple[str, str, str | None]]:
        with self.engine.begin() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT username, phone_number, NULL AS alias_target FROM pager_contacts
                    UNION ALL
                    SELECT alias AS username, target_username AS phone_number, target_username AS alias_target FROM pager_aliases
                    ORDER BY username
                    """
                )
            )
            return [(row.username, row.phone_number, row.alias_target) for row in rows]


class PagerBot(Plugin):
    async def start(self) -> None:
        self.config.load_and_update()
        if not self.config["webhook_secret"]:
            self.config["webhook_secret"] = secrets.token_urlsafe(32)
            self.config.save()
        self.db = PagerDatabase(self.database)

    @classmethod
    def get_config_class(cls) -> Type[BaseProxyConfig]:
        return Config

    def _admins(self) -> set[str]:
        return set(self.config["admins"] or [])

    def _allowed_users(self) -> set[str]:
        return set(self.config["allowed_users"] or [])

    def _allowed_rooms(self) -> set[str]:
        return set(self.config["allowed_rooms"] or [])

    def _is_admin(self, evt: MessageEvent) -> bool:
        return str(evt.sender) in self._admins()

    def _can_page(self, evt: MessageEvent) -> bool:
        allowed_rooms = self._allowed_rooms()
        allowed_users = self._allowed_users()
        room_allowed = not allowed_rooms or str(evt.room_id) in allowed_rooms
        user_allowed = not allowed_users or str(evt.sender) in self._admins() or str(evt.sender) in allowed_users
        return room_allowed and user_allowed

    async def _require_page_permission(self, evt: MessageEvent) -> bool:
        if self._can_page(evt):
            return True
        await self._send_text(evt, "You are not allowed to use pagerbot here.")
        return False

    async def _require_admin(self, evt: MessageEvent) -> bool:
        if self._is_admin(evt):
            return True
        await self._send_text(evt, "Only pagerbot admins can use that command.")
        return False

    async def _send_text(self, evt: MessageEvent, body: str) -> None:
        await evt.respond(TextMessageEventContent(msgtype=MessageType.TEXT, body=body), reply=True)

    async def _react(self, evt: MessageEvent, reaction: str) -> None:
        try:
            await evt.react(reaction)
        except Exception as e:
            self.log.debug(f"Could not react with {reaction} to {evt.event_id}: {e}")

    async def _is_dm(self, evt: MessageEvent) -> bool:
        try:
            members = await self.client.get_joined_members(evt.room_id)
            member_ids = set(str(member) for member in members)
            admin_room_members = self._admins() | {str(self.client.mxid)}
            return len(member_ids) <= 2 or member_ids <= admin_room_members
        except Exception as e:
            self.log.debug(f"Could not check DM membership for {evt.room_id}: {e}")
            return False

    def _sms_config_ok(self) -> bool:
        return bool(
            self.config["sms_gate.access_token"]
            or (self.config["sms_gate.username"] and self.config["sms_gate.password"])
        )

    def _normalize_username(self, username: str) -> str | None:
        username = username.strip().lower()
        return username if USERNAME_RE.match(username) else None

    def _normalize_phone(self, phone_number: str) -> str | None:
        phone_number = phone_number.strip()
        if PHONE_RE.match(phone_number):
            return phone_number

        digits = re.sub(r"\D", "", phone_number)
        if len(digits) == 10:
            return f"+1{digits}"
        if len(digits) == 11 and digits.startswith("1"):
            return f"+{digits}"
        return None

    def _mask_phone(self, phone_number: str) -> str:
        if len(phone_number) <= 5:
            return phone_number
        return f"{phone_number[:2]}...{phone_number[-4:]}"

    def _fallback_sender_label(self, evt: MessageEvent) -> str:
        sender = str(evt.sender)
        if sender.startswith("@") and ":" in sender:
            return sender[1:].split(":", 1)[0]
        return sender

    async def _sender_label(self, evt: MessageEvent) -> str:
        try:
            members = await self.client.get_joined_members(evt.room_id)
            member = members.get(evt.sender) or members.get(str(evt.sender))
            displayname = re.sub(r"\s+", " ", (getattr(member, "displayname", "") or "").strip())
            if displayname:
                return displayname
        except Exception as e:
            self.log.debug(f"Could not fetch display name for {evt.sender} in {evt.room_id}: {e}")
        return self._fallback_sender_label(evt)

    def _media_url(self, evt: MessageEvent) -> str | None:
        mxc = str(getattr(evt.content, "url", "") or "")
        if not mxc.startswith("mxc://"):
            return None
        try:
            server, media_id = mxc[6:].split("/", 1)
        except ValueError:
            return mxc
        base_url = (self.config["matrix_media_base_url"] or "").rstrip("/")
        if not base_url:
            return mxc
        return f"{base_url}/_matrix/media/v3/download/{server}/{media_id}"

    def _api_base_url(self) -> str:
        endpoint = (self.config["sms_gate.endpoint"] or "").rstrip("/")
        suffix = "/messages"
        if endpoint.endswith(suffix):
            return endpoint[: -len(suffix)]
        return endpoint

    def _token_expires_soon(self) -> bool:
        expires_at = self.config["sms_gate.token_expires_at"]
        if not self.config["sms_gate.access_token"] or not expires_at:
            return True
        try:
            expires = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        except ValueError:
            return True
        return expires <= datetime.now(timezone.utc) + timedelta(minutes=5)

    async def _request_token(self, ttl: int | None = None) -> dict[str, str]:
        payload: dict[str, object] = {
            "scopes": ["messages:send", "messages:read", "messages:list", "devices:list"],
        }
        if ttl is not None:
            payload["ttl"] = ttl

        auth = BasicAuth(self.config["sms_gate.username"], self.config["sms_gate.password"])
        async with ClientSession(auth=auth) as session:
            async with session.post(f"{self._api_base_url()}/auth/token", json=payload) as response:
                response.raise_for_status()
                return await response.json()

    async def _request_json(self, method: str, path: str, payload: dict | None = None) -> object:
        auth = BasicAuth(self.config["sms_gate.username"], self.config["sms_gate.password"])
        async with ClientSession(auth=auth) as session:
            async with session.request(method, f"{self._api_base_url()}{path}", json=payload) as response:
                response.raise_for_status()
                return await response.json()

    async def _ensure_token(self) -> None:
        if not self._token_expires_soon():
            return
        if not (self.config["sms_gate.username"] and self.config["sms_gate.password"]):
            return

        data = await self._request_token()
        self.config["sms_gate.access_token"] = data["access_token"]
        self.config["sms_gate.refresh_token"] = data.get("refresh_token", "")
        self.config["sms_gate.token_expires_at"] = data.get("expires_at", "")
        self.config.save()

    def _sms_client(self, *, basic: bool = False) -> sms_client.AsyncAPIClient:
        if not basic and self.config["sms_gate.access_token"]:
            return sms_client.AsyncAPIClient(
                None,
                self.config["sms_gate.access_token"],
                base_url=self._api_base_url(),
            )
        return sms_client.AsyncAPIClient(
            self.config["sms_gate.username"],
            self.config["sms_gate.password"],
            base_url=self._api_base_url(),
        )

    def _request_headers(self) -> dict[str, str]:
        if self.config["sms_gate.access_token"]:
            return {"Authorization": f"Bearer {self.config['sms_gate.access_token']}"}
        return {}

    async def _send_sms(self, phone_number: str, text_body: str) -> tuple[bool, sms_domain.MessageState | str]:
        try:
            await self._ensure_token()
            message = sms_domain.Message(
                phone_numbers=[phone_number],
                text_message=sms_domain.TextMessage(text_body),
                device_id=self.config["sms_gate.device_id"] or None,
                with_delivery_report=True,
            )
            async with self._sms_client() as sms:
                return True, await sms.send(message)
        except Exception as e:
            self.log.exception("Failed to send SMS")
            return False, str(e)

    async def _get_message_state(self, message_id: str) -> tuple[str | None, str]:
        try:
            await self._ensure_token()
            async with self._sms_client() as sms:
                state = await sms.get_state(message_id)
            state_value = state.state.value
            if state.state == sms_enums.ProcessState.Failed:
                errors = [
                    getattr(recipient, "error", None)
                    for recipient in state.recipients
                    if getattr(recipient, "error", None)
                ]
                return state_value, "; ".join(errors) or "SMS Gate reported Failed."
            return state_value, state_value
        except Exception as e:
            self.log.exception("Failed to fetch SMS state")
            return None, str(e)

    async def _wait_for_terminal_state(self, message_id: str) -> tuple[str | None, str]:
        """Poll SMS Gate until it reports Sent, Delivered or Failed, or the attempts run out.

        On timeout the last observed state is returned (which may be non-terminal or None).
        """
        state: str | None = None
        detail = ""
        for attempt in range(12):
            state, detail = await self._get_message_state(message_id)
            if state in ("Sent", "Delivered", "Failed"):
                return state, detail
            if attempt < 11:
                await asyncio.sleep(5)
        return state, detail

    async def _wait_for_sent(self, message_id: str) -> tuple[bool, str]:
        for _ in range(12):
            state, detail = await self._get_message_state(message_id)
            if state in {"Sent", "Delivered"}:
                return True, detail
            if state == "Failed":
                return False, detail
            await asyncio.sleep(5)
        return True, "Timed out waiting for SMS Gate to report Sent."

    async def _generate_token(self, evt: MessageEvent, args: list[str]) -> None:
        if not await self._require_admin(evt):
            return
        if not await self._is_dm(evt):
            await self._send_text(evt, "Configure pagerbot in a DM with the bot.")
            return
        if not (self.config["sms_gate.username"] and self.config["sms_gate.password"]):
            await self._send_text(evt, "Set username and password first.")
            return

        ttl = None
        if args:
            if args[0].lower() in {"never", "none", "no-expiry", "no-expiration"}:
                ttl = None
            else:
                try:
                    ttl = max(300, int(args[0]))
                except ValueError:
                    await self._send_text(evt, "Usage: !page config token [never|ttl_seconds]")
                    return

        try:
            data = await self._request_token(ttl)
        except Exception as e:
            self.log.exception("Failed to generate SMS Gate token")
            await self._send_text(evt, f"Token request failed: {e}")
            return

        self.config["sms_gate.access_token"] = data["access_token"]
        self.config["sms_gate.refresh_token"] = data.get("refresh_token", "")
        self.config["sms_gate.token_expires_at"] = data.get("expires_at", "")
        self.config.save()
        await self._send_text(evt, 
            "Stored SMS Gate bearer token with automatic renewal. "
            f"SMS Gate expires this token at: {self.config['sms_gate.token_expires_at'] or 'unknown'}"
        )

    async def _refresh_token(self, evt: MessageEvent) -> None:
        if not await self._require_admin(evt):
            return
        if not await self._is_dm(evt):
            await self._send_text(evt, "Configure pagerbot in a DM with the bot.")
            return
        if not self.config["sms_gate.refresh_token"]:
            await self._send_text(evt, "No refresh token is configured.")
            return

        await self._send_text(evt, "Token refresh is not supported by the installed SMS Gate client; use !page config token.")

    async def _test_config(self, evt: MessageEvent) -> None:
        if not await self._require_admin(evt):
            return
        if not await self._is_dm(evt):
            await self._send_text(evt, "Configure pagerbot in a DM with the bot.")
            return
        if not self._sms_config_ok():
            await self._send_text(evt, "SMS Gate auth is not configured.")
            return

        try:
            await self._ensure_token()
            async with self._sms_client() as sms:
                devices = await sms.list_devices()
            summary = ", ".join(f"{device.name} ({device.id})" for device in devices)
            await self._send_text(evt, f"SMS Gate auth works. Devices: {summary or 'none'}")
        except Exception as e:
            self.log.exception("Failed to test SMS Gate config")
            await self._send_text(evt, f"SMS Gate test failed: {e}")

    async def _show_config(self, evt: MessageEvent) -> None:
        if not await self._require_admin(evt):
            return
        if not await self._is_dm(evt):
            await self._send_text(evt, "Configure pagerbot in a DM with the bot.")
            return
        await self._send_text(evt, 
            "PagerBot config:\n"
            f"endpoint: {self.config['sms_gate.endpoint']}\n"
            f"username: {'set' if self.config['sms_gate.username'] else 'unset'}\n"
            f"password: {'set' if self.config['sms_gate.password'] else 'unset'}\n"
            f"device_id: {self.config['sms_gate.device_id'] or 'unset'}\n"
            f"access_token: {'set' if self.config['sms_gate.access_token'] else 'unset'}\n"
            f"refresh_token: {'set' if self.config['sms_gate.refresh_token'] else 'unset'}\n"
            f"token_expires_at: {self.config['sms_gate.token_expires_at'] or 'unset'}\n"
            f"matrix_media_base_url: {self.config['matrix_media_base_url'] or 'unset'}\n"
            f"inbound_room_id: {self.config['inbound_room_id'] or 'unset'}\n"
            f"webhook_url: {self.webapp_url / 'sms' / self.config['webhook_secret'] if self.webapp_url else 'unset'}"
        )

    async def _set_config(self, evt: MessageEvent, args_text: str) -> None:
        if not await self._require_admin(evt):
            return
        if not await self._is_dm(evt):
            await self._send_text(evt, "Configure pagerbot in a DM with the bot.")
            return

        parts = args_text.split(" ", 2)
        if len(parts) < 3:
            await self._send_text(evt, "Usage: !page config set key value")
            return

        key = parts[1].lower()
        value = parts[2].strip()
        allowed = {
            "endpoint": "sms_gate.endpoint",
            "username": "sms_gate.username",
            "password": "sms_gate.password",
            "device_id": "sms_gate.device_id",
            "access_token": "sms_gate.access_token",
            "refresh_token": "sms_gate.refresh_token",
            "matrix_media_base_url": "matrix_media_base_url",
            "inbound_room_id": "inbound_room_id",
            "webhook_secret": "webhook_secret",
        }
        config_key = allowed.get(key)
        if not config_key:
            await self._send_text(evt, f"Unknown config key. Allowed: {', '.join(sorted(allowed))}")
            return

        self.config[config_key] = value
        if key in {"username", "password"}:
            self.config["sms_gate.access_token"] = ""
            self.config["sms_gate.refresh_token"] = ""
            self.config["sms_gate.token_expires_at"] = ""
        self.config.save()
        await self._send_text(evt, f"Updated {key}.")

    async def _config(self, evt: MessageEvent, args_text: str) -> None:
        args_text = args_text.strip()
        if not args_text or args_text == "show":
            await self._show_config(evt)
            return

        parts = args_text.split()
        action = parts[0].lower()
        if action == "set":
            await self._set_config(evt, args_text)
        elif action in {"token", "generate-token"}:
            await self._generate_token(evt, parts[1:])
        elif action == "refresh":
            await self._refresh_token(evt)
        elif action == "test":
            await self._test_config(evt)
        else:
            await self._send_text(evt, 
                "Usage:\n"
                "!page config show\n"
                "!page config set username OPPHTQ\n"
                "!page config set password <password>\n"
                "!page config set device_id <device-id>\n"
                "!page config set inbound_room_id <room-id>\n"
                "!page config token [never|ttl_seconds]\n"
                "!page config refresh\n"
                "!page config test"
            )

    async def _register_webhook(self, evt: MessageEvent) -> None:
        if not await self._require_admin(evt):
            return
        if not await self._is_dm(evt):
            await self._send_text(evt, "Configure pagerbot in a DM with the bot.")
            return
        if not self.webapp_url:
            await self._send_text(evt, "Pagerbot webapp is not enabled.")
            return

        url = str(self.webapp_url / "sms" / self.config["webhook_secret"])
        try:
            webhooks = await self._request_json("GET", "/webhooks")
            existing_events = {
                webhook.get("event")
                for webhook in webhooks
                if webhook.get("url") == url
            }
            created = []
            for event in sorted(MMS_EVENTS):
                if event in existing_events:
                    continue
                await self._request_json("POST", "/webhooks", {"url": url, "event": event})
                created.append(event)
            if created:
                await self._send_text(evt, f"Registered inbound webhooks for {', '.join(created)}: {url}")
            else:
                await self._send_text(evt, f"Inbound webhooks already registered: {url}")
        except Exception as e:
            self.log.exception("Failed to register webhook")
            await self._send_text(evt, f"Webhook registration failed: {e}")

    def _sender_name(self, sender: str) -> str:
        return self.db.get_username_by_phone(sender) or sender

    def _attachment_parts(self, attachment: dict) -> tuple[str, str, bytes] | None:
        filename = (
            attachment.get("filename")
            or attachment.get("fileName")
            or attachment.get("name")
            or "mms-attachment"
        )
        mime_type = (
            attachment.get("mimeType")
            or attachment.get("contentType")
            or attachment.get("type")
            or mimetypes.guess_type(filename)[0]
            or "application/octet-stream"
        )
        encoded = (
            attachment.get("data")
            or attachment.get("content")
            or attachment.get("base64")
            or attachment.get("contentBase64")
        )
        if not encoded:
            return None
        if "," in encoded and encoded.split(",", 1)[0].startswith("data:"):
            encoded = encoded.split(",", 1)[1]
        try:
            return filename, mime_type, base64.b64decode(encoded)
        except Exception:
            self.log.warning(f"Could not decode MMS attachment {filename}")
            return None

    def _convert_heic(self, filename: str, mime_type: str, data: bytes) -> tuple[str, str, bytes]:
        is_heic = mime_type.lower() in {"image/heic", "image/heif"} or filename.lower().endswith((".heic", ".heif"))
        if not is_heic:
            return filename, mime_type, data
        try:
            from PIL import Image
            import pillow_heif

            pillow_heif.register_heif_opener()
            image = Image.open(io.BytesIO(data))
            output = io.BytesIO()
            image.convert("RGB").save(output, format="JPEG", quality=90)
            filename = re.sub(r"\.(heic|heif)$", ".jpg", filename, flags=re.IGNORECASE)
            if filename == "mms-attachment":
                filename = "mms-attachment.jpg"
            return filename, "image/jpeg", output.getvalue()
        except Exception:
            self.log.exception(f"Could not convert HEIC attachment {filename}; uploading original")
            return filename, mime_type, data

    async def _send_mms_attachments(self, room_id: str, attachments: list[dict]) -> int:
        sent = 0
        for attachment in attachments:
            parts = self._attachment_parts(attachment)
            if not parts:
                continue
            filename, mime_type, data = self._convert_heic(*parts)
            mxc = await self.client.upload_media(data, mime_type=mime_type, filename=filename, size=len(data))
            if mime_type.startswith("image/"):
                await self.client.send_image(room_id, mxc, file_name=filename)
            else:
                await self.client.send_file(room_id, mxc, file_name=filename)
            sent += 1
        return sent

    @web_handler.post("/sms/{secret}")
    async def sms_webhook(self, request: web.Request) -> web.Response:
        if request.match_info.get("secret") != self.config["webhook_secret"]:
            return web.Response(status=404)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)

        self.log.info(f"Received SMS Gate webhook payload: {data}")
        event = data.get("event")
        if event not in MMS_EVENTS:
            return web.json_response({"ok": True, "ignored": True})

        payload = data.get("payload") or {}
        sender = (
            payload.get("sender")
            or payload.get("phoneNumber")
            or data.get("sender")
            or data.get("phoneNumber")
            or "unknown"
        )
        message = (
            payload.get("message")
            or payload.get("body")
            or payload.get("text")
            or data.get("message")
            or data.get("body")
            or data.get("text")
            or ""
        )
        attachments = payload.get("attachments") or payload.get("files") or payload.get("media") or []
        if not message and event == "sms:received":
            self.log.warning(f"Ignoring SMS Gate webhook with no message text: {data}")
            return web.json_response({"ok": True, "ignored": True})

        room_id = self.config["inbound_room_id"]
        if not room_id:
            self.log.warning("Received inbound SMS but inbound_room_id is not configured")
            return web.json_response({"ok": False, "error": "inbound_room_id not configured"}, status=500)

        sender_name = self._sender_name(sender)
        if event in {"mms:received", "mms:downloaded"}:
            sent_attachments = await self._send_mms_attachments(room_id, attachments)
            if message:
                await self.client.send_text(room_id, f"<{sender_name}> {message}")
                if not attachments:
                    return web.json_response({"ok": True})
            if sent_attachments:
                return web.json_response({"ok": True})

            if event == "mms:received":
                self.log.info(f"Ignoring metadata-only MMS received event: {data}")
                return web.json_response({"ok": True, "ignored": True})

            subject = payload.get("subject")
            content_class = payload.get("contentClass")
            size = payload.get("size")
            details = []
            if subject:
                details.append(f"subject: {subject}")
            if content_class:
                details.append(f"type: {content_class}")
            if size:
                details.append(f"size: {size} bytes")
            suffix = f" ({', '.join(details)})" if details else ""
            await self.client.send_text(room_id, f"<{sender_name}> sent an MMS{suffix}.")
            return web.json_response({"ok": True})

        await self.client.send_text(room_id, f"<{sender_name}> {message}")
        return web.json_response({"ok": True})

    async def _add_contact(self, evt: MessageEvent, args: list[str]) -> None:
        if not await self._require_admin(evt):
            return
        if not await self._is_dm(evt):
            await self._send_text(evt, "Add contacts in a DM with the bot.")
            return
        if args and args[0].lower() == "alias":
            await self._add_alias(evt, args[1:])
            return
        if len(args) < 2:
            await self._send_text(evt, "Usage: !page add username +15551234567 or !page add alias alias target")
            return

        username = self._normalize_username(args[0])
        phone_number = self._normalize_phone(" ".join(args[1:]))
        if not username:
            await self._send_text(evt, "Username must be 1-32 letters, numbers, dots, dashes, or underscores.")
            return
        if not phone_number:
            await self._send_text(evt, "Phone number must be a US 10/11-digit number or E.164, for example 5551234567.")
            return

        self.db.add_contact(username, phone_number, str(evt.sender))
        await self._send_text(evt, f"Saved pager contact {username}.")

    async def _add_alias(self, evt: MessageEvent, args: list[str]) -> None:
        if len(args) != 2:
            await self._send_text(evt, "Usage: !page add alias alias target")
            return

        alias = self._normalize_username(args[0])
        target = self._normalize_username(args[1])
        if not alias or not target:
            await self._send_text(evt, "Alias and target must be 1-32 letters, numbers, dots, dashes, or underscores.")
            return
        if alias == target:
            await self._send_text(evt, "Alias and target must be different.")
            return
        if self.db.contact_exists(alias):
            await self._send_text(evt, f"{alias} is already a pager contact.")
            return

        resolved_target = self.db.resolve_username(target)
        if resolved_target == alias:
            await self._send_text(evt, "That alias would create a loop.")
            return
        if not self.db.contact_exists(resolved_target):
            await self._send_text(evt, f"No pager contact named {target}. Add the contact before aliasing it.")
            return

        self.db.add_alias(alias, resolved_target, str(evt.sender))
        await self._send_text(evt, f"Saved pager alias {alias} -> {resolved_target}.")

    async def _remove_contact(self, evt: MessageEvent, args: list[str]) -> None:
        if not await self._require_admin(evt):
            return
        if not await self._is_dm(evt):
            await self._send_text(evt, "Remove contacts in a DM with the bot.")
            return
        if len(args) != 1:
            await self._send_text(evt, "Usage: !page remove username")
            return

        username = self._normalize_username(args[0])
        if not username:
            await self._send_text(evt, "Invalid username.")
            return

        removed_alias = self.db.remove_alias(username)
        if self.db.remove_contact(username):
            await self._send_text(evt, f"Removed pager contact {username}.")
        elif removed_alias:
            await self._send_text(evt, f"Removed pager alias {username}.")
        else:
            await self._send_text(evt, f"No pager contact or alias named {username}.")

    async def _list_contacts(self, evt: MessageEvent) -> None:
        if not await self._require_page_permission(evt):
            return
        contacts = self.db.list_contacts()
        if not contacts:
            await self._send_text(evt, "No pager contacts configured.")
            return
        lines = [
            f"{username} -> {target}" if target else f"{username} ({self._mask_phone(phone_number)})"
            for username, phone_number, target in contacts
        ]
        await self._send_text(evt, "Pager contacts:\n" + "\n".join(lines))

    async def _page_contact(self, evt: MessageEvent, args_text: str) -> None:
        if not await self._require_page_permission(evt):
            await self._react(evt, "👎")
            return
        if not self._sms_config_ok():
            await self._send_text(evt, "SMS Gate username/password are not configured.")
            await self._react(evt, "👎")
            return

        parts = args_text.split(" ", 1)
        media_url = self._media_url(evt)
        if len(parts) != 2 and not media_url:
            await self._send_text(evt, "Usage: !page username message")
            await self._react(evt, "👎")
            return

        username = self._normalize_username(parts[0])
        message = parts[1].strip() if len(parts) == 2 else "sent an attachment"
        if not username or not message:
            await self._send_text(evt, "Usage: !page username message")
            await self._react(evt, "👎")
            return

        phone_number = self.db.get_contact(username)
        if not phone_number:
            await self._send_text(evt, f"No pager contact named {username}. Use !page users to list contacts.")
            await self._react(evt, "👎")
            return

        prefix = self.config["message_prefix"]
        sms_text = f"<{await self._sender_label(evt)}> {message}"
        if media_url:
            sms_text = f"{sms_text}\n{media_url}"
        if prefix:
            sms_text = f"{prefix} {sms_text}"
        ok, detail = await self._send_sms(phone_number, sms_text)
        if not ok:
            self.log.warning(f"SMS send failed for {username}: {detail}")
            await self._send_text(evt, f"Failed to page {username}: {detail}")
            await self._react(evt, "👎")
            return
        state = detail.state.value
        if state not in ("Sent", "Delivered", "Failed"):
            # send() returns before the server has sent or delivered; poll for the terminal state.
            state, detail_text = await self._wait_for_terminal_state(detail.id)
            if state == "Failed":
                self.log.warning(f"Page to {username} failed: {detail_text}")
                await self._send_text(evt, f"Failed to page {username}: {detail_text}")
                await self._react(evt, "👎")
                return
            if state not in ("Sent", "Delivered"):
                self.log.warning(f"Page to {username} was not confirmed: last state={state} detail={detail_text}")
                await self._send_text(
                    evt,
                    f"Could not confirm the page to {username} went through: SMS Gate last reported {state or 'nothing'}.",
                )
                await self._react(evt, "👎")
                return
        if state == "Failed":
            await self._send_text(evt, f"Failed to page {username}: SMS Gate reported Failed.")
            await self._react(evt, "👎")
            return
        await self._react(evt, "👍")

    async def _help(self, evt: MessageEvent) -> None:
        help_text = (
            "Pager commands:\n\n"
            "!page users\n"
            "!page username message (reacts 👍 when the page goes through, 👎 when it does not)\n"
            "!page add username +15551234567 (admin DM only)\n"
            "!page add alias alias target (admin DM only)\n"
            "!page remove username (admin DM only)\n"
            "!page config show (admin DM only)\n\n"
            "!page webhook (admin DM only)\n\n"
            "Attach media with a !page caption to send it as a Matrix media link."
        )
        try:
            room_id = await self.client.create_room(
                preset=RoomCreatePreset.PRIVATE,
                is_direct=True,
                invitees=[evt.sender],
                name="Pagerbot help",
                beeper_auto_join_invites=True,
            )
            await self.client.send_text(room_id, help_text)
            if str(room_id) != str(evt.room_id):
                await evt.react("✅")
        except Exception as e:
            self.log.exception("Failed to DM pager help")
            await self._send_text(evt, f"Could not DM pager help: {e}")

    @command.new(
        "page",
        require_subcommand=False,
        must_consume_args=False,
        msgtypes=[
            MessageType.TEXT,
            MessageType.NOTICE,
            MessageType.IMAGE,
            MessageType.VIDEO,
            MessageType.AUDIO,
            MessageType.FILE,
        ],
        help="Send an SMS page through SMS Gate.",
    )
    @command.argument("args_text", pass_raw=True, required=False)
    async def page(self, evt: MessageEvent, args_text: str = "") -> None:
        args_text = (args_text or "").strip()
        if not args_text or args_text.lower() == "help":
            await self._help(evt)
            return

        parts = args_text.split()
        subcommand = parts[0].lower()
        if subcommand == "users":
            await self._list_contacts(evt)
        elif subcommand == "add":
            await self._add_contact(evt, parts[1:])
        elif subcommand in {"remove", "rm", "del", "delete"}:
            await self._remove_contact(evt, parts[1:])
        elif subcommand == "config":
            await self._config(evt, args_text[len(parts[0]) :].strip())
        elif subcommand in {"register-webhook", "webhook"}:
            await self._register_webhook(evt)
        else:
            await self._page_contact(evt, args_text)
