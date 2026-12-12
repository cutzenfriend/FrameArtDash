# Using FrameArtDash from an agent or app

Base path: `/api/v1`. Send a key on every request:

```
Authorization: Bearer fad_…
```

Create and revoke keys in the web UI. A key is shown once.

| Scope | Can do |
|---|---|
| `agent` | Cards, entities, draft preview, status, refresh, paintings (no delete) |
| `art` | Paintings only: list, upload, edit, delete, show, rotation |

No key can read or change connection settings, secrets or other keys. An `agent` key can put any
Home Assistant entity on a card and read it from a preview, so give it only to software you trust.

The server speaks plain HTTP. Away from your own network, use a VPN or a reverse proxy with TLS.

## Endpoints

| Method and path | Scope | What it does |
|---|---|---|
| `GET /info` | both | Version and the scope of your key |
| `GET /status` | agent | Last run, next run, what is on the TV |
| `GET /art` | both | Paintings, the current one and the rotation |
| `POST /art` | both | Upload: multipart `file`, optional `title`, `artist` (30 MB, 8K) |
| `GET /art/{id}` | both | One painting |
| `GET /art/{id}/image`, `/thumb` | both | The picture (JPEG) |
| `PATCH /art/{id}` | both | `{"title": "", "artist": "", "in_rotation": true}`, any of them |
| `DELETE /art/{id}` | art | Delete a painting |
| `POST /art/{id}/show` | both | Put it on the Frame now (`202`) |
| `PUT /rotation` | both | `{"every": 4, "unit": "h"}` (`m`, `h`, `d`) or `{"enabled": false}` |
| `GET /cards`, `PUT /cards` | agent | The card layout. `PUT` replaces the whole layout |
| `GET /cards/schema` | agent | Card types and their options |
| `GET /entities` | agent | Home Assistant entities with current values |
| `POST /preview` | agent | Render and return a JPEG; saves and uploads nothing |
| `POST /refresh` | agent | Run a cycle now (`202`, or `409` if one is running) |

Errors are JSON: `{"error": "…"}`.

## Cards

Positions and sizes are percentages of the picture (`x`, `y`, `w`, `h`). `GET /cards/schema` lists
every type and option.

```json
{
  "style": {"card_style": "glass", "scale": 100},
  "cards": [
    {"type": "date", "x": 2, "y": 3, "w": 22, "h": 9},
    {"type": "text", "x": 72, "y": 80, "w": 26, "h": 16,
     "options": {"text": "Inside {sensor.indoor_temperature}"}}
  ]
}
```

## Changing the layout safely

1. `GET /cards` and keep the result, so you can put it back.
2. Edit a copy and send it to `POST /preview` as `{"layout": …}`. Look at the picture.
3. When it is right, `PUT /cards`. It goes to the TV on the next run, or right away with
   `POST /refresh`.

A saved layout replaces what is there, including edits made in the web editor in the meantime.

```bash
curl -s -H "Authorization: Bearer $FAD_KEY" -H "Content-Type: application/json" \
  -d '{"layout": {"cards": [{"type": "date"}]}}' \
  "http://frameartdash.local:8080/api/v1/preview?width=1280" -o preview.jpg
```

`POST /preview` also takes `"art": "<painting id>"` to try a layout on another painting.
