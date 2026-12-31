# maubot-pagerbot

Maubot plugin for sending SMS pages from Matrix through [SMS Gateway for Android](https://sms-gate.app/).

## Features

- Sends SMS messages with `!page username message`, reacting 👍 when the page goes through and 👎 when it does not.
- Stores pager contacts and aliases in the maubot plugin database.
- Supports `!page add alias alias target`.
- Restricts admin actions to configured Matrix users and bot DMs.
- Can restrict paging by user and room.
- Generates and stores SMS Gateway bearer tokens from username/password credentials.
- Registers inbound SMS/MMS webhooks.
- For inbound MMS, uploads attachments to Matrix and converts HEIC/HEIF images to JPEG when Pillow and pillow-heif are available.
- For outbound Matrix media, appends a Matrix media download URL to the SMS body when `matrix_media_base_url` is configured.

## Commands

```text
!page users
!page username message
!page add username +15551234567
!page add alias alias target
!page remove username
!page config show
!page config set username <sms-gateway-username>
!page config set password <sms-gateway-password>
!page config set device_id <device-id>
!page config set inbound_room_id <room-id>
!page config set matrix_media_base_url https://matrix.example.org
!page config token [never|ttl_seconds]
!page config test
!page webhook
!page help
```

`add`, `add alias`, `remove`, `config`, and `webhook` require a configured admin and must be run in a DM with the bot. Webhook registration is `!page webhook`, not `!page config webhook`.

## Configuration

```yaml
sms_gate:
  endpoint: https://api.sms-gate.app/3rdparty/v1/messages
  username: ""
  password: ""
  device_id: ""
  access_token: ""
  refresh_token: ""
  token_expires_at: ""

matrix_media_base_url: ""
inbound_room_id: ""
webhook_secret: ""

admins:
  - "@admin:example.org"

allowed_users: []
allowed_rooms: []
message_prefix: ""
```

Set at least one admin before using admin commands. `webhook_secret` is generated automatically if left empty.

## Build

From the repository root:

```bash
python3 - <<'PY'
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

package = Path("org.keith.pagerbot-v1.0.0.mbp")
files = [Path("maubot.yaml"), Path("base-config.yaml"), Path("pagerbot/__init__.py")]
with ZipFile(package, "w", ZIP_DEFLATED) as zf:
    for path in files:
        zf.write(path, path.as_posix())
print(package)
PY
```

Upload the generated `.mbp` package to maubot.

## Android Setup

1. Install SMS Gateway for Android from its official distribution channel.
2. Enable the Cloud Server / public API mode in the app.
3. Copy the generated username and password into the plugin config with `!page config set username ...` and `!page config set password ...`.
4. Run `!page config token` to store a bearer token.
5. Run `!page config test` to verify device access.
6. Set `inbound_room_id` and run `!page webhook` if inbound SMS/MMS forwarding is needed.
