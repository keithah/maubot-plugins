# WeatherBot

Maubot plugin for WeatherAPI current and hourly forecast summaries.

## Configuration

```yaml
weatherapi:
  key: ""
  endpoint: "https://api.weatherapi.com/v1/forecast.json"
allowed_users: []
allowed_rooms: []
```

Set `weatherapi.key` before using the plugin.

## Commands

```text
!weather 94122
!w 94122
!weather San Francisco, CA
!weather Paris, France
!weather -set 94122
!weather
!weather -hourly 94122
!weather -hourly 2 days 94122
!weather -hourly 7d London, UK
```

## Build

From the `weatherbot/` directory:

```bash
python3 - <<'PY'
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

package = Path("org.keith.weatherbot-v1.0.0.mbp")
files = [Path("maubot.yaml"), Path("base-config.yaml"), Path("weatherbot/__init__.py")]
with ZipFile(package, "w", ZIP_DEFLATED) as zf:
    for path in files:
        zf.write(path, path.as_posix())
print(package)
PY
```
