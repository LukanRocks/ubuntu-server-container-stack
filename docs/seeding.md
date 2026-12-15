# Seeding lifecycle

The policy, in one line: **seed a torrent for exactly as long as its data still has a name under
`Movies/` or `Shows/`.**

That covers both halves of the intent — keep serving what's in the library, stop serving what
was upgraded away or deleted — and it needs no tag logic, because media tagged `keep` simply
satisfies the rule for longer.

## Why the arrs can't enforce this

Sonarr and Radarr import by hardlink (`copyUsingHardlinks: true`), so after an import the data
has **two names**: `Torrents/<release>.mkv` and `Movies/<Title>/<Title> Bluray-1080p.mkv`. One
blob, two directory entries, counted once by `df`. Deleting either name leaves the other intact
— which is why removing a torrent *with its data* never endangers the library copy.

The problem is what happens on an upgrade or a delete:

1. The arr imports the replacement file.
2. The arr moves the old library file to `Offloads/` (the 90-day recycle bin).
3. **The arr never touches the old torrent.**

The arr's only link to a torrent is the `downloadId` it records in history at import time; once
imported it stops tracking that download, and there is no reverse index from "this file was
deleted" back to "the torrent it came from". So the old data keeps a torrent name forever, and
when the recycle bin expires at 90 days it frees **nothing**, because the torrent still holds
the other name. Space only returns when *every* name is gone.

This is not hypothetical. Two cases found on 2026-12-15:

- **Westworld S01–S03** — upgraded 1080p → 2160p under the `keep` tag. The 2160p files are in
  the library; the three 1080p torrents were still seeding 33 GiB of data with no library name
  left at all.
- **Tulsa King** — deleted from Sonarr, so 83 GiB sat in `Offloads/` *and* in 11 torrents. The
  bin would have expired and returned zero bytes.

Note that `keep` offers no protection here. It keeps the *media*; it does nothing for the
*torrent* the media was upgraded away from, and `keep` items are the ones being upgraded most.

## Why `nlink` alone is not the test

The tempting check is "does this torrent's file still have another hardlink". It is wrong by up
to 90 days. While an upgraded file sits in `Offloads/`, the data still has two names — torrent
plus recycle bin — so `nlink` is 2 and nothing looks stale, even though the library copy is
already gone.

Worse, `nlink` is not even trustworthy on this mount — a bulk directory scan reports every
hardlink as `nlink=1`, while an individual `stat` on the same file reports 2 (see
[storage.md](storage.md)). And even when it is right it only reports *how many*
names exist, not *where*. A `nlink=2` file may be paired with a live library file or with an
expiring `Offloads/` copy, and those mean opposite things. Inode numbers are fabricated here, so
the other name's path can't be resolved that way either.

So the real test is **"is there a twin under `Movies/` or `Shows/`"**, with `Offloads/`
deliberately excluded. Byte size is the join key, because size is truthful on this mount and
survives renames — which matters, since most of the library carries renamed or raw scene names.

## What the script does

[scripts/seed-reconcile.py](../scripts/seed-reconcile.py) classifies every torrent:

| Bucket | Meaning | Action |
| --- | --- | --- |
| `live` | at least one payload file has a twin in `Movies/`/`Shows/` | keep seeding |
| `stale` | no twin, but an arr imported it once | removed by `--apply` |
| `unmanaged` | no twin and no import history — manual download, or pruned history | reported only |
| `incomplete` | still downloading | ignored |
| `no_payload` | nothing that looks like a media file (e.g. a fake release) | reported only |

One matching file is enough to call a torrent live. Releases routinely bundle featurettes that
`importExtraFiles: False` means the arrs never import, so "1 of 7 files matched" is a healthy
movie, not a partial one. Matching is deliberately generous: a false match keeps a stale torrent
seeding, which is harmless, while a false miss would delete live data.

```sh
scripts/seed-reconcile.py              # report (default, read-only)
scripts/seed-reconcile.py --apply      # remove stale torrents and their data
scripts/seed-reconcile.py --json       # machine-readable
scripts/seed-reconcile.py --no-report  # don't write to reports/
```

Safety rails, in rough order of how much trouble they save:

- **Refuses to run if `library` is not a live CIFS mount.** A stale mount makes every file look
  missing and would mark all 170+ torrents stale.
- **Aborts on any non-200 from an arr API** rather than treating a failure as an empty library.
- **Aborts if both arrs report zero files.**
- **Circuit breaker at 25 removals**, overridable only with `--force`.
- Never acts on `unmanaged` torrents without `--include-unmanaged`.

## Schedule and reports

Every run writes `reports/seed-reconcile-<date>_<time>.txt` — the same output as stdout, plus a
`df` line at the top (and a second one after a removal, since `df` is the only honest measure
here). `reports/` is gitignored; nothing in it is ever cleaned up automatically, so prune it by
hand if it gets noisy.

Scheduled fortnightly via the **user** crontab — not a systemd unit, because installing one
needs root and this needs none. The user is in the `docker` group, which is the only privilege
the script requires:

```cron
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
0 6 1,15 * * /home/lukanvanderlinde/services/scripts/seed-reconcile.py >> /home/lukanvanderlinde/services/reports/cron.log 2>&1
```

06:00 on the 1st and 15th. Two details that matter:

- **Absolute paths are mandatory.** cron runs with `$HOME` as the working directory, so a
  relative `./scripts/...` would silently never run. The script itself locates the repo from its
  own path, so it works from any directory.
- **06:00, not 05:00** — Recyclarr's supercronic syncs the quality profiles at 05:00 and an
  upgrade grab can follow it. Leaving an hour avoids reconciling against a library that is mid
  import.

It runs in **report-only mode**. Reading a couple of reports before switching the crontab to
`--apply` is the point of the delay — the removals are irreversible, and the circuit breaker
only catches scale, not a wrong-but-small answer. `reports/cron.log` catches crashes and the
preflight aborts, which the per-run report files cannot (the script exits before writing one).

## Why things land in `unmanaged`, and what to do about them

`unmanaged` means "no twin in the library **and** no import record" — so the script can't prove
an arr ever owned it, and refuses to remove it. Three different causes land here, and only the
last is a true orphan:

1. **Never imported.** Downloaded outside the arrs, or into a folder no arr manages.
2. **History aged out.** Only 1000 records are read.
3. **The media was deleted from the arr**, which deletes its history rows with it. This one is
   permanent — such a torrent can *never* be classified `stale`, because the `downloadId` link
   that would prove ownership was destroyed along with the movie. It will sit in `unmanaged`
   forever until someone looks at it.

That third case is why this list needs an occasional human pass rather than being noise. The
three entries found on 2026-12-15 were one of each kind, and all three have since been settled.
How each was resolved is a useful worked example:

**Will Wright MasterClass — 4.97 GiB, 21 files, never imported.** `Courses/` is a Jellyfin
library with no arr root folder, so nothing automatic will ever import into it. The existing
classes follow a `<Instructor> - Teaches <Subject>` folder pattern (Negreanu, Kasparov, Penn &
Teller, Ivey) and there is no Will Wright folder — it was downloaded and never filed. Since
`Torrents/` isn't mounted into Jellyfin, the data was unplayable where it sat.

**Resolved 2026-12-15 by moving, not linking.** The payload was `mv`'d to
`Courses/MasterClass/Will Wright - Teaches Game Design and Theory/` and the torrent removed with
`deleteFiles=false`, deliberately ending the seed. A hardlink would have kept it seeding for
free, but the call was that a one-off course isn't worth serving. Two things made this clean:
the payload's `NN Title.mp4` layout already matched the convention the other classes use
(`<Instructor> - Teaches <Subject>`), and moving within the single mount is a rename, so 5 GB
relocated instantly and freed nothing — correctly, since it was a relocation, not a reclaim.

Order matters if you repeat this: **move first, then remove the torrent without its data.** The
reverse risks the torrent being gone if the move fails. Content filed under `Courses/` is
outside the script's library dirs by design, so anything still seeding for it would keep
reporting as `unmanaged` — correct for content no arr manages.

**Time of the Gypsies — 2.82 GiB, grabbed but unimportable.** It *is* in Radarr (id 246,
monitored, `hasFile=false`, 1080p profile, 142 min), and Radarr grabbed it twice (2026-11-07 and
2026-11-10, The Pirate Bay via Prowlarr). It then refused to import, in its own words:

```
One or more movies expected in this release were not imported or missing
…Extended.Cut.Part1.mkv → "File is suspected multi-part file, Radarr doesn't support this"
                          "Unable to determine if file is a sample"      (same for Part2-Part5)
```

The release is a **5-part split**, and Radarr has no stacked-file support, so it imports nothing
and parks the download in the queue as `completed / warning` indefinitely. That is the whole
reason — **not** a size rejection. An earlier version of this section also blamed the 1080p
profile's 30 MB/min floor; that was wrong. Radarr parsed the release as **`SDTV`** (`id=1,
resolution=480`) because the title carries no resolution marker, and `SDTV` is still at Radarr's
defaults of `min=0, pref=95, max=100` MB/min — Recyclarr only manages the 1080p and 2160p tiers
— so 20.3 MB/min passed easily. The fact that it was grabbed at all proves the size check never
fired.

It also entered through the fallback tiers the 1080p profile keeps enabled below the cutoff, and
because `SDTV` sits under the `HDTV-1080p` cutoff a successful import would have been instantly
cutoff-unmet, so Radarr would have kept searching regardless.

**But the multi-part rejection was only the visible half.** The deeper problem was Radarr's
*second* message on every file — `Unable to determine if file is a sample` — which is not
fussiness but a **read failure**. All five `.mkv` files fail at `open()` with `EINVAL`, from the
host and from inside containers alike, via `cp`, `dd`, `head` and `ffprobe`. Every small file
beside them (`.srt`, `.nfo`, artwork) reads fine, a 6.4 GB control movie on the same mount reads
fine, and so does another qBittorrent-written 2 GB `.mkv` — so it is these five files, not the
share. `stat` reports them fully allocated, and `dmesg` showed no CIFS errors, so the underlying
SMB cause was never identified.

**Resolved 2026-12-15 by deleting it**, after confirming the payload is unopenable. ~2.82 GiB
returned (observed −2.43 GiB over 100 s with downloads writing ~0.51 GiB at 5.2 MiB/s). The
Radarr entry was deleted with `addImportExclusion=true` so a future list import can't re-add it
and restart the cycle, and Jellyfin dropped its items on the next scan with no manual
intervention.

Two lessons worth keeping. **`Unable to determine if file is a sample` means Radarr could not
read the file** — treat it as a corruption signal, not noise. And verify that media is
*readable*, not merely present, before planning any remux or manual import: a `du`/`stat`-based
check says these files were fine, and an earlier version of this section accordingly advised
joining the five parts into one file, which could never have worked. `ffprobe` is the cheap test.

Also worth recording for anyone attempting a split-file import here: **this Jellyfin
(12.2.20261005) did not stack the parts** under either `… - part1.mkv` or `… - cd1.mkv` naming.
Both produced one matched `Movie` for the first part plus four stray unmatched `Video` items, so
a stacked layout is not a working option on this version regardless of file health.

**X2 (2003) — 2.08 GiB, the real orphan.** Not in Radarr at all, yet its `Offloads/` copy is
named `X2 (2003) Bluray-1080p Proper.mp4` — Radarr's own naming convention. So Radarr *did*
import and rename it, and the movie was later deleted, taking its history with it (cause 3
above). Its only remaining library name is the `Offloads/` twin, which means it is the
soft-deleted case: the torrent and the recycle-bin copy hold the same blob, so **the bin expiry
will free nothing** while the torrent survives.

**Resolved 2026-12-15 by removing both names** — the torrent with `deleteFiles=true` and the
whole `Offloads/X2 (2003)/` folder (mp4, `.srt`, artwork, trickplay). That returned ~2.04 GiB,
confirmed against the `df` reporting lag: `used` fell 1.58 GiB over 100 s while downloads wrote
~0.46 GiB at 4.7 MiB/s. Had only the torrent gone, the bin would have expired later and freed
nothing. The alternative, if the film were still wanted, was to re-add it to Radarr and import
the existing data rather than re-download it.

A verification footgun found while checking this: `find -iname '*X2*'` matches **`x265`**, so it
flags every HEVC release on the share. Match the actual folder name (`X2 (2003)*`) instead.

## qBittorrent access

The script reaches the WebUI through `docker exec` (there is no host port — qBittorrent runs in
gluetun's network namespace), and needs one of:

- `WebUI\LocalHostAuth=false` in `data/qbittorrent/qBittorrent/qBittorrent.conf`. This grants
  unauthenticated access **only to processes inside gluetun's netns** — gluetun, qbittorrent,
  radarr, sonarr, prowlarr, flaresolverr. Requests arriving through Traefik come from the bridge
  network, not loopback, so the LAN-facing WebUI still demands the password.
- or `secrets/qbittorrent_secrets` containing `QBT_USERNAME=` and `QBT_PASSWORD=`, which the
  script uses to log in. Preferred if you'd rather not loosen the WebUI at all.

The script tries unauthenticated first and falls back to the secrets file.

## Share limits are deliberately not used

An earlier design set per-category ratio/seed-time limits and let the arrs' *Remove Completed
Downloads* do the cleanup. It was dropped: category limits can't be fully configured through the
WebAPI (`shareLimitsMode=Custom` returns HTTP 400 on WebAPI 2.16.2), the global ratio engine is
disabled, and the result would have been a policy that silently might not fire. More
importantly, a ratio-based rule answers the wrong question — it stops seeding things you still
have, and keeps seeding things you don't.

`removeCompletedDownloads` is therefore left `False` on both download clients, and the ~150
manually-added torrents in the `done` category are never touched by any automatic rule.

## Fake releases

Watch for releases whose entire payload is a `.exe` of roughly the right size. Four such Tulsa
King "episodes" were found seeding on 2026-12-15, and one was **re-grabbed automatically** after
deletion because the release was still eligible. Deleting the torrent is not enough — mark the
grab as failed so the release is blocklisted:

```sh
# find the grabbed history record, then:
curl -X POST -H "X-Api-Key: $KEY" "http://127.0.0.1:8989/api/v3/history/failed/<historyId>"
```

They show up in the script as `no_payload`. They pose no risk to this host — Windows binaries on
Linux, never executed — but the box uploads them to other people until removed.
