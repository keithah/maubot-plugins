# maubot-urlcache

Maubot plugin that records URLs and Matrix image events posted in rooms, then exposes a searchable web archive.

## Features

- Caches URLs from `m.text` and `m.notice` messages.
- Fetches page title, description, and preview image metadata where available.
- Replies with recent URLs, per-user URL lists, and search results.
- Uses Pacific time (`PT`) in bot output and the web UI.
- Provides a web UI with `URLs` and `Images` tabs.
- Stores Matrix images as `mxc://` metadata only, then streams media through a maubot web endpoint when viewed.
- Backfills image and context metadata from a local Synapse Postgres database.

## Commands

```text
!url
!url 10
!url username
!url username 10
!url search query
!url web
!url images
!url gallery
!url help
```

## Configuration

```yaml
monitored_rooms: []
ignored_users: []
enable_auto_monitoring: true
url_timeout: 10
max_title_length: 200
web_title: "Diatribe URL Cache"
```

`monitored_rooms` limits indexing to specific Matrix room IDs. If it is empty and `enable_auto_monitoring` is true, the plugin monitors any room the bot is in.

## Build

From the repository root:

```bash
python3 - <<'PY'
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

package = Path("org.keith.urlcache-v1.0.0.mbp")
files = [Path("maubot.yaml"), Path("base-config.yaml"), Path("urlcache/__init__.py")]
with ZipFile(package, "w", ZIP_DEFLATED) as zf:
    for path in files:
        zf.write(path, path.as_posix())
print(package)
PY
```

Upload the generated `.mbp` package to maubot.

## Backfill Images

`scripts/backfill_images.py` is a convenience script for servers that run Synapse in Docker with Postgres and maubot SQLite storage available on the host.

```bash
sudo ./scripts/backfill_images.py \
  --db /path/to/maubot/data/dbs/urlcache.db \
  --postgres-container matrix-postgres \
  --postgres-user synapse \
  --postgres-db synapse
```

By default it backfills rooms already present in `cached_urls`. Use `--room-id '!room:example.org'` to target explicit rooms. It stores message context and image metadata, not media bytes.

## Tests

```bash
python3 -m unittest discover -s tests
```
