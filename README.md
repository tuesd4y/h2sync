# H2Sync

Keeps a Rockbox player (built for the HIFI WALKER H2, works with any music
folder) in sync with a [Navidrome](https://www.navidrome.org/) server.

Made to go with [FityP's Opinionated H2 Firmware](https://github.com/fityp/rockbox-h2),
a Rockbox build for the H2 with Bluetooth audio, and works with stock Rockbox
too.

- **Playlists, artists, genres and albums to the device.** Choose Navidrome
  playlists (by name or name pattern), artists (every album they're the album
  artist of, including new ones), genres (every track tagged with it), whole
  albums or single tracks, or everything you've starred on the server (with a
  `/Playlists/Starred.m3u8` of the starred songs, newest first). The tracks
  are copied as the original files into
  `/Music/<Album Artist>/<Album> (<Year>)/<NN> - <Title>.<ext>`, with a
  `cover.jpg` per album and `/Playlists/<name>.m3u8` for Rockbox.
  A name pattern such as `Weekly-*` also brings playlists added later: `*` is
  any text, `?` one character, and upper and lower case matter.
- **Audiobooks and podcasts.** Navidrome libraries named "Audiobooks" and
  "Podcasts" get lists of their own and stay out of the music lists. Chosen
  books go to `/Audiobooks/<Author>/<Book>/`. A chosen podcast keeps its newest
  5 episodes (or as many as you set) in `/Podcasts/<Show>/`; older ones leave as
  new ones arrive. Open a podcast to pick single episodes, which stay until you
  untick them. Listening to either isn't sent to the server.
- **Smaller files if you want them.** Turn on "Convert lossless files to MP3"
  for a player and FLAC and other lossless files arrive as MP3 at the bitrate
  you pick (128 to 320 kbps), with their tags. Navidrome does the converting.
  Songs already on the player stay as they are unless you choose to change
  them too.
- **Plays back to the server.** Plays from Rockbox's `playback.log` are sent to
  Navidrome as scrobbles with their original timestamps. Navidrome forwards them
  to Last.fm or ListenBrainz if you've linked one.
- **Your own files are left alone.** Music already on the device that matches a
  server song is organized into the same layout and is never deleted. Files the
  server doesn't have are left where they are.
- **Nothing changes until you confirm.** Each run shows a plan first: what will
  be copied, moved and removed, how long it will take, and whether it fits.
- **Changing servers doesn't wipe the device.** Point H2Sync at a new address
  or a different Subsonic server and it matches the files already on the device
  to the new server's songs, keeps your choices, and keeps a chosen playlist
  the server doesn't have (suggesting its new name) until you untick it. In
  the playlist list you can untick the old playlists and tick the new ones.
  Songs the new server doesn't have stay unless you ask for them to go, and a
  sync that would remove much of the device asks first.

## Where things are kept

| Where | What |
|---|---|
| `$H2SYNC_HOME/settings/` (default `~/.config/h2sync`) | servers and their logins: a Subsonic login token, not the password |
| `.h2sync/` (card root) | this device's choices, the files H2Sync manages, plays already sent |

## Using it

Needs [uv](https://docs.astral.sh/uv/). From a checkout:

```
uv run h2sync serve --open   # the web interface at http://localhost:8080
uv run h2sync login          # add your Navidrome server (asks for the password)
uv run h2sync plan           # print the plan
uv run h2sync sync           # sync in the terminal (--yes to skip the prompt,
                             #   --remove-gone to drop songs the server no longer has)
uv run h2sync list           # server playlists, artists and genres, and which ones sync
uv run h2sync pick --artist "Portishead" --genre Jazz   # choose by name
uv run h2sync unpick --genre Jazz                       # (--album, --playlist too)
uv run h2sync pick --starred                            # everything starred, plus a Starred playlist
```

Options: `--home DIR`, `--device PATH`, `--server NAME`. The API is described at
`/api/docs` while `serve` runs.

Artist, genre and starred choices need this version. An older H2Sync ignores
them and plans to remove the tracks only they brought; it asks first when
that's a large part of the device.

## On a NAS

`ghcr.io/tuesd4y/h2sync` runs the web interface and watches for players. When
a player set to sync automatically is plugged into the NAS, H2Sync sends its
plays, copies what changed and ejects it, and waits for you instead when the
sync would remove a lot. Open the page from your phone and add it to the home
screen. See [deploy/README.md](deploy/README.md) and
[compose.example.yaml](compose.example.yaml).

To hear about automatic syncs on your phone for free, install the ntfy app
(iPhone or Android), subscribe to a topic with a long random name, e.g. the
output of `openssl rand -hex 16`, and give H2Sync that topic in a file through
`H2SYNC_NTFY_TOPIC_FILE`. Messages go through ntfy.sh unless you set
`H2SYNC_NTFY_SERVER`. Gotify works too (`H2SYNC_GOTIFY_URL`,
`H2SYNC_GOTIFY_TOKEN_FILE`), but has no iPhone app.

## Development

```
uv sync                      # Python 3.12 and the dev tools
uv run pytest                # tests (pytest -m e2e: against a real Navidrome)
uv run ruff check && uv run ruff format --check
uv run mypy
uv run pre-commit install    # run ruff and friends before each commit
```

## License

MIT. See [LICENSE](LICENSE).
