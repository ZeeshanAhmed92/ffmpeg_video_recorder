# YouTube cookies / Premium setup

This recorder pipes YouTube live streams through `yt-dlp` and into ffmpeg. For
**public streams** anonymous extraction works fine, but it picks up YouTube's
server-side ad insertions (DAI) — every 10–30 min of recording loses 30–60 s
of news content to an ad. Authenticating with a **YouTube Premium** account
fixes that: YouTube's CDN serves Premium-cookie'd requests an ad-free variant
of the same live playlist.

Getting cookies to actually work requires three things on the host: the
`secretstorage` Python package, the `yt-dlp-ejs` plugin, and a Node.js
binary in `PATH`. If any of those are missing, yt-dlp silently falls back
to anonymous extraction (or fails outright with "No video formats found!").

This file documents the working setup on the GA dev box (Ubuntu) and the
verification commands to confirm each piece is in place on a new machine.

---

## Prerequisites

- Linux (this guide assumes Ubuntu/Debian-derived). On macOS the path differs
  for Chrome cookies and you can skip the `secretstorage` step.
- A **YouTube Premium** subscription on the Google account whose cookies
  you'll use. Without Premium, cookies authenticate you but the CDN still
  serves ads — Premium is the only thing that flips DAI off.
- **Firefox or Chrome** (or a Chromium variant — Brave, Chromium, Edge,
  Opera, Vivaldi) installed locally, with that Premium account signed in
  to `youtube.com` at least once recently. Cookies expire — if you haven't
  visited youtube.com in a few weeks, sign in again first.
- **Firefox is easier on Linux**: its cookie file is plaintext SQLite, so
  yt-dlp reads it directly with no DBus/keyring dance. Skip the
  `secretstorage` step if you're using Firefox. (Chrome on Linux *requires*
  the keyring step described below.)
- For Chrome only: the interactive desktop session running (so
  `DBUS_SESSION_BUS_ADDRESS` is set and `secretstorage` can reach the
  keyring to decrypt Chrome's cookie file).

## Install steps

### 1. Install Node.js (for n-challenge solving)

YouTube's `tv` / `mweb` / `web` clients are the only ones that accept
cookies. They all serve URLs whose `n` parameter is JavaScript-obfuscated;
without a JS runtime yt-dlp can't deobfuscate and falls through to
"No video formats found!". `node ≥ v20` is the requirement.

```bash
# Pick one — system or nvm; either works as long as 'node' is on PATH.

# System package:
sudo apt install nodejs

# Or nvm (preferred if you already use it for other Node work):
curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.39.7/install.sh | bash
source ~/.bashrc
nvm install --lts
```

Verify:

```bash
node --version       # must be v20.0.0 or newer
which node           # ensures it's on PATH
```

### 2. Install secretstorage (Chrome only — skip for Firefox)

**Skip this step if you're using Firefox.** Firefox stores cookies in a
plaintext SQLite file on Linux and yt-dlp reads it directly — no keyring,
no DBus, nothing else needed beyond Step 1 (node) and Step 3 (yt-dlp-ejs).

**Chrome on Linux** AES-encrypts its cookie file with a key kept in the GNOME
keyring (or kwallet). yt-dlp needs `secretstorage` to fetch that key over
DBus. Without it you'll see `Extracted N cookies from chrome (M could not
be decrypted)` and the auth cookies will be in the *not-decrypted* set.

```bash
# Install into the SAME Python interpreter that runs yt-dlp and the app.
# On the GA box that's the pyenv 3.12.3:
/home/aorus/.pyenv/versions/3.12.3/bin/python3 -m pip install secretstorage

# In general, find the right interpreter from yt-dlp's shebang:
head -1 "$(which yt-dlp)"
# Use that exact interpreter path with -m pip install secretstorage.
```

Verify:

```bash
python3 -c "import secretstorage; print(secretstorage.__version__)"
```

### 3. Install yt-dlp-ejs (the n-challenge solver script)

`yt-dlp` ships with the *infrastructure* for JS-runtime-based n-challenge
solving but not the actual solver script — that lives in a separate
package, `yt-dlp-ejs`. Install it into the same Python:

```bash
/home/aorus/.pyenv/versions/3.12.3/bin/python3 -m pip install yt-dlp-ejs
```

Verify yt-dlp can see it:

```bash
yt-dlp --version
yt-dlp --simulate --skip-download --verbose --js-runtimes node \
    --extractor-args "youtube:player_client=tv" \
    "https://www.youtube.com/watch?v=jfKfPfyJRdk" 2>&1 \
  | grep -E "(JS runtimes|JS Challenge|Solving JS|Premium|ok)"
```

You want to see:

```
[debug] Optional libraries: secretstorage-..., yt_dlp_ejs-...
[debug] JS runtimes: node-22.x
[debug] [youtube] [jsc] JS Challenge Providers: ... node, ...
[youtube] [jsc:node] Solving JS challenges using node
```

### 4. Configure the recorder

The recorder reads cookie settings from the `settings` table. From the UI's
*Settings* page set:

- **`ytdlp_cookies_from_browser`** — one of `chrome`, `firefox`, `brave`,
  `chromium`, `edge`, `opera`, `vivaldi`, `safari` (macOS only).
- Leave **`ytdlp_cookies_file`** empty unless you've manually exported a
  `cookies.txt`.

Or via SQL if the UI is awkward:

```bash
# Chrome (needs secretstorage from step 2):
sqlite3 app_database.db \
  "INSERT OR REPLACE INTO settings(key,value) VALUES('ytdlp_cookies_from_browser','chrome');"

# Firefox (no secretstorage needed):
sqlite3 app_database.db \
  "INSERT OR REPLACE INTO settings(key,value) VALUES('ytdlp_cookies_from_browser','firefox');"
```

The app's YouTube path automatically appends `--cookies-from-browser <browser>
--js-runtimes node` to its yt-dlp invocation when this setting is non-empty.

**Note on snap Firefox (Ubuntu 22.04+):** yt-dlp auto-discovers the snap
profile at `~/snap/firefox/common/.mozilla/firefox/*.default*/cookies.sqlite`,
so plain `firefox` works. If you have multiple profiles and want to target a
specific one, set the value to `firefox:PROFILE_NAME` (e.g.
`firefox:default-1778653541554`).

## End-to-end verification

The exact yt-dlp invocation the app runs (substitute your stream URL):

```bash
yt-dlp \
  --cookies-from-browser chrome --js-runtimes node \
  --quiet --no-warnings \
  -f "best[protocol^=m3u8][height<=720]/best[height<=720]/best[protocol^=m3u8]/best" \
  --extractor-args "youtube:player_client=tv,mweb,web,android,ios" \
  --skip-download --print "%(format_id)s | %(height)sp" \
  "https://www.youtube.com/watch?v=YOUR_VIDEO_ID"
```

Expected output: one line like `95 | 720p`. Add `--verbose` and look for:

```
Extracted 200+ cookies from chrome              ← no decryption errors
[debug] [youtube] Found YouTube account cookies ← cookies recognized
[debug] [youtube] Detected YouTube Premium subscription  ← Premium honored
[debug] JS runtimes: node-22.22.1
[youtube] [jsc:node] Solving JS challenges using node
```

If you see `Detected YouTube Premium subscription`, you're done — the
recorder will get ad-free Premium playlists.

## Common failure modes

| Symptom | Cause | Fix |
|---|---|---|
| `Extracted N cookies from chrome (M could not be decrypted)` with M > 0 | `secretstorage` missing or DBus not reachable | install secretstorage; make sure you're running from an interactive desktop session, not a headless ssh / systemd unit |
| `JS runtimes: none` in verbose output | `--js-runtimes node` not passed, or node not on PATH | the app already passes `--js-runtimes node`; verify `which node` works for the user running `python app.py` |
| `JS Challenge Providers: ... node (unavailable)` | node found but version too old or executable mode wrong | upgrade to node ≥ v20; check execute bit |
| `n challenge solving failed` warnings | `yt-dlp-ejs` not installed | `pip install yt-dlp-ejs` into the same interpreter that runs yt-dlp |
| `No video formats found!` even with cookies | cookies failed to decrypt OR n-challenge solver failed silently | run yt-dlp with `--verbose` and check both diagnostics above |
| `Found YouTube account cookies` but **NOT** `Detected YouTube Premium subscription` | the logged-in account isn't Premium, or Premium expired | sign in with a Premium account in Chrome; visit youtube.com once to refresh cookies |
| Cookies work standalone but not when launched from `systemd` / `nohup` / cron | DBus session not exposed to the daemon | run from an interactive desktop terminal, OR explicitly pass `DBUS_SESSION_BUS_ADDRESS` and `XDG_RUNTIME_DIR` to the service unit |

## Quick all-in-one verification (one-liner)

```bash
yt-dlp --cookies-from-browser chrome --js-runtimes node --verbose \
    --skip-download --simulate \
    --extractor-args "youtube:player_client=tv" \
    "https://www.youtube.com/watch?v=jfKfPfyJRdk" 2>&1 \
  | grep -E "(Extracted .* cookies|Premium|JS runtimes|JS Challenge Providers|n challenge|^ERROR)"
```

The four "good" lines you want — all present, no `(.* unavailable)` next to `node`, no `n challenge solving failed`:

```
Extracted 251 cookies from chrome
[debug] [youtube] Detected YouTube Premium subscription
[debug] JS runtimes: node-22.22.1
[debug] [youtube] [jsc] JS Challenge Providers: bun (unavailable), deno (unavailable), node, quickjs (unavailable)
```

If you see all four and **no** errors, the recorder will pull Premium ad-free
streams. The recording's hourly MP4 file should be free of the 30–60 s gap
events you'd otherwise see around ad cuepoints.
