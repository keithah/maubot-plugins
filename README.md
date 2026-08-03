# maubot-plugins

Canonical public source for Keith's maubot plugins.

## Layout

- `urlcache/` - URL cache and Matrix image gallery plugin.
- `pagerbot/` - Matrix to SMS Gateway for Android bridge.
- `quotebot/` - Quote storage and retrieval plugin.
- `weatherbot/` - WeatherAPI and Weather Underground weather summaries.

## Publishing

Each plugin directory is still packaged as its own maubot bundle. Build the bundle from inside the plugin folder:

```bash
python3 - <<'PY'
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

package = Path("org.keith.urlcache-v1.0.0.mbp")
files = [Path("maubot.yaml"), Path("base-config.yaml"), Path("urlcache/__init__.py")]
with ZipFile(package, "w", ZIP_DEFLATED) as zf:
    for path in files:
        zf.write(path, path.as_posix())
PY
```

Replace the file list and package name for each plugin.

## Safety

This repository is sanitized for public publication.

- No `.mbp` packages are committed.
- No live room IDs, MXIDs, bearer tokens, API keys, or host-specific filesystem paths are committed.
- Runtime defaults stay blank unless a plugin can safely operate without them.
