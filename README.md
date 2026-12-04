# FMatrix

A Matrix bot that shows your [ListenBrainz](https://listenbrainz.org) stats and Discogs collection directly in your rooms. Check your top artists, see what you've been listening to, browse your vinyl collection, and compete with friends on leaderboards.

Listening data comes from ListenBrainz. Search, track info and genres come from [MusicBrainz](https://musicbrainz.org). Album art comes from the [Cover Art Archive](https://coverartarchive.org).

## Requirements

Here's what you need:

**1. A ListenBrainz account (for each user)**
   - Sign up at https://listenbrainz.org and connect your player or scrobbler. You can also import your history.
   - The bot needs **no API keys**. ListenBrainz and MusicBrainz data is public.

**2. Discogs User Token (Optional)**
   - Go to https://www.discogs.com/settings/developers
   - Generate a new token for personal use
   - Copy the token for your `.env` file

**3. Spotify API credentials (Optional)**
   - Go to https://developer.spotify.com/dashboard
   - Create an app and copy your Client ID and Client Secret
   - Copy them for your `.env` file

**4. Matrix bot account**
   - Register a bot account on your homeserver (matrix.org works)
   - You'll need the full user ID like `@fmatrix:matrix.org` and password (or an access token)

**5. Setup**

Either use a config file (same format as `deployement/variables.env`) or set environment variables.

**Option A – config file**
```bash
git clone https://github.com/marissa999/fmatrix
cd fmatrix
cp deployement/variables.env .env
nano .env  # add your credentials
```

Your `.env` should look like:
```
MATRIX_HOMESERVER=https://matrix.org
MATRIX_USER_ID=@yourbot:matrix.org
MATRIX_PASSWORD=your_password
DISCOGS_USER_TOKEN=optional_discogs_token
SPOTIFY_CLIENT_ID=optional_spotify_clientid
SPOTIFY_CLIENT_SECRET=optional_spotify_secret
```
**Option B – environment variables**
Export `MATRIX_*`, `DISCOGS_*`, etc. (see Config section below).

**6. Run it**

With Docker:
```bash
docker-compose -f deployement/docker-compose.yml up -d
```
(Uses `.env` via `env_file`; see `deployement/docker-compose.yml`.)

Or with Python using a config file:
```bash
pip install -r requirements.txt
fmatrix --config .env
# or: python fmatrix/main.py --config .env
```

Or with Python using only environment variables:
```bash
export MATRIX_PASSWORD=…  # etc.
fmatrix
```

**7. Use it**
   - Invite the bot to a room
   - Link your ListenBrainz account: `!fm link your_username`
   - Try it out: `!fm s`

## Commands

All commands start with `!fm` (`!listenbrainz` and `!lbz` work too). Many have shortcuts. Here's what works:

**Your stats:**
- `!fm` - Your current track (or the last one you listened to); `!fm username` for someone else
- `!fm stats` or `!s` - Your listening overview (listens, artists, albums, tracks)
- `!fm recent` or `!r` - Your last 7 listens
- `!fm tar [period]` - Top artists
- `!fm ta [period]` - Top albums
- `!fm tt [period]` - Top tracks
- `!fm chart [size] [period] [--skipempty] [--notitles]` or `!c` - Album cover collage (default `3x3 week`)

**Tracks & loves:**
- `!fm track Artist - Title` - Track info: album, length, genres and ListenBrainz popularity
- `!fm loved [username] [limit]` - Loved tracks
- `!fm love [Artist - Title]` - Love a track. Defaults to your current track and needs a token (see below).
- `!fm unlove [Artist - Title]` - Remove a love
- `!fm token <token>` - Save your ListenBrainz user token. **Send this in a DM with the bot only.**
- `!fm logout` - Forget your stored token

**Who knows:**
- `!fm wk Arctic Monkeys` - Who in this room knows Arctic Monkeys?
- `!fm wkt Artist - Song` - Who in this room knows this track?
- `!fm wka Artist - Album` - Who in this room knows this album?
- With no argument, these use your current track.

**Room stuff:**
- `!fm lb` - Leaderboard by listens
- `!fm lb artistcount` - Who has the most unique artists
- `!fm lb albumcount` - Who has the most unique albums
- `!fm lb trackcount` - Who has the most unique tracks

**Setup:**
- `!fm link username` or `!l username` - Connect your ListenBrainz account
- `!fm help` or `!?` - Show all commands

**Discogs (if configured):**
- `!dg link username` - Connect your Discogs account
- `!dg stats` - Show your collection and wantlist stats
- `!dg collection [page]` - Browse your collection (10 items per page)
- `!dg wantlist [page]` - Browse your wantlist (10 items per page)
- `!dg search query` - Search Discogs database
- `!dg artist name` - Get artist info
- `!dg release name` - Get release info
- `!dg help` - Show Discogs help

**Spotify (if configured):**
- `!spotify` or `!sp` - Get Spotify link for your current track
- `!spotify Artist - Track` - Search for a track and get Spotify link

**Lyrics:**
- `!lyrics` or `!ly` - Lyrics for your current track (via lrclib.net)
- `!lyrics Artist - Track` - Lyrics for a specific track

**Time periods:** (add to any top/chart command)

ListenBrainz statistics use calendar periods, not rolling windows.
```
week, 7d             → Last full week
month, 1m            → Last full month
quarter, 3m          → Last full quarter
half_yearly, 6m      → Last half year
year, 12m, 1y        → Last full year
all_time, overall    → All time (default)
this_week, tw        → Current week so far
this_month, tm       → Current month so far
this_year, ty        → Current year so far
```

**Examples:**
```
!ta 7d              Top albums from last week
!tt this_month      Top tracks this month
!s                  Your stats
!wk Beyoncé         Who in this room knows Beyoncé? (shows album art if available)
!lb                 Who in this room has the most listens?
!c 4x4 year         4x4 album collage of last year
```

### Love/unlove setup

Loving tracks writes to your ListenBrainz account, so the bot needs your **user token**:

1. Copy the token from https://listenbrainz.org/settings/
2. Open a direct message with the bot and send `!fm token <your token>`

The bot refuses tokens posted in rooms with more than two members. If you post it in a shared room by mistake, reset the token on ListenBrainz.

## What's Inside

```
fmatrix/
  main.py                Starts everything
  bot.py                 Matrix client stuff
  bot_commands/          Split command logic (router/base/listenbrainz/discogs)
  listenbrainz_client.py Talks to the ListenBrainz API
  musicbrainz_client.py  Talks to MusicBrainz and builds Cover Art Archive URLs
  discogs_client.py      Talks to Discogs API
  spotify_client.py      Talks to Spotify's API
  lyrics_client.py       Talks to lrclib.net
  database.py            SQLite for user links
  config.py              Reads env vars and optional .env-format config file
```

The bot stores these things in SQLite:
- Which Matrix users are linked to which ListenBrainz accounts, and their user token if they saved one
- Which Matrix users are linked to which Discogs accounts (if configured)

Per-user statistics used by the "who knows" commands are cached in memory for an hour.

## Config

Configuration is read from **environment variables**. You can optionally use an **.env-format config file** (see `deployement/variables.env`). Values in the file override the same options set in the environment.

**Ways to supply config:**
- **Config file:** `fmatrix --config /path/to/config.env` or set `CONFIG_FILE=/path/to/config.env`
- **Environment:** export the variables (e.g. in your shell or via Docker `env_file` / `environment`)

**Options** (same keys in env or in the config file):

```bash
MATRIX_HOMESERVER=https://matrix.org        # Your Matrix server
MATRIX_USER_ID=@bot:matrix.org              # Bot account
MATRIX_PASSWORD=hunter2                      # Bot password (or MATRIX_ACCESS_TOKEN)
MATRIX_DEVICE_ID=FMBOT001                    # Optional: device ID used for password login
MATRIX_STORE_PATH=/data/matrix-store         # Optional: E2EE key store, keep it persistent
FORCE_RESET_KEYS=false                       # Optional: create a fresh device if the server rejects the bot's keys (see below)
MATRIX_CROSS_SIGNING=true                    # Optional: verify the bot's own sessions (see below)
LISTENBRAINZ_API_URL=https://api.listenbrainz.org   # Optional: change for a self-hosted instance
LISTENBRAINZ_TOKEN=                          # Optional: bot's own LB token (higher rate limits, better artist images)
MUSICBRAINZ_API_URL=https://musicbrainz.org/ws/2    # Optional: MusicBrainz mirror
USER_AGENT=fmatrix/0.2.0 ( https://github.com/marissa999/fmatrix )  # Optional: sent to MusicBrainz/ListenBrainz
DISCOGS_USER_TOKEN=xyz789                    # Optional: From Discogs
SPOTIFY_CLIENT_ID=abc123                     # Optional: From Spotify Developer Dashboard
SPOTIFY_CLIENT_SECRET=def456                 # Optional: From Spotify Developer Dashboard
COMMAND_PREFIX=!                             # Change if you want
LOG_LEVEL=INFO                              # DEBUG for more logs
DATA_DIR=/data                               # Where to save the database
AUTO_JOIN_ROOMS=                             # Comma-separated room IDs/aliases to auto-join
```

## Notes

- ListenBrainz computes statistics (top lists, charts, unique counts, "who knows" play counts) about **once a day**. New listens show up in `!fm` and `!fm recent` right away, but can take a day to reach the stats. For new accounts, stats may be empty at first.
- "Who knows" counts come from each user's all-time top lists. ListenBrainz only keeps the top 1000 tracks per user, so rarely played tracks may not show up.
- MusicBrainz allows about 1 request per second. The bot throttles its requests to stay under that limit.
- MusicBrainz has no artist photos, so `!fm wk` shows the cover of one of the artist's albums instead
- Leaderboards only work with people in the same room
- ListenBrainz listening data is public. Your user token is only used for love/unlove.
- Discogs integration is optional - the bot works fine without it
- Spotify integration is optional - get Spotify links for tracks (requires Spotify API credentials)

### Encryption (E2EE)

The bot works in encrypted rooms. Its encryption keys are stored in `MATRIX_STORE_PATH`. Keep that directory on persistent storage (in Docker, the `./data:/data` volume).

If the store is lost while the device ID stays the same, the homeserver still has the old keys and rejects the new ones. The log then shows `E2EE upload keys failed: ... already exists` and the bot can't decrypt messages. A Matrix device's keys can't be replaced, so the fix is a new device:

- **Automatic:** set `FORCE_RESET_KEYS=true`. When this error happens, the bot logs in as a new device (`<MATRIX_DEVICE_ID>_XXXXXX`) and logs out the old one. It remembers the new device in `MATRIX_STORE_PATH/fmatrix_device.json`. This always works with `MATRIX_PASSWORD`. With only `MATRIX_ACCESS_TOKEN`, the homeserver has to offer `/login/get_token`. In Synapse that is off by default: turn it on with `login_via_existing_session: {enabled: true, require_ui_auth: false}`. If both a token and a password are set, the bot falls back to the password. In token mode, the new access token is saved in that file (mode 600). If the reset fails, the bot keeps running on the old device and logs why.
- **Manual:** log in as a new device to get a fresh access token:
  ```bash
  curl -X POST https://your.homeserver/_matrix/client/v3/login \
    -H 'Content-Type: application/json' \
    -d '{"type": "m.login.password", "identifier": {"type": "m.id.user", "user": "yourbot"}, "password": "…", "device_id": "FMBOT002", "initial_device_display_name": "fmatrix"}'
  ```
  Put the returned `access_token` and `device_id` into `MATRIX_ACCESS_TOKEN` and `MATRIX_DEVICE_ID`. Then remove the old session from the bot account (e.g. in Element, *Settings → Sessions*).

**Verified sessions:** at startup, and then once an hour, the bot cross-signs (verifies) every session of its own account. Clients then stop showing "Encrypted by a device not verified by its owner". The first time, it creates the account's cross-signing keys and stores their private part in `MATRIX_STORE_PATH/fmatrix_cross_signing.json` (mode 600). Keep that file as safe as the rest of the store. Many homeservers ask for the password when these keys are first uploaded, so that one-time step may need `MATRIX_PASSWORD`. If the account already has cross-signing keys the bot doesn't know (for example, you set them up in Element while logged in as the bot), the bot only replaces them when `FORCE_RESET_KEYS=true` and `MATRIX_PASSWORD` are set. In that case, anyone who had verified the bot sees that its identity changed. Set `MATRIX_CROSS_SIGNING=false` to turn all of this off.

Messages encrypted before the bot joined, or for its old device, can't be decrypted. A few `no session found` warnings for them are normal.

### Upgrading from the Last.fm version

Earlier versions of FMatrix used Last.fm. Old Last.fm account links are not migrated, because ListenBrainz usernames are different. Everyone needs to run `!fm link <listenbrainz username>` once. The old `user_mappings` table is left untouched in the database. You can delete it if you don't need it.

## Credits

Inspired by [fmbot.xyz](https://fmbot.xyz/) (the Discord one). Built this because Matrix needed one too. Powered by [ListenBrainz](https://listenbrainz.org) and [MusicBrainz](https://musicbrainz.org) from the [MetaBrainz Foundation](https://metabrainz.org).
