# Quotebot

Maubot plugin that stores short quotes in a local text file and serves random or searched quotes back to Matrix.

## Commands

```text
!quote
!quote add <quote text>
!quote search <text>
```

## Configuration

```yaml
quote_file: /data/quotes/quote.txt
```

The default path is a local file on the maubot host. Point it at a writable file for persistent quotes.

## Build

From the `quotebot/` directory:

```bash
python3 - <<'PY'
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

package = Path("org.keith.quotebot-v1.0.0.mbp")
files = [Path("maubot.yaml"), Path("base-config.yaml"), Path("quotebot/__init__.py")]
with ZipFile(package, "w", ZIP_DEFLATED) as zf:
    for path in files:
        zf.write(path, path.as_posix())
print(package)
PY
```
