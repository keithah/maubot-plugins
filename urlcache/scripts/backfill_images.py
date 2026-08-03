#!/usr/bin/env python3
import argparse
import csv
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from io import StringIO


TEXT_TYPES = {"m.text", "m.notice"}


def displayname(sender: str, known: dict[str, str]) -> str:
    if sender in known:
        return known[sender]
    if sender.startswith("@") and ":" in sender:
        return sender[1:].split(":", 1)[0]
    return sender


def create_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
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
        );
        CREATE INDEX IF NOT EXISTS cached_messages_room_created_idx ON cached_messages(room_id, created_at);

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
        );
        CREATE INDEX IF NOT EXISTS cached_images_room_created_idx ON cached_images(room_id, created_at);
        CREATE INDEX IF NOT EXISTS cached_images_user_idx ON cached_images(displayname);
        """
    )


def room_maps(conn: sqlite3.Connection) -> tuple[dict[str, str], dict[str, str]]:
    rooms = {}
    users = {}
    for room_id, room_name, user_id, name in conn.execute(
        """
        SELECT room_id, room_name, user_id, displayname
        FROM cached_urls
        ORDER BY created_at DESC
        """
    ):
        if room_id and room_name and room_id not in rooms:
            rooms[room_id] = room_name
        if user_id and name and user_id not in users:
            users[user_id] = name
    return rooms, users


def fetch_events(room_ids: list[str], postgres_container: str, postgres_user: str, postgres_db: str) -> list[tuple[str, str, str, int, str]]:
    quoted_rooms = ",".join("'" + room_id.replace("'", "''") + "'" for room_id in room_ids)
    sql = f"""
    COPY (
        SELECT e.event_id, e.room_id, e.sender, e.origin_server_ts, ej.json::text
        FROM events e
        JOIN event_json ej USING(event_id)
        WHERE e.type = 'm.room.message'
          AND e.room_id IN ({quoted_rooms})
          AND (ej.json::jsonb -> 'content' ->> 'msgtype') IN ('m.text', 'm.notice', 'm.image')
        ORDER BY e.origin_server_ts ASC
    ) TO STDOUT WITH CSV
    """
    proc = subprocess.run(
        ["sudo", "docker", "exec", "-i", postgres_container, "psql", "-U", postgres_user, "-d", postgres_db, "-c", sql],
        check=True,
        text=True,
        capture_output=True,
    )
    return [(row[0], row[1], row[2], int(row[3]), row[4]) for row in csv.reader(StringIO(proc.stdout))]


def backfill(db_path: str, postgres_container: str, postgres_user: str, postgres_db: str, rooms: list[str]) -> tuple[int, int]:
    conn = sqlite3.connect(db_path)
    create_tables(conn)
    room_names, known_users = room_maps(conn)
    room_ids = rooms or sorted(room_names)
    if not room_ids:
        raise RuntimeError("No rooms found in cached_urls; pass --room-id explicitly.")

    messages = 0
    images = 0
    for event_id, room_id, sender, origin_ms, raw_json in fetch_events(room_ids, postgres_container, postgres_user, postgres_db):
        event = json.loads(raw_json)
        content = event.get("content") or {}
        msgtype = content.get("msgtype")
        body = content.get("body")
        created_at = datetime.fromtimestamp(origin_ms / 1000, timezone.utc).isoformat()
        room_name = room_names.get(room_id)
        name = displayname(sender, known_users)
        if msgtype in TEXT_TYPES:
            conn.execute(
                """
                INSERT OR REPLACE INTO cached_messages
                (event_id, room_id, room_name, user_id, displayname, msgtype, body, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (event_id, room_id, room_name, sender, name, msgtype, body, created_at),
            )
            messages += 1
        elif msgtype == "m.image" and content.get("url"):
            info = content.get("info") or {}
            conn.execute(
                """
                INSERT OR REPLACE INTO cached_images
                (event_id, room_id, room_name, user_id, displayname, mxc_url, body, mimetype, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (event_id, room_id, room_name, sender, name, content["url"], body, info.get("mimetype"), created_at),
            )
            images += 1
    conn.commit()
    conn.close()
    return messages, images


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill urlcache image gallery metadata from Synapse events.")
    parser.add_argument("--db", required=True, help="Path to the maubot urlcache SQLite database.")
    parser.add_argument("--postgres-container", default="matrix-postgres")
    parser.add_argument("--postgres-user", default="synapse")
    parser.add_argument("--postgres-db", default="synapse")
    parser.add_argument("--room-id", action="append", default=[], help="Room ID to backfill. Defaults to rooms already known by cached_urls.")
    args = parser.parse_args()
    try:
        messages, images = backfill(args.db, args.postgres_container, args.postgres_user, args.postgres_db, args.room_id)
    except Exception as exc:
        print(f"backfill failed: {exc}", file=sys.stderr)
        return 1
    print(f"Backfilled {messages} message context rows and {images} image rows.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
