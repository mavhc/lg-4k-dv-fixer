# lg-4k-dv-fixer

Utilities for making 4K Dolby Vision / HDR10+ remuxes behave on LG TVs and
older AV receivers connected over plain HDMI ARC.

The tools focus on three things that commonly break playback on webOS:

- HDR10+ metadata that the TV or receiver mishandles (removed while keeping
  Dolby Vision intact).
- MP4 layouts that webOS cannot direct-play (padded `moov` boxes, fragmented
  MP4, chapter markers).
- Audio tracks that start at a non-zero timestamp, which some TVs refuse to
  play over ARC.

There is also an opt-in fix for Dolby Vision releases whose metadata refreshes
several times inside a single shot: some TVs (notably the LG C9) apply each
refresh as a visible brightness step, so long bright takes appear to pump.
`--dv-at-cuts` rebuilds the metadata so it only changes on real cuts.

Everything is stream-copy based. No re-encoding, no full-size intermediate
video files, and low memory/disk use.

## Files

| File | Purpose |
| --- | --- |
| `mp4ify.py` | Batch-organises TV episodes and films into MP4 files for a media library. Tags HEVC as `hvc1`, converts text subtitles to `mov_text`, keeps source chapters by default (with `--remove-chapters` to strip them), repairs an empty HEVC `hvcC` box, and optionally removes HDR10+ while keeping Dolby Vision. |
| `remove-hdr10plus.py` | Standalone streaming HDR10+ stripper for Dolby Vision HEVC sources. Pipes `ffmpeg -> dovi_tool -> ffmpeg`, restores the Dolby Vision configuration record (`dvvC`/`dvcC`), and repairs B-frame presentation timing. |
| `chapters.py` | Opt-in chapter detection helper used by `mp4ify.py --detect-chapters`: cross-episode audio-fingerprint intro matching, subtitle-phrase recap, and black-frame end credits / mid-credits scenes. |
| `check_mp4.py` | Integrity checker: container structure, HDR/DV metadata, decode errors, frozen frames, PTS discontinuities, and audio decode. |
| `fix_subtitles.py` | Repairs `.srt` files: mojibake, smart quotes/typography, and UTF-8 BOM, with optional ASCII transliteration. |
| `watch_jellyfin.py` | Polls Jellyfin and converts the next episode once the current one is marked played, reusing per-show options learned from shell history. Keeps only one episode ahead to save disk space. |
| `avctl` | CLI and web remote for the LG TV and Onkyo receiver. |
| `avcontrol/` | Backend for `avctl`: webOS SSAP, Onkyo eISCP, discovery, macros, and the web UI. |
| `config.example.json` | Template for the remote-control settings; copy it to `config.json`. |

## Requirements

- Python 3.9+
- `ffmpeg` and `ffprobe` on `PATH`
- `tqdm` for `mp4ify.py` (`pip install tqdm`)
- [`dovi_tool`](https://github.com/quietvoid/dovi_tool) on `PATH` for HDR10+
  removal and `--dv-at-cuts`
- `websockets` for the remote control (`pip install websockets`)

`mp4ify.py --remove-hdr10plus` loads `remove-hdr10plus.py` from the same
directory, so keep the two files together.

## Usage

### Convert and file TV episodes / films

```bash
./mp4ify.py -b /path/to/media/library -i /path/to/downloads/Show.S01E01.mkv
```

Preview first:

```bash
./mp4ify.py -b /path/to/media/library --dry-run -i /path/to/downloads/*.mkv
```

Useful options:

| Option | Effect |
| --- | --- |
| `-d`, `--delete-source` | Delete each original input after a successful conversion (off by default). |
| `-r`, `--remove-previous` | Remove the previous episode's MP4 from the destination folder. |
| `--no-subs` | Do not include subtitles. |
| `--subs-langs eng,en` | Embed only these subtitle languages (ISO 639-1 or 639-2). Keeps the track count low. |
| `--all-subs` | Embed every subtitle language. A release with more than 8 tracks keeps only the audio language unless this is set. |
| `--flat` | Do not create subdirectories for films. |
| `-a`, `--select-audio` | Prompt for which audio track to keep. Tracks carrying Dolby Atmos are marked `[Atmos]`. |
| `--audio-track VALUE` | Keep one audio track, chosen by zero-based index (e.g. `2`) or language code/name (e.g. `eng`, `en`, `english`). If several tracks match the language you are prompted to choose; without a terminal the default/first match is used. |
| `--english-audio-only` | Keep only English audio tracks and remove all other audio languages. English audio is already placed first and marked default by default. |
| `--keep-chapters` | Keep chapter markers (the default; kept for backwards compatibility). |
| `--remove-chapters` | Strip chapter markers from the output MP4. Source chapters are kept by default. |
| `--detect-chapters` | Detect and write chapters during the remux: intro, recap, end credits and mid-credits scenes. Chapters already in the source are kept by default; see `--replace-chapters`. |
| `--replace-chapters` | With `--detect-chapters`, replace chapters already present in the source instead of keeping them. |
| `--remove-hdr10plus` | Strip HDR10+ from Dolby Vision HEVC while keeping Dolby Vision. |
| `--dv-at-cuts` | Rebuild Dolby Vision metadata so it only changes at real shot cuts (fixes brightness pumping; implies Dolby Vision processing). |
| `--dv-crop` | Reset Dolby Vision Level 5 active-area offsets to zero for releases cropped from a letterboxed master (fixes DV zoom/crop on LG C9). |
| `--skip-space-check` | Bypass the free-space estimate. |

When a file has an English audio track it is moved before any other audio
languages and marked as the default track, even if every track is kept. Use
`--english-audio-only` to also discard the non-English audio tracks. An alias
for that option is `--remove-other-audio`.

### Remove HDR10+ from a single file

```bash
./remove-hdr10plus.py -k input.mkv
```

`-k` keeps the original. Without it the source is deleted after a successful
conversion; use `-k` when you want to keep it.

### Check a finished file

```bash
./check_mp4.py output.mp4
./check_mp4.py output.mp4 --full        # decode the whole file
./check_mp4.py output.mp4 --first-minutes 10
```

### Repair .srt files

```bash
./fix_subtitles.py -n -r /path/to/subtitles     # preview only
./fix_subtitles.py -r /path/to/subtitles        # apply fixes
./fix_subtitles.py --ascii -r /path/to/subtitles
```

## Automatic next-episode conversion (Jellyfin)

Converting a whole season up front can need more free space than the downloads
volume has. `watch_jellyfin.py` keeps only one episode ahead: it polls
Jellyfin, and once an episode has been watched through its credits and playback
has stopped, it runs `mp4ify.py` for the next episode in the same source folder,
reusing the options used last time for that show. It does not start while the
episode is still playing, so a learned `-r` cannot delete a file that is open
on a TV.

### Setup

1. Create an API key in Jellyfin: **Dashboard → API Keys → +**.
2. Write a config, inferring the library path from your shell history:

   ```bash
   ./watch_jellyfin.py --init-config
   ```

3. Put the API key in `~/.config/mp4ify-watcher.json` (or export
   `JELLYFIN_API_KEY`).
4. Check the connection and see what was learned:

   ```bash
   ./watch_jellyfin.py --test-connection
   ./watch_jellyfin.py --show-learned
   ```

5. Preview one poll, then run it once for real:

   ```bash
   ./watch_jellyfin.py --once --dry-run
   ./watch_jellyfin.py --once
   ```

6. Install it as a systemd user service:

   ```bash
   ./watch_jellyfin.py --install-service
   systemctl --user status mp4ify-watcher.service
   journalctl --user -u mp4ify-watcher.service -f
   ```

   Use `--no-start` to write the unit without starting it, and
   `--uninstall-service` to remove it again. `--watch` runs the loop in the
   foreground for testing. The unit captures your current `PATH`, so
   `dovi_tool` and `ffmpeg` are found; install it from the same Python
   environment that runs `mp4ify.py`. A user service stops when you log out
   unless you enable lingering:

   ```bash
   loginctl enable-linger "$USER"
   ```

### Configuration

The config is plain JSON; `--init-config` writes the defaults below. Relative
paths and `~` are expanded. A running watcher checks the file on every poll and
applies changes automatically, including the API key, Jellyfin URL, poll
interval and `ignore_shows`. A broken or half-written file is ignored until the
next save, so the old settings stay active. `state_file` and `log_file` are
bound at startup; restart the service after changing those:

```bash
systemctl --user restart mp4ify-watcher.service
```

Shell history is re-read every `reload_history_seconds`.

| Key | Default | Meaning |
| --- | --- | --- |
| `jellyfin_url` | `http://localhost:8096` | Jellyfin server. |
| `api_key` | empty | API key from the Jellyfin dashboard. `JELLYFIN_API_KEY` overrides it. |
| `user_id` | empty | Watch one user; empty watches every enabled user. `JELLYFIN_USER_ID` overrides it. |
| `base_path` | inferred | MP4 library passed to `mp4ify.py -b`. |
| `poll_seconds` | `60` | How often to ask Jellyfin. |
| `playing_poll_seconds` | `10` | Poll this often while an episode is playing, so credits and the stop are noticed promptly. |
| `min_free_gb` | `10` | Wait rather than convert below this much free space. |
| `retry_seconds` | `3600` | Backoff after a failed conversion. |
| `deferred_seconds` | `1800` | Re-check interval when the next episode has not appeared or the source path is unresolved. |
| `max_played_age_hours` | `72` | Ignore plays older than this, so a state reset or library rescan cannot convert a whole back catalogue. Set `0` to disable (useful with `--include-existing` for a deliberate catch-up). |
| `allow_remove_previous` | `true` | Honour a learned `-r`, which deletes the previous episode's MP4. Set `false` to keep them. |
| `skip_non_hdr` | `true` | Skip shows that Jellyfin reports as SDR. This tool exists for HDR/DV remuxes; unknown video metadata is not skipped. |
| `ignore_shows` | `[]` | Series names to skip unconditionally (matched like history names, so punctuation and apostrophes do not matter). |
| `playback_stop_grace_seconds` | `120` | Wait this long after a show stops playing before starting its next conversion. |
| `require_credits` | `true` | Require the played episode to have reached its credits chapter before converting the next one. |
| `credits_fallback_percent` | `95` | When an episode has no credits chapter, treat this percentage of its runtime as the credits point. |
| `history_files` | bash and zsh history | Where to learn per-show options. |
| `reload_history_seconds` | `600` | Re-read history so options from new commands are picked up. Set `0` to learn only at startup. |
| `state_file` | `~/.local/state/mp4ify-watcher/state.json` | Seen/converted/failed memory. |
| `log_file` | `~/.local/state/mp4ify-watcher/watcher.log` | Rotating log (1 MB × 3). |
| `mp4ify` | next to this script | Path to `mp4ify.py`. |

### How it behaves

- Triggers only when Jellyfin reports the episode as played. It does not
  convert on playback progress alone.
- Jellyfin can mark an episode played before the credits have finished (often
  at about 90%). The watcher asks Jellyfin for active sessions, records the
  furthest playback position it sees, and will not start while any episode of
  that show is still playing. This also prevents `-r` from deleting a file that
  is still open on a TV.
- While an episode is playing, polling speeds up to `playing_poll_seconds`
  (ten seconds by default) so the credits position and the final stop are
  observed accurately.
- After playback stops it waits `playback_stop_grace_seconds` (two minutes by
  default) before running anything.
- It then requires the episode to have reached its `Credits` or `End Credits`
  chapter. If the file has no credits chapter, `credits_fallback_percent` of
  the runtime is used instead. Episodes with no runtime metadata, or plays the
  watcher did not sample (for example while the service was stopped), fall back
  to Jellyfin's played flag rather than stalling forever.
- Finds the next episode by `SxxExx` in the same source folder. If that season
  has no later episode, it looks in a later season folder of the same show. If
  the next episode has not appeared yet, it checks again after
  `deferred_seconds` instead of giving up.
- Skips anything that already has an MP4 in the library, so it is safe to run
  alongside manual conversions.
- The first run seeds the state with everything Jellyfin already considers
  played and converts nothing. `--include-existing` processes those instead, so
  you can catch up after installing it. Plays older than
  `max_played_age_hours` are still skipped unless you set it to `0`.
- When several episodes of one show were watched while the watcher was off, it
  picks the highest one and converts only the next episode.
- Disk space is checked before each run. If free space is below
  `min_free_gb`, the episode stays pending and is retried on a later poll.
- SDR episodes are skipped before the source folder is looked up, using
  Jellyfin's video range/colour metadata. HDR10, HLG and Dolby Vision are
  converted; if Jellyfin returns no video metadata the episode is treated as
  unknown and is not skipped. `ignore_shows` takes precedence over this.
- Failed conversions are retried after `retry_seconds`; successful ones are
  remembered permanently.

### Learning per-show options

The most recent `mp4ify.py` command for a show supplies that show's options.
The show is matched by the normalised series name (apostrophes and punctuation
are ignored, so `The.Handmaids.Tale` matches `The Handmaid's Tale`).

Only safe options are learned: `--no-subs`, `--all-subs`, `--subs-langs`,
`--audio-track` (index or language name), `--english-audio-only`,
`--keep-chapters`, `--remove-chapters`, `--detect-chapters`,
`--replace-chapters`, `--remove-hdr10plus`, `--dv-at-cuts`, `--dv-crop`,
`--flat`, and `-r`.
Interactive, destructive and preview flags (`-a`, `-d`, `-n`,
`--skip-space-check`) are never learned: an unattended run must not prompt,
delete a source, or skip its own checks. If a show has no history, it uses
plain `mp4ify.py` defaults.

History entries with relative `-i` paths do not say which directory the shell
was in. The watcher resolves them against the media roots seen in other
absolute history paths (for example `/media/tv29` and `/media`); if that fails,
it falls back to the folder Jellyfin reports. Absolute `-i` paths are learned
best.

### Limitations

- TV episodes only; films are not watched this way.
- If neither history nor Jellyfin points at the source folder, the next source
  cannot be located. The watcher logs this and leaves the episode pending
  rather than guessing.
- `-a` is ignored because it needs a terminal. The output keeps all audio
  tracks (with English first when present), removes non-English tracks when
  the learned `--english-audio-only` is used, or keeps the learned
  `--audio-track`. If a learned `--audio-track` language matches several
  tracks and there is no terminal, the default/first matching track is used.

## Remote control (LG TV + Onkyo NR646)

`avctl` is a small web/CLI remote for the TV and receiver. It talks to LG's
webOS SSAP WebSocket API and Onkyo's eISCP protocol directly; there is no cloud
service or vendor app in the middle.

### Setup

```bash
pip install websockets
cp config.example.json config.json
./avctl discover --write
./avctl pair                 # accept the prompt on the TV
./avctl serve
```

Then open `http://<this-machine>:8765/`.

`discover --write` finds the TV over SSDP and scans the LAN for Onkyo-family
receivers on TCP 60128. If you prefer to edit by hand, the important fields are:

```json
{
  "tv":       {"ip": "192.168.1.100", "mac": "AA:BB:CC:DD:EE:FF", "client_key": ""},
  "receiver": {"ip": "192.168.1.101", "mac": "AA:BB:CC:DD:EE:01"}
}
```

The MAC addresses are used for Wake-on-LAN.

### What it can do

- Macros: **Jellyfin**, **Movie night**, **Watch TV**, **All off**. The Jellyfin
  macro powers the receiver on, selects the TV/ARC input, sets a volume, wakes
  the TV, and launches the Jellyfin app.
- TV: power, volume/mute, app launcher, d-pad/back/home, HDMI input.
- Receiver: power, volume/mute, input selector, listening-mode readout.
- The same actions are available from the terminal:

```bash
./avctl status
./avctl tv apps
./avctl tv launch jellyfin
./avctl tv volume 20
./avctl receiver volume 35
./avctl macro jellyfin
```

### Jellyfin app id

The default app id is `jellyfin`. If your installation uses a different id,
run `./avctl tv apps` to list the installed apps, then change the `Jellyfin`
entry in `config.json` or in the Apps box in the web settings.

### Standby, Wake-on-LAN, and ARC

For the receiver to accept commands while it is in standby, enable
**Setup → Network → Network Control** (sometimes called **Network Standby**) on
the NR646. With that setting off, the receiver's network port may still serve
its web setup page, but eISCP stays silent and Wake-on-LAN will not wake it.
If `./avctl discover` shows `eISCP: no` for the NR646, this is the usual cause.

For the TV, enable **Settings → General → Devices → TV On With Mobile** (older
webOS: **Mobile TV On**) so Wake-on-LAN works. Pairing needs **LG Connect
Apps** enabled. If the TV replies "too many pairing requests", wait about a
minute and try once more.

When the TV is the source (Jellyfin, Netflix, …), the receiver must be on its
**TV** input, which is `SLI12` on the NR646. That is the default in the Jellyfin
and Watch TV macros. **Movie night** uses `SLI10` (BD/DVD) for an external
player.

### Demo mode

```bash
./avctl --demo serve
```

runs the full web UI against in-memory fake devices, so you can try the layout
without touching the TV or receiver.

### Security

The server binds to `0.0.0.0` and has no authentication by default, so keep it
on your LAN. Set `server.token` in `config.json` to require a token; the web
page asks for it and stores it in the browser. The TV `client_key` is stored in
`config.json`, which is git-ignored.

## How the fixes work

### HDR10+ removal

The HEVC stream is extracted to a pipe, cleaned by
`dovi_tool --drop-hdr10plus convert`, stamped and wrapped in a timed stream
(see below), and muxed straight into the output MP4. Dolby Vision RPU data is
preserved. No intermediate video or audio file is written, so a two-hour 4K
episode needs only a few megabytes of temporary space.

### Interleaved, timed video stream

Raw HEVC carries no packet timestamps. Piping it straight into the final mux
means ffmpeg cannot interleave it with the audio, so it writes the whole video
track first and the audio track afterwards. A desktop player can seek around
that, but LG webOS stalls: by the end of a two-hour 4K episode the audio sits
several gigabytes away from the video it belongs to, and the set never gets
past the first frame.

The muxing step therefore gives the video packets real timestamps before they
reach the final mux:

- `setts` stamps every frame at the constant frame rate (the source is CFR),
- the stamped stream is wrapped in a timed NUT pipe,
- the final mux then sees ordinary DTS/PTS and interleaves video and audio in
  short chunks.

Packet payloads are copied unchanged, so the video and audio data are identical
to the source after HDR10+ removal.

### Missing Dolby Vision configuration record

Some Dolby Vision MKVs carry RPU metadata in the video stream but no stream-level
DOVIDecoderConfigurationRecord (`dvcC`/`dvvC`). The RPU data survives the remux,
but the resulting MP4 can be treated as plain HDR by players because it has no
Dolby Vision configuration box.

When the source has no Dolby Vision configuration record, `mp4ify.py` checks the
first frame with `ffprobe` for Dolby Vision metadata, derives the profile, level
and compatibility fields, and injects the appropriate `dvcC` or `dvvC` box into
the output MP4. This also works for faststart MP4s whose `moov` box sits before
`mdat`: media data and chunk offsets are shifted in place rather than rewritten.

### Dolby Vision metadata at shot cuts

`--dv-at-cuts` (available in both scripts) addresses a different problem: a
release whose Dolby Vision metadata refreshes every couple of seconds, even
while the picture stays on the same shot. The RPU itself is valid, but some
TVs — the LG C9 among them — treat every refresh as a brightness step. On a
long, bright, uniform take (sky, snow, a lit room) that reads as visible
pumping, while the same file is fine on players that ignore mid-shot changes.

The fix keeps the release's own grade but stops it changing mid-shot:

1. The video is decoded once with ffmpeg's `scdet` filter and every frame's
   scene-change score is recorded. Scores of 9 or more are real cuts; camera
   pans and motion stay below 1.
2. The Dolby Vision RPU is exported with `dovi_tool` and its per-frame Level 1
   (brightness) and Level 2 (trim) values are averaged over each shot.
3. `dovi_tool generate` writes a CM v2.9 RPU with one block per shot, flagged
   as a scene refresh only at the cuts, and the result is interleaved back into
   the video while it streams through the pipe.

No intermediate video file is written. The cost is one extra decode pass for
cut detection (roughly real-time on a 4K HEVC source), which is why the option
is opt-in. Frame count, video payloads, audio and Dolby Vision configuration
are unchanged; only the RPU differs.

```bash
./mp4ify.py -b /path/to/library --dv-at-cuts -i Show.S01E01.mkv
./remove-hdr10plus.py --dv-at-cuts -k input.mp4
```

### Dolby Vision active-area metadata (wrong aspect ratio)

A release cropped from a letterboxed 3840x2160 master to, say, 3840x1600
often keeps the original Dolby Vision Level 5 metadata. L5 still describes the
276-pixel black bars top and bottom of the old canvas, even though the video
no longer has them. Dolby Vision TVs such as the LG C9 use L5 to work out the
active picture area, so they remove the non-existent bars again and zoom or
crop the real picture. The container's own aspect ratio is correct, which is
why the same file looks fine on a player that ignores L5.

`--dv-crop` rewrites L5 to zero while streaming the video through
`dovi_tool --crop`, so the TV treats the full frame as active. It works with
both scripts and can be combined with `--dv-at-cuts` (the rebuilt RPU then
uses zero L5 offsets). Without `--remove-hdr10plus`, `mp4ify.py` leaves the
HDR10+ metadata in place; `remove-hdr10plus.py` always strips it.

```bash
./mp4ify.py -b /path/to/library --dv-crop -i Show.S01E01.mkv
./remove-hdr10plus.py --dv-crop -k input.mp4
```

Because the video arrives as a pipe, ffmpeg also cannot know the original
B-frame presentation order. The script copies the source packet timestamps into
fresh `stts`/`ctts` tables after muxing and re-inserts the Dolby Vision
configuration record, without touching the media data.

As a final compatibility step the index is rewritten into the layout ffmpeg
emits for a normally timed input:

- one sample per chunk (a single `stsc` entry, one chunk offset per sample),
- ffmpeg child order (`stsd`, `stts`, `stss`, `ctts`, `stsc`, `stsz`, `co64`),
- `tkhd`, `elst` and `mvhd` durations consistent with `mdhd`.

The normaliser changes only index bytes; no temporary file is written. The
`moov` is then shifted to the front in place (`ftyp / moov / free / mdat`) so
playback starts without seeking to the end of the file. Interleaving was the
decisive fix for webOS; the index rewrite and faststart keep the file in the
same shape as ffmpeg's own output.

### Subtitle track count

Releases from the streaming services often ship a subtitle track per language
— 48 tracks (four English variants plus French, German, Spanish, Japanese,
Korean, Portuguese, Chinese and Hindi) is typical. That is fine in an MKV, but
an MP4 with 50 tracks (video, audio, 48 subtitles) confuses the LG webOS
player: it may report an unknown duration (`--:--`) and refuses to resume after
a seek, even though the index itself is valid and ffmpeg seeks through it
without complaint.

`mp4ify.py` therefore keeps the track count down. A release with more than
eight text subtitle tracks keeps only the tracks matching the audio language by
default; `--subs-langs` chooses languages explicitly and `--all-subs` keeps
everything. Bitmap subtitles (PGS/VobSub) are still skipped, since MP4 cannot
carry them.

`mp4ify.py` also warns when a kept subtitle track ends well before the video
(more than 20% and at least two minutes early). A track like that is usually
truncated, and webOS can freeze or lose seeking when it reaches the end of the
subtitles, so the warning is printed and the track is dropped from the output.
`check_mp4.py` reports the same condition for existing files, so it can be used
to screen a library before playback.

Foreign-parts-only tracks are the main false positive: they contain just the
non-English dialogue, so they finish long before the video and would otherwise
be treated as truncated. Tracks whose title contains `Foreign Parts Only`,
`Forced`, `Signs & Songs` (and similar wording) are recognised as forced
tracks. They are exempt from the truncation check, and the output carries the
forced subtitle disposition so Jellyfin selects them automatically when it is
set to play forced subtitles.

### Chapters

Chapters already present in the source are kept by default. Pass
`--remove-chapters` to strip them (this avoids a playback pause bug on some
LG / webOS TVs, but may make Jellyfin's credits detection unavailable).

`--detect-chapters` is opt-in. It runs before the remux, works out a set of
markers, and writes them into the MP4 in the same pass (via a temporary
`ffmetadata` input and `-map_chapters`), so there is no second full-size file
or extra mux.

**Chapters already in the source are kept by default.** There is no point
stripping a good set of chapter markers only to add a slightly different set
back, so when `--detect-chapters` sees source chapters it lists their start/end
times and titles, then asks whether to keep them or replace them with detected
ones; keeping is the default and no detection is run unless you choose replace.
In non-interactive runs (scripts, pipes) the source chapters are kept
automatically. Pass `--replace-chapters` to force replacement without a prompt
(and `--keep-chapters` to force keeping). If `--remove-chapters` is passed,
detection is skipped and no chapters are written. If replacement is requested
but detection finds nothing, the source chapters are kept rather than dropped.

Four kinds of marker can be found:

- **Intro / title sequence** — the first audio stream of the episode and the
  nearest same-season siblings are fingerprinted with ffmpeg's built-in
  Chromaprint muxer (no `fpcalc`). A theme that repeats at a consistent
  position, in several episodes, is the title sequence. Only the first twelve
  minutes are decoded, and only the four closest siblings are compared, so a
  24-episode season does not mean reading the whole season. Searching only the
  opening window (and never more than half the runtime) avoids matching the
  shared production logo at the end. Needs at least two sibling episodes in the
  source or destination folder; names must contain `SxxExx`.
- **Recap** — a "previously on …" style phrase in the first few minutes of a
  subtitle track. Only text tracks are checked, and the result is clipped so it
  cannot overlap the intro.
- **End credits** — a long, almost entirely black tail that runs to the end of
  the file. Dark live-action scenes are rejected. A bright end card in the last
  seconds is tolerated. Credits that play over live-action video cannot be
  found this way and are simply not marked.
- **Mid-credits scene** — a short, colourful live-action interruption inside
  the black credits. Credit cards are monochrome, so they are not mistaken for
  a scene.

Detection is heuristic and best-effort: when no signal is found the tool prints
that and continues, and detection errors never block a remux. A short decode of
the credit boundary (4 fps) keeps the marker within about a second without
decoding the whole tail at full rate.

Detection shows a single "Chapter audio" progress bar for all episode
fingerprinting and a second for the credits scan when run in a terminal; they
are suppressed automatically when output is redirected. Fingerprints are
cached under `~/.cache/mp4ify/chapters` (or `$XDG_CACHE_HOME/mp4ify/chapters`),
keyed by path, size and mtime, so later episodes from the same season are
effectively instant. Set `MP4IFY_CHAPTER_CACHE=0` to disable the cache. At the
end of a `mp4ify.py` run the total elapsed time is printed.

```bash
./mp4ify.py -b /path/to/library --detect-chapters -i Show.S01E01.mkv
./mp4ify.py -b /path/to/library --detect-chapters --replace-chapters -i Show.S01E01.mkv
```

### Audio over ARC

Positive audio start offsets make ffmpeg insert an empty edit, which some LG
sets refuse to play (silent output, no Dolby Digital lock over ARC). The tools
clamp those offsets so the audio track starts at zero. Atmos is carried as
E-AC-3, which older receivers accept over plain ARC.

When `-a` lists the tracks from a release, an Atmos track is marked `[Atmos]`
(the label comes from ffprobe's profile or the track title), so the right one
is easy to pick without guessing from bitrate alone.

### Empty HEVC configuration record

A broken muxer can leave the video sample entry's `hvcC` box eight bytes long
with no payload, even though the VPS, SPS and PPS are present in the first
video sample. FFmpeg then fails with `No start code is found` and the TV
refuses the file, while the media data itself is intact.

After remuxing, `mp4ify.py` checks the `hvcC` and rebuilds it from the in-band
parameter sets when needed. The profile, tier, compatibility flags, constraint
flags, level, chroma format and bit depths are read from the SPS rather than
hardcoded, so Main 10 and other HEVC profiles are handled correctly. The new
box grows the index, every ancestor box size is updated and all chunk offsets
are shifted; media data is moved in place, so no second full-size file is
written. Dolby Vision stays untouched, and `remove-hdr10plus.py` exposes the
same repair through `repair_hvcc()`.

## Safety notes

- Input files are never deleted unless you pass `--delete-source` (for
  `mp4ify.py`) or omit `-k` (for `remove-hdr10plus.py`).
- `mp4ify.py` refuses to run when the output path would overwrite the input.
- Temporary files are created inside the destination directory and removed
  automatically.
- Always keep a backup of irreplaceable media. These scripts remux rather than
  re-encode, but container-level surgery is still surgery.
- `watch_jellyfin.py` never learns `--delete-source`, so an unattended run
  cannot remove an original. When a learned `-r` is honoured
  (`allow_remove_previous`), it deletes the *previous episode's converted MP4*,
  exactly as a manual `-r` run would.

## License

No license file is included yet. Add one before redistributing.
