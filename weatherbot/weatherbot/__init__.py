import html
import json
import re
from collections import Counter
from datetime import datetime
from typing import Type

from aiohttp import ClientSession
from maubot import MessageEvent, Plugin
from maubot.handlers import command
from mautrix.types import MessageType, RoomCreatePreset, TextMessageEventContent
from mautrix.util.config import BaseProxyConfig, ConfigUpdateHelper
from sqlalchemy import text


DEFAULT_HOURS = 12
MAX_DAYS = 7
PWS_RE = re.compile(r"^(?:https?://www\.wunderground\.com/dashboard/pws/)?(K[A-Z0-9]*\d+[A-Z0-9]*)$", re.IGNORECASE)
WU_PWS_KEY = "e1f10a1e78da46f5b10a1e78da96f525"
WEATHERCOM_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
}
US_STATE_ABBR = {
    "California": "CA",
    "New York": "NY",
    "Washington": "WA",
    "Oregon": "OR",
    "Nevada": "NV",
    "Arizona": "AZ",
    "Texas": "TX",
    "Florida": "FL",
    "Illinois": "IL",
    "Massachusetts": "MA",
}


class Config(BaseProxyConfig):
    def do_update(self, helper: ConfigUpdateHelper) -> None:
        helper.copy("weatherapi.key")
        helper.copy("weatherapi.endpoint")
        helper.copy("allowed_users")
        helper.copy("allowed_rooms")


class WeatherDatabase:
    def __init__(self, engine) -> None:
        self.engine = engine
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS weather_locations (
                        user_id TEXT PRIMARY KEY,
                        location TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
            )

    def set_location(self, user_id: str, location: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO weather_locations (user_id, location, updated_at)
                    VALUES (:user_id, :location, :updated_at)
                    ON CONFLICT(user_id) DO UPDATE SET
                        location = excluded.location,
                        updated_at = excluded.updated_at
                    """
                ),
                {
                    "user_id": user_id,
                    "location": location,
                    "updated_at": datetime.utcnow().isoformat(),
                },
            )

    def get_location(self, user_id: str) -> str | None:
        with self.engine.begin() as conn:
            row = conn.execute(
                text("SELECT location FROM weather_locations WHERE user_id = :user_id"),
                {"user_id": user_id},
            ).first()
            return row.location if row else None

    def unset_location(self, user_id: str) -> bool:
        with self.engine.begin() as conn:
            result = conn.execute(
                text("DELETE FROM weather_locations WHERE user_id = :user_id"),
                {"user_id": user_id},
            )
            return result.rowcount > 0


class WeatherBot(Plugin):
    async def start(self) -> None:
        self.config.load_and_update()
        self.db = WeatherDatabase(self.database)

    @classmethod
    def get_config_class(cls) -> Type[BaseProxyConfig]:
        return Config

    def _allowed_users(self) -> set[str]:
        return set(self.config["allowed_users"] or [])

    def _allowed_rooms(self) -> set[str]:
        return set(self.config["allowed_rooms"] or [])

    def _can_use(self, evt: MessageEvent) -> bool:
        allowed_users = self._allowed_users()
        allowed_rooms = self._allowed_rooms()
        user_allowed = not allowed_users or str(evt.sender) in allowed_users
        room_allowed = not allowed_rooms or str(evt.room_id) in allowed_rooms
        return user_allowed and room_allowed

    async def _send_text(self, evt: MessageEvent, text: str) -> None:
        await evt.respond(TextMessageEventContent(msgtype=MessageType.TEXT, body=text), reply=True)

    def _emoji(self, condition: str, chance_rain: int = 0, precip_in: float = 0.0) -> str:
        text_value = condition.lower()
        if "thunder" in text_value:
            return "⛈️"
        if "snow" in text_value or "sleet" in text_value or "ice" in text_value:
            return "❄️"
        if "rain" in text_value or "drizzle" in text_value or "shower" in text_value or chance_rain >= 50 or precip_in > 0:
            return "🌧️"
        if "fog" in text_value or "mist" in text_value:
            return "🌫️"
        if "overcast" in text_value:
            return "☁️"
        if "cloud" in text_value:
            return "🌥️"
        if "sun" in text_value or "clear" in text_value:
            return "☀️"
        return "🌤️"

    def _location_name(self, data: dict) -> str:
        loc = data["location"]
        parts = [loc.get("name")]
        if loc.get("region"):
            parts.append(US_STATE_ABBR.get(loc["region"], loc["region"]))
        elif loc.get("country"):
            parts.append(loc["country"])
        return ", ".join(part for part in parts if part)

    def _pws_id(self, query: str) -> str | None:
        match = PWS_RE.fullmatch(query.strip())
        if not match:
            return None
        station_id = match.group(1).upper()
        if not any(char.isdigit() for char in station_id):
            return None
        return station_id

    def _next_hours(self, data: dict, hours: int) -> list[dict]:
        now = data["location"]["localtime_epoch"]
        result = []
        for day in data["forecast"]["forecastday"]:
            for hour in day["hour"]:
                if hour["time_epoch"] > now:
                    result.append(hour)
                if len(result) >= hours:
                    return result
        return result

    def _condition_phrase(self, hours: list[dict]) -> str:
        conditions = []
        seen = set()
        for hour in hours:
            condition = hour["condition"]["text"].lower()
            if condition not in seen:
                seen.add(condition)
                emoji = self._emoji(
                    condition,
                    int(hour.get("chance_of_rain") or 0),
                    float(hour.get("precip_in") or 0),
                )
                conditions.append(f"{emoji} {condition}")
            if len(conditions) >= 3:
                break
        return " → ".join(conditions) if conditions else "no hourly data"

    def _normal_summary(self, data: dict) -> str:
        current = data["current"]
        hours = self._next_hours(data, DEFAULT_HOURS)
        condition = current["condition"]["text"]
        emoji = self._emoji(condition, precip_in=float(current.get("precip_in") or 0))
        rain_now = float(current.get("precip_in") or 0)
        rain_next = sum(float(hour.get("precip_in") or 0) for hour in hours)
        temps = [float(hour["temp_f"]) for hour in hours]
        temp_range = f"{round(min(temps))}→{round(max(temps))}°F" if temps else "n/a"
        rain_part = f", rain {rain_now:.2f}\""
        if rain_next > 0:
            rain_part += f", next 12h {rain_next:.2f}\""
        return (
            f"{emoji} {self._location_name(data)} {round(current['temp_f'])}°F "
            f"(feels {round(current['feelslike_f'])}°), wind {current.get('wind_dir', '')} "
            f"{round(current['wind_mph'])} mph, humidity {current['humidity']}%{rain_part}. "
            f"Next 12h: {self._condition_phrase(hours)}, {temp_range}."
        )

    def _pws_summary(self, data: dict, pws: dict) -> str:
        current = pws["imperial"]
        hours = self._next_hours(data, DEFAULT_HOURS)
        condition = data["current"]["condition"]["text"]
        emoji = self._emoji(condition, precip_in=float(current.get("precipRate") or 0))
        rain_now = float(current.get("precipRate") or 0)
        rain_total = float(current.get("precipTotal") or 0)
        rain_next = sum(float(hour.get("precip_in") or 0) for hour in hours)
        temps = [float(hour["temp_f"]) for hour in hours]
        temp_range = f"{round(min(temps))}→{round(max(temps))}°F" if temps else "n/a"
        feels = current.get("heatIndex") or current.get("windChill") or current.get("temp")
        station = pws.get("neighborhood") or pws.get("stationID")
        rain_part = f", rain rate {rain_now:.2f}\"/h"
        if rain_total:
            rain_part += f", today {rain_total:.2f}\""
        if rain_next > 0:
            rain_part += f", forecast next 12h {rain_next:.2f}\""
        return (
            f"{emoji} {self._pws_location_name(data, pws)} ({station}) {round(current['temp'])}°F "
            f"(feels {round(feels)}°), wind {self._wind_dir(pws.get('winddir'))} "
            f"{round(current.get('windSpeed') or 0)} mph gust {round(current.get('windGust') or 0)} mph, "
            f"humidity {round(pws.get('humidity') or 0)}%{rain_part}. "
            f"Next 12h: {self._condition_phrase(hours)}, {temp_range}."
        )

    def _pws_location_name(self, data: dict, pws: dict) -> str:
        location = pws.get("forecastLocation") or self._location_name(data)
        return location if location.startswith("PWS-") else f"PWS-{location}"

    def _wind_dir(self, degrees: float | int | None) -> str:
        if degrees is None:
            return ""
        dirs = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
        return dirs[round(float(degrees) / 22.5) % 16]

    def _parse_duration(self, args: list[str]) -> tuple[int, int, list[str]]:
        if not args:
            return DEFAULT_HOURS, 2, args

        first = args[0].lower()
        joined = " ".join(args[:2]).lower()
        duration = None
        consumed = 0
        for value in (joined, first):
            match = re.fullmatch(r"(\d+)\s*(h|hr|hrs|hour|hours|d|day|days)", value)
            if match:
                number = int(match.group(1))
                unit = match.group(2)
                duration = number * 24 if unit.startswith("d") else number
                consumed = 2 if value == joined and len(args) >= 2 else 1
                break
        if duration is None and first.isdigit() and len(args) > 1 and args[1].lower() in {"h", "hr", "hrs", "hour", "hours", "d", "day", "days"}:
            number = int(first)
            duration = number * 24 if args[1].lower().startswith("d") else number
            consumed = 2

        if duration is None:
            return DEFAULT_HOURS, 2, args

        duration = max(1, min(duration, MAX_DAYS * 24))
        days = max(1, min(MAX_DAYS, (duration + 23) // 24 + 1))
        return duration, days, args[consumed:]

    def _hour_label(self, epoch: int) -> str:
        return datetime.fromtimestamp(epoch).strftime("%-I%p").lower()

    def _hourly_summary(self, data: dict, hours_count: int, location_override: str | None = None) -> str:
        location = location_override or self._location_name(data)
        hours = self._next_hours(data, hours_count)
        if not hours:
            return f"{location}: no hourly forecast available."

        if hours_count <= 24:
            sample_count = 6 if hours_count > 12 else 4
            step = max(1, len(hours) // sample_count)
            samples = hours[::step][:sample_count]
            parts = []
            for hour in samples:
                emoji = self._emoji(
                    hour["condition"]["text"],
                    int(hour.get("chance_of_rain") or 0),
                    float(hour.get("precip_in") or 0),
                )
                parts.append(f"{self._hour_label(hour['time_epoch'])} {round(hour['temp_f'])}°{emoji}")
            rain = sum(float(hour.get("precip_in") or 0) for hour in hours)
            max_rain_chance = max(int(hour.get("chance_of_rain") or 0) for hour in hours)
            wind = max(float(hour.get("wind_mph") or 0) for hour in hours)
            return (
                f"🕒 {location} next {hours_count}h: {' · '.join(parts)}; "
                f"rain {rain:.2f}\"/{max_rain_chance}% max, wind up to {round(wind)} mph."
            )

        day_parts = []
        for day in data["forecast"]["forecastday"][: max(1, min(MAX_DAYS, (hours_count + 23) // 24))]:
            info = day["day"]
            emoji = self._emoji(
                info["condition"]["text"],
                int(info.get("daily_chance_of_rain") or 0),
                float(info.get("totalprecip_in") or 0),
            )
            label = datetime.fromtimestamp(day["date_epoch"]).strftime("%a")
            day_parts.append(
                f"{label} {round(info['mintemp_f'])}→{round(info['maxtemp_f'])}°{emoji} "
                f"rain {float(info.get('totalprecip_in') or 0):.2f}\"/{int(info.get('daily_chance_of_rain') or 0)}%"
            )
        return f"🕒 {location} next {hours_count // 24}d: " + " · ".join(day_parts)

    async def _fetch_weather(self, query: str, days: int) -> tuple[dict | None, str | None]:
        key = self.config["weatherapi.key"]
        endpoint = self.config["weatherapi.endpoint"]
        if not key:
            return None, "WeatherAPI key is not configured."
        params = {
            "key": key,
            "q": query,
            "days": str(max(1, min(MAX_DAYS, days))),
            "aqi": "no",
            "alerts": "no",
        }
        try:
            async with ClientSession() as session:
                async with session.get(endpoint, params=params) as response:
                    data = await response.json()
                    if response.status >= 400:
                        error = data.get("error", {}).get("message", f"HTTP {response.status}")
                        return None, error
                    return data, None
        except Exception as e:
            self.log.exception("WeatherAPI request failed")
            return None, str(e)

    async def _fetch_pws(self, station_id: str) -> tuple[dict | None, str | None]:
        params = {
            "stationId": station_id,
            "format": "json",
            "units": "e",
            "numericPrecision": "decimal",
            "apiKey": WU_PWS_KEY,
        }
        try:
            async with ClientSession() as session:
                async with session.get(
                    "https://api.weather.com/v2/pws/observations/current",
                    params=params,
                    headers=WEATHERCOM_HEADERS,
                ) as response:
                    body = await response.text()
                    try:
                        data = json.loads(body)
                    except json.JSONDecodeError:
                        return None, (
                            f"PWS {station_id} returned a non-JSON response from weather.com "
                            f"(HTTP {response.status}); weather.com may be blocking the bot."
                        )
                    if response.status >= 400:
                        return None, data.get("errors", [{}])[0].get("message", f"HTTP {response.status}")
                    observations = data.get("observations") or []
                    if not observations:
                        return None, f"PWS {station_id} has no current observation."
                    observation = observations[0]
                    meta = await self._fetch_pws_dashboard_meta(station_id)
                    observation.update(meta)
                    return observation, None
        except Exception as e:
            self.log.exception("PWS request failed")
            return None, str(e)

    async def _fetch_pws_dashboard_meta(self, station_id: str) -> dict:
        try:
            async with ClientSession() as session:
                async with session.get(f"https://www.wunderground.com/dashboard/pws/{station_id}", headers=WEATHERCOM_HEADERS) as response:
                    body = await response.text()
            body = re.sub(r"<script.*?</script>", " ", body, flags=re.S)
            body = re.sub(r"<style.*?</style>", " ", body, flags=re.S)
            text = html.unescape(re.sub(r"<[^>]+>", "\n", body))
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            for line in lines:
                if line.startswith("Forecast for "):
                    return {"forecastLocation": line.removeprefix("Forecast for ").strip()}
        except Exception:
            self.log.debug(f"Could not fetch WU dashboard metadata for {station_id}", exc_info=True)
        return {}

    async def _fetch_weather_with_pws(self, query: str, days: int) -> tuple[dict | None, dict | None, str | None]:
        station_id = self._pws_id(query)
        if not station_id:
            data, error = await self._fetch_weather(query, days)
            return data, None, error

        pws, error = await self._fetch_pws(station_id)
        if error:
            return None, None, error
        data, error = await self._fetch_weather(f"{pws['lat']},{pws['lon']}", days)
        return data, pws, error

    async def _help(self, evt: MessageEvent) -> None:
        await self._send_text(
            evt,
            "Usage: !weather 94122 | !w city, state | !weather -set 94122 | "
            "!w -hourly [12h|2d|7d] [location]",
        )

    def _help_text(self) -> str:
        return (
            "Diatribe bot commands:\n\n"
            "!help - DM this command list.\n\n"
            "Weather:\n"
            "!weather 94122 - current weather plus next 12h.\n"
            "!w 94122 - short alias for !weather.\n"
            "!weather San Francisco, CA - city/state lookup.\n"
            "!weather Paris, France - city/country lookup.\n"
            "!weather KCASANFR1861 - use a Weather Underground PWS for current conditions.\n"
            "!weather -set 94122 - save your default location.\n"
            "!weather -unset - clear your saved location.\n"
            "!weather -hourly [location] - next 12h summary.\n"
            "!weather -hourly 2d [location] - multi-day summary, up to 7d.\n\n"
            "Pager:\n"
            "!page users - list pager contacts.\n"
            "!page username message - send an SMS page; reacts 👍 when it goes through, 👎 when it does not.\n"
            "!page add username phone - add/update a contact in a bot DM.\n"
            "!page add alias alias target - add/update a pager alias in a bot DM.\n"
            "!page remove username - remove a contact in a bot DM.\n"
            "!page config show - admin-only config in a bot DM.\n\n"
            "Other room commands:\n"
            "!quote - show a quote.\n"
            "!weather / !w - same weather command as above."
        )

    @command.new("help", require_subcommand=False, must_consume_args=False, help="DM command help.")
    async def global_help(self, evt: MessageEvent) -> None:
        if not self._can_use(evt):
            return
        try:
            room_id = await self.client.create_room(
                preset=RoomCreatePreset.PRIVATE,
                is_direct=True,
                invitees=[evt.sender],
                name="Diatribe bot help",
                beeper_auto_join_invites=True,
            )
            await self.client.send_text(room_id, self._help_text())
            if str(room_id) != str(evt.room_id):
                await evt.react("✅")
        except Exception as e:
            self.log.exception("Failed to DM help")
            await self._send_text(evt, f"Could not DM help: {e}")

    @command.new("w", require_subcommand=False, must_consume_args=False, help="Show weather.")
    @command.new("weather", require_subcommand=False, must_consume_args=False, help="Show weather.")
    @command.argument("args_text", pass_raw=True, required=False)
    async def weather(self, evt: MessageEvent, args_text: str = "") -> None:
        if not self._can_use(evt):
            await self._send_text(evt, "You are not allowed to use weatherbot here.")
            return

        args_text = (args_text or "").strip()
        parts = args_text.split()
        sender = str(evt.sender)

        if not args_text or args_text.lower() == "help":
            if args_text.lower() == "help":
                await self._help(evt)
                return
            query = self.db.get_location(sender)
            if not query:
                await self._send_text(evt, "Usage: !weather 94122, or save a default with !weather -set 94122")
                return
            data, pws, error = await self._fetch_weather_with_pws(query, 2)
            await self._send_text(evt, error if error else self._pws_summary(data, pws) if pws else self._normal_summary(data))
            return

        if parts[0] == "-set":
            location = args_text[len("-set") :].strip()
            if not location:
                await self._send_text(evt, "Usage: !weather -set 94122")
                return
            data, pws, error = await self._fetch_weather_with_pws(location, 2)
            if error:
                await self._send_text(evt, f"Could not save location: {error}")
                return
            canonical = self._pws_location_name(data, pws) if pws else self._location_name(data)
            self.db.set_location(sender, location)
            await self._send_text(evt, f"Saved weather location: {canonical}")
            return

        if parts[0] in {"-unset", "-clear"}:
            removed = self.db.unset_location(sender)
            await self._send_text(evt, "Cleared weather location." if removed else "No saved weather location.")
            return

        if parts[0] == "-hourly":
            duration, days, location_parts = self._parse_duration(parts[1:])
            query = " ".join(location_parts).strip() or self.db.get_location(sender)
            if not query:
                await self._send_text(evt, "Usage: !weather -hourly [12h|2d|7d] 94122")
                return
            data, pws, error = await self._fetch_weather_with_pws(query, days)
            location = self._pws_location_name(data, pws) if pws and data else None
            await self._send_text(evt, error if error else self._hourly_summary(data, duration, location))
            return

        data, pws, error = await self._fetch_weather_with_pws(args_text, 2)
        await self._send_text(evt, error if error else self._pws_summary(data, pws) if pws else self._normal_summary(data))
