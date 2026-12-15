# Handoff: verify Radarr 1080p downgrade replacements

> **Transient operational document, started 2026-11-04.** This is a one-off worklist for
> downgrading 13 oversized movie files after the quality profiles were introduced, not a standing
> reference. Delete it once the list is finished. The parts worth keeping permanently are already
> in [docs/storage.md](docs/storage.md) (the `df`-is-the-only-truth rule, hardlink behaviour, and
> the `Offloads/` retention tier) and in
> [config/recyclarr/recyclarr.yml](config/recyclarr/recyclarr.yml) (the profile design and why the
> floor sits where it does).

You are picking up an in-progress operation on a Docker Compose home server at
`/home/lukanvanderlinde/services`. I will be downloading replacement files one at a time in
Radarr's UI. **Your job is to verify each one after it lands and tell me whether to proceed.**
You are the measurement and sanity-check half; I do all the clicking and all the deleting.

## What is being done and why

Radarr was previously running the stock `Any` quality profile, which accepted anything. The
library ended up with 15 absurdly oversized movie files — 2160p remuxes at 53–84 GB, a `.iso`
disc image, a raw BDMV `.m2ts` stream — next to ~100 movies averaging 2 GB, on a 1.6 TB share.

A Recyclarr-managed `1080p` quality profile (id 7) now exists in both Radarr and Sonarr. Its
design, which you need to understand to verify correctly:

- Qualities are ranked, best first: `Bluray-1080p` (0), `WEB 1080p` (1), `HDTV-1080p` (2),
  `Bluray-720p` (3), `WEB 720p` (4), `HDTV-720p` (5), `Bluray-576p` (6), `WEBDL-480p` (7),
  `SDTV` (8).
- **The cutoff ("floor") is at `HDTV-1080p`, rank 2** — deliberately near the bottom of the
  acceptable band, not the top. Everything at or above it is considered satisfied and is never
  searched for. Everything *below* it is replaceable.
- **Any quality not in that list is disabled and sorted beneath all of it** — `Remux-2160p`,
  `Bluray-2160p`, `WEB 2160p`, `HDTV-2160p`, `BR-DISK`, `Raw-HD`, `Remux-1080p`, `CAM`,
  `Unknown`. That omission is the entire downgrade mechanism: Radarr compares a candidate to the
  file on disk by *profile index* and rejects anything lower-ranked, so making the remux rank
  below 1080p is the only way to replace it. Do not suggest "fixing" the profile by adding those
  qualities back — it would strand every oversized file permanently.
- Size caps live on the quality tiers (`quality_definition`), not on a global indexer limit, and
  the minimums are **per tier** because disc rips are naturally richer than web releases:

  | Tier | min | preferred | max |
  |---|---|---|---|
  | `Bluray-1080p` | 40 | 55 | 70 |
  | `WEBDL-1080p` / `WEBRip-1080p` / `HDTV-1080p` | 30 | 40 | 70 |
  | Sonarr's 1080p tiers | 15 | 45 | 70 |

  Units are MB per minute of runtime, so these are bitrate caps that scale with length. A
  120-minute film must be 3.6–8.4 GB on WEB, 4.8–8.4 GB on Bluray. Sonarr is lower because TV
  encodes genuinely run leaner. There is deliberately no global indexer max size — it would also
  cap the separate `2160p` profile.
- **`min` is the only reliable quality lever; `preferred` is a weak hint.** Radarr's
  `DownloadDecisionComparer` sorts by quality rank, then custom format score, then indexer
  priority, then **peer count**, and only then by closeness to `preferred`. A heavily-seeded lean
  release therefore wins before size is considered. Evidence: at `min 20`, a 3.19 GB / 22 MB/min
  WEBRip of Spider-Man with 3896 seeders beat a 9.65 GB / 67 MB/min AMZN WEB-DL with 560. Raise
  `min`, never `preferred`, to improve automatic picks.
- **The WEB minimum only decides titles with no qualifying Bluray** — i.e. new releases — because
  `Bluray-1080p` is rank 0 and wins before size matters. Measured across 12 titles, `min 30` gave
  an identical pick to `min 20` on 11, was strictly better on 1, and worse on none.
- **The failure mode of too high a `min` is silent.** Nothing warns you; RSS just doesn't grab, and
  the title sits in Wanted indefinitely. Diagnose with Interactive Search: the signature is
  `X GB is smaller than minimum allowed Y GB` on releases that otherwise look fine. Contrast with
  `Not enough seeders` or `not wanted in profile`, which are availability or correct filtering.
  For a single blocked obscure title, override that one grab rather than lowering the global `min`.
- **Why `min` matters as much as `max`:** RSS Sync and a deliberate search behave differently. A
  search fetches every candidate, scores them and weights toward `preferred`. RSS Sync evaluates
  releases one at a time as they appear and takes the first one that is merely *acceptable* — it
  has no notion of "best available". So whatever `min` permits is what RSS will eventually hand
  you. With `min` at 12.5 on 2026-11-04, RSS replaced an 11.08 GB 2160p Resident Evil with a
  1.89 GB WEBRip (20 MB/min) unprompted, and a hand-picked Pulp Fiction came in at 2.77 GB
  (18 MB/min). Deliberate searches on the same profile landed at 44, 56 and 60 MB/min. `min` was
  raised to 25 so both bad cases are rejected and every good one still passes. Raising `min` does
  not affect files already imported — it only gates new grabs.
- Config lives in `config/recyclarr/recyclarr.yml` (tracked in git). Recyclarr re-syncs nightly
  at 05:00, so **never change profiles in the Radarr UI** — edit the YAML and
  `docker compose run --rm recyclarr sync`.

Already completed: **Pulp Fiction (id 122)** — 83.5 GB `Remux-2160p` replaced by a 2.77 GB
`Bluray-1080p`, torrent removed, Offloads copy deleted, `df` confirmed 358 → 431 GB free.

## The worklist, in order. Do not go outside it.

`~new` is Radarr's `preferred` target (runtime × 45 MB/min). `net` is expected space reclaimed.

| # | id | now | ~new | net | title |
|---|---|---|---|---|---|
| 1 | 118 | 80.7 GB Remux-2160p | 7.7 | 73.0 | Mission: Impossible - The Final Reckoning |
| 2 | 117 | 75.4 GB Remux-2160p | 7.4 | 68.1 | Mission: Impossible - Dead Reckoning Part One |
| 3 | 102 | 57.0 GB Unknown (.m2ts) | 6.1 | 50.9 | The Fate of the Furious |
| 4 | 119 | 54.8 GB Remux-2160p | 6.1 | 48.7 | Star Wars: The Force Awakens |
| 5 | 116 | 53.3 GB Remux-2160p | 5.9 | 47.4 | Mission: Impossible - Rogue Nation |
| 6 | 101 | 47.7 GB BR-DISK (.iso) | 6.2 | 41.5 | Furious 7 |
| 7 | 128 | 29.1 GB Bluray-2160p | 6.5 | 22.6 | Spider-Man: Brand New Day |
| 8 | 125 | 28.2 GB Unknown | 6.7 | 21.5 | Spectre |
| 9 | 104 | 27.0 GB Bluray-2160p | 6.4 | 20.6 | F9 |
| 10 | 124 | 25.0 GB Unknown | 5.5 | 19.5 | The Hunger Games: Mockingjay - Part 1 |
| 11 | 99 | 21.3 GB Unknown | 5.9 | 15.4 | Fast Five |
| 12 | 103 | 20.3 GB Unknown | 6.2 | 14.1 | Fast & Furious Presents: Hobbs & Shaw |
| 13 | 134 | 12.9 GB WEBDL-2160p | 4.3 | 8.6 | Apocalypse Z: New World |

Total: **452 GB reclaimed for 81 GB of downloads**, 431 GB free → ~883 GB. The top 6 are 330 GB,
73% of the payoff.

### Progress as of 2026-11-04, and a re-grab list

7 of 15 done. `df` 403 GB free (it dips during the run: replacements download before the old files
are released). 239 GB still to reclaim from the 8 remaining: 117, 128, 125, 104, 124, 99, 103, 134.

**Four of the completed seven landed below the 25 MB/min floor**, because they were grabbed before
`min` was raised. Radarr will not improve them on its own — `Bluray-1080p` is rank 0, at the floor —
so they need a deliberate re-grab:

| id | Title | Got | MB/min | Better available |
|---|---|---|---|---|
| 122 | Pulp Fiction | 2.77 GB | 18 | 8.86 GB x265 BluRay (58) / 8.11 GB ATVP WEB-DL (53) |
| 118 | MI The Final Reckoning | 3.75 GB | 22 | 9.42 GB IMAX BluRay (55) |
| 101 | Furious 7 | 2.86 GB | 21 | 6.95 GB x265 EXTENDED (50) |
| 116 | MI Rogue Nation | 4.09 GB | 31 | 8.34 GB WEBDL (64) — optional, already in band |

Fate of the Furious (7.59 GB, 56) and SW Force Awakens (8.17 GB, 60) are what the design intended.

**To re-grab: Interactive Search → the release → override/force grab.** The rejection will read
`Existing file meets cutoff: HDTV-1080p []`, which is *not* a policy violation — it is the floor
design declining to auto-upgrade. **This is the one legitimate use of override.** Never override
`larger than maximum allowed`, `smaller than minimum allowed`, `not wanted in profile` or
`Hardcode subs found` — those are the protections doing their job.

**Also flagged in Cutoff Unmet but deliberately SKIPPED** — replacing these *costs* 47 GB total,
because they are small low-quality files and a 1080p replacement is bigger: ids 23, 138, 79, 54,
33, 11, 108, 93, 15, 106, 34, 28, 107 (Grand Prix, You Can See Everything, The Sum of All Fears,
Sicario, Lilo & Stitch, City of God, Jackass 3D, Universal Soldier: Regeneration, Das Boot,
Jackass Number Two, Bongwater, Jackass: The Movie, Jackass 2.5). They sit in Cutoff Unmet
harmlessly. If I ask about them, the answer is "later, once space is back" — except Das Boot,
which is mislabeled `Remux-1080p` at only 3.5 GB and should just be left alone.

## How to reach the APIs

Radarr, Sonarr, Prowlarr, qBittorrent and FlareSolverr all run `network_mode: service:gluetun`
and publish **no ports**. From the host you therefore cannot use `localhost:7878`. Two routes:

```bash
# Preferred — exec into the container, read its own API key, hit 127.0.0.1
docker exec radarr sh -c 'KEY=$(sed -n "s:.*<ApiKey>\(.*\)</ApiKey>.*:\1:p" /config/config.xml); \
  curl -fsS -H "X-Api-Key: $KEY" "http://127.0.0.1:7878/api/v3/<endpoint>"'

# Alternative — through Traefik from the host (needs -k; the cert is *.homeserver.lukan.rocks)
curl -sk -H "X-Api-Key: $(grep -oP '(?<=<ApiKey>)[^<]+' /home/lukanvanderlinde/services/data/radarr/config.xml)" \
  "https://radarr.homeserver.lukan.rocks/api/v3/<endpoint>"
```

Sonarr is port 8989. Useful endpoints: `movie/<id>`, `moviefile?movieId=<id>`, `queue?includeMovie=true`,
`wanted/cutoff?pageSize=100`, `qualitydefinition`, `qualityprofile`, `history/movie?movieId=<id>`.

Never print API keys into the conversation. Note that `docker compose config` interpolates and
echoes real secrets (gluetun's WireGuard key), so avoid it unredacted.

## Per-title verification — what I need from you

When I say a title has imported, check and report:

1. **The import landed.** `moviefile?movieId=<id>` returns one file whose `relativePath` ends in
   the new quality, and `movie/<id>` shows `hasFile: true`, `monitored: true`,
   `qualityProfileId: 7`.
2. **Quality is in-profile.** Should be `Bluray-1080p`, `WEBDL-1080p` or `WEBRip-1080p`. Anything
   else — especially still a 2160p/Unknown/BR-DISK name — means the import didn't replace, and I
   need to know immediately.
3. **Size is sane, not just legal.** Compare against the `~new` column. Legal is ≤ runtime × 70
   MB/min; *sensible* is near runtime × 45. **Flag anything under about 60% of the `~new` target.**
   This matters: the Pulp Fiction replacement came in at 2.77 GB against a 7.0 GB target (~2.2 Mbps
   vs the remux's 67 Mbps) and is permanent, because `Bluray-1080p` is rank 0 and therefore at the
   floor — Radarr will never improve it. If a release lands far under target, say so while I can
   still re-grab.
4. **Codec and audio from `mediaInfo`.** Report `videoCodec`, `resolution`, `videoBitDepth`,
   `audioCodec`, `audioChannels`. A note on audio: these remuxes carry DTS-HD MA / TrueHD lossless
   tracks and replacements usually carry AAC or EAC3. That is an expected trade, but call it out —
   on a receiver it is often more noticeable than the video drop.
5. **Then I remove the old torrent (with data) in qBittorrent and delete the superseded file from
   `library/Offloads/<title>/`.** After I say I've done both, confirm the space actually released:
   `df -h /home/lukanvanderlinde/services/library` should drop by roughly the old file's size.

## Traps that will mislead you — read before measuring anything

- **`df` is the only trustworthy measure on this share.** It is a CIFS mount with `nounix` and no
  `serverino`, so the client **fabricates inode numbers**. `st_ino`, `st_nlink`, `du` and
  `find -samefile` all give wrong answers, and `du` double-counts every hardlink (it dedupes by
  those fake inodes). `du` reading larger than `df` is normal and means nothing. This already
  cost one wasted step: 314 GB of "duplicate files" were confidently identified from inode
  comparisons plus `du -c` corroboration, acted on, and turned out not to exist — `df` never
  moved. **If `df` doesn't confirm a storage finding, the finding is wrong.** Do not repeat this.
- **Hardlinks cost nothing, and they are why deletion is two-step.** Radarr imports with
  `copyUsingHardlinks: true` onto a single mount, so a seeding torrent and its library copy are
  one blob under two names. Replacing a file *renames* the old name into `Offloads/`; the torrent
  still holds its own name. **The bytes release only when every name is gone** — so both the
  torrent removal and the Offloads deletion are required, and `df` will not move after only one
  of them. Expect no change until both are done; that is correct, not a failure.
- **Jellyfin can block the delete.** It holds an open handle on files it has opened, and SMB
  enforces share modes, so unlike a local filesystem the file cannot be unlinked while open. The
  symptom is a delete error, or a shell `rm` that "succeeds" and leaves the entry at **0 links**
  with the bytes still held and `df` unmoved. Caused by opening the item in Jellyfin (playback or
  media analysis). Fix: delete from the Jellyfin UI so it closes its own handle, or wait a few
  minutes. (Trickplay extraction was investigated and ruled out — it is already disabled for the
  Offloads library.) If the stack is stopped to force it, the CIFS mount must be active before
  containers restart, or they capture an empty directory.
- **`/data/Offloads` is not garbage.** It is Sonarr/Radarr's recycle bin on a deliberate 90-day
  clock **and** a Jellyfin library shared with friends so they can see what is leaving soon. The
  only thing ever removed from it by hand is a *superseded* copy — the old file of a title that is
  still in the library at 1080p, which was never "leaving". **Never** suggest emptying it, running
  *Clean Recycle Bin*, lowering `recycleBinCleanupDays`, or deleting anything else from it.

## Hard guardrails

- **You do not delete, move, or rename any media file.** Ever. You verify and measure; I act.
- **Never trigger *Search for Missing* or *Search All*.** 60 monitored file-less movies and 505
  monitored file-less episodes exist as a deliberate paused backlog — roughly 2.8 TB against a
  1.6 TB share. Monitoring them is harmless because RSS carries only recent uploads; the
  mass-search button is the hazard. Do not suggest unmonitoring them either; I want them kept.
- **Do not edit `config/recyclarr/recyclarr.yml` or any compose file** unless I ask. If
  verification suggests the config is wrong, explain what and why, and wait.
- **Do not change quality profiles in the Radarr/Sonarr UI** — Recyclarr reverts them at 05:00.
- Repo conventions are in `CLAUDE.md`; storage rules and gotchas in `docs/storage.md`; the
  network topology in `docs/network.md`. Read them before proposing anything structural.

## How to report

Per title, a few lines: pass/fail on each of the five checks, the actual numbers, the `df` delta,
and a clear **"proceed to #N"** or **"stop, here's the problem"**. Keep a running total of space
reclaimed against the 452 GB target. Tell me plainly if a replacement looks too lean to keep —
that call is cheap to act on now and impossible later.

---

## Follow-up for AFTER the list is finished: normalise file naming

Do not start this until all 13 downgrades are done. Every downgrade already writes a
correctly-named file, so running the bulk rename afterwards is one pass instead of two.

### The current state, measured 2026-11-04

The library is roughly 75% inconsistently named, and has been for a long time:

| | Consistent | Old / raw names |
|---|---|---|
| Shows, 206 episode files | 55 | **151** raw scene names, e.g. `Tulsa.King.S04E02.Blind.Rooster.1080p.PMTP.WEB-DL.DDP5.1.ENG.Atmos.ITA.H264-TBK.mkv` |
| Movies, 117 files | 24 | **93** with no quality suffix, e.g. `Trainspotting (1996).mkv` |

Also: series folders `Tulsa King` and `Westworld` are missing their year, and
`Movies/The Mighty Ducks (1996)/D3 The Mighty Ducks (1996).mkv` has a folder/file title mismatch.

Causes, both mundane:

- **Sonarr has `renameEpisodes: false`**, so imports keep whatever the release was called. This is
  the main one — 151 of 206 files.
- **Radarr has `renameMovies: true`** and does name new imports correctly (Pulp Fiction arrived as
  `Pulp Fiction (1994) Bluray-1080p.mkv`), but it never retro-fixed files imported before
  `{Quality Full}` was added to `standardMovieFormat`.

Note for whoever reads this later: `seriesFolderFormat` is `{Year}{Series TitleYear}`, which
*looks* broken but is not — `{Year}` renders empty and `{Series TitleYear}` yields
`Severance (2022)`. An earlier draft of this document wrongly cited it as a reason to avoid
touching naming. It is not a problem.

### Why it is safe

**Renaming does not break hardlinks or seeding.** A rename changes only the directory entry; the
blob is untouched, and the torrent's own name under `Torrents/` is a separate entry pointing at the
same bytes. So qBittorrent keeps seeding and nothing re-checks. It is a metadata-only operation
within one mount, so it is fast and moves no data.

The only real consequences: Jellyfin tracks by path and needs a library rescan afterwards, and any
external links or playlists pointing at old filenames break.

### Sequence

1. Sonarr → Settings → Media Management → **Rename Episodes = on**. (Or set it in
   `config/recyclarr/recyclarr.yml` — Recyclarr v8 *can* manage naming formats, via the
   `media-naming-sonarr.json` / `media-naming-radarr.json` schemas. Putting the format strings
   there version-controls them alongside the profiles. The bulk-rename *trigger* is a one-off
   operation, not a setting, so it stays manual.)
2. Decide whether to keep the current formats or move to the TRaSH-recommended ones (which add
   edition, codec, audio and release group). The current ones are minimal but clean and work well
   with Jellyfin — there is no strong reason to change them beyond taste.
3. Sonarr → Series → select all → **Rename Files**. Radarr → Movies → Mass Editor → **Rename**.
4. Fix the two year-less series folders and the Mighty Ducks mismatch (Radarr/Sonarr will handle
   the folders if `autoRenameFolders` / a folder rename is triggered; check the result rather than
   assuming).
5. Jellyfin → Dashboard → Scan All Libraries.
6. Confirm with `df` that nothing moved — a rename should change usage by zero. If `df` drops or
   grows, something copied instead of renaming, which would mean the single-mount assumption broke.
