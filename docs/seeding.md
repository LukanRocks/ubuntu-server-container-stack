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

Safety rails, in rough order of how much trouble they save:

- **Refuses to run if `library` is not a live CIFS mount.** A stale mount makes every file look
  missing and would mark all 170+ torrents stale.
- **Aborts on any non-200 from an arr API** rather than treating a failure as an empty library.
- **Aborts if both arrs report zero files.**
- **Circuit breaker at 25 removals**, overridable only with `--force`.
- Never acts on `unmanaged` torrents without `--include-unmanaged`.

Because history is only read 1000 records deep, a genuinely stale torrent whose import record
has aged out lands in `unmanaged` rather than `stale` — reported, never auto-removed. That's the
safe direction; review that list by hand occasionally.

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
