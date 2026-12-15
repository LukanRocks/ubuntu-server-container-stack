# Storage layout

Everything the media stack reads or writes lives on one SMB share from the TrueNAS box,
mounted **once** at `library/` in the repo root (`$DOCKER_LIBRARY_MOUNT_DIR`). Containers
bind subdirectories of that single mount.

## Why one mount and not one per folder

Radarr and Sonarr import a finished download by **hardlinking** it into the media library:
the file appears in both places, costs disk space once, and qBittorrent keeps seeding the
same bytes. If the link can't be made they silently fall back to copying — two full copies
of every file on the NAS.

Hardlinks cannot cross a mount point. This share used to be mounted as six separate CIFS
mounts, one per folder under a `mounts/` directory, which the kernel treats as six devices.
Measured at the time, with each folder on its own mount:

```
stat -c %d  ->  torrents 130    movies 56    shows 52
ln <torrents>/.src <movies>/.lnk
  -> ln: failed to create hard link: Invalid cross-device link
```

Within a single mount, the same operation works — SMB3 against TrueNAS supports hardlinks
fine (`links=2`, one inode). So the mount layout was the only obstacle, and
`Invalid cross-device link` is the symptom to recognise if anyone splits it up again.

One mount buys three things:

1. **Hardlinks** on import, instead of copies.
2. **Atomic completion** — qBittorrent moving a finished torrent out of `incomplete/` is a
   rename on the same device, not a copy-then-delete.
3. **Identical path strings everywhere.** qBittorrent reports a download at
   `/data/Torrents/movies/Film.mkv`, and that exact path resolves inside Radarr. This is
   why no *remote path mapping* is needed — do not add one; it's the usual cause of
   "import failed" in arr setups.

## Layout

```
//192.168.1.6/Library  ->  library          ONE cifs mount, one device
├── Movies/        Jellyfin library  | Radarr root folder  /data/Movies
├── Shows/         Jellyfin library  | Sonarr root folder  /data/Shows
├── Books/         Jellyfin library
├── Courses/       Jellyfin library  | not managed by any arr
├── Offloads/      arr recycle bin, 90 days | Jellyfin "leaving soon" library
├── 3DPrinting/    Bambuddy external root
├── ISOs/          not mounted by any container
├── Manuals/       not mounted by any container
└── Torrents/      qBittorrent, and the only place it can write
    ├── incomplete/    temp path; completing is a rename, same device
    ├── movies/        EMPTY — see below
    └── shows/         EMPTY — see below
```

**Downloads land flat in `Torrents/`, not in per-category folders.** The `movies` and `shows`
categories do carry save paths of `/data/Torrents/{movies,shows}`, but Automatic Torrent
Management Mode is off (qBittorrent's default — there is no `DisableAutoTMMByDefault` key in
`qBittorrent.conf`), and without AutoTMM a category's save path is never applied. Every torrent
uses `Session\DefaultSavePath=/data/Torrents/` instead, so those two folders sit empty while 150+
release folders and loose files live at the `Torrents/` root. Nothing is broken by this — it is
one mount, so hardlinks and atomic moves work regardless of subfolder — but do not read the two
folders as evidence of where anything is, and do not "fix" it by enabling AutoTMM without
checking what it would relocate.

| Container | Host path | Container path |
| --- | --- | --- |
| qbittorrent | `library/Torrents` | `/data/Torrents` |
| sonarr / radarr | `library` | `/data` |
| jellyfin | `library/{Movies,Shows,Books,Courses,Offloads}` | `/media/movies`, `/media/shows`, … |
| bambuddy | `library/3DPrinting` | `/external/3d-printing` |

An arr app needs **both ends of the link** in one bind, so it mounts the whole share at
`/data`. qBittorrent only ever writes inside `Torrents`, so it gets just that subdirectory —
it cannot reach `Movies` or `Shows` at all. The paths still line up because
`library/Torrents` is mounted at `/data/Torrents`, the same string an arr app sees.

Keep share folder names free of spaces. A space forces the whole volume mapping to be
quoted (`- "$DOCKER_LIBRARY_MOUNT_DIR/Some Folder:/target"`) and had to be escaped octally
(`3D\040Printing`) back when each folder had its own fstab line — which is why
`3D Printing` was renamed to `3DPrinting`. Container-side paths may differ from the share's
(`3DPrinting` is mounted at `/external/3d-printing`, since Bambuddy's
`BAMBUDDY_EXTERNAL_ROOTS` points there).

## Adding a folder

**No `/etc/fstab` change is needed.** Create the directory on the NAS (or just
`mkdir library/<name>`, since the mount is writable) and bind it into a service:

```yaml
    volumes:
      - $DOCKER_LIBRARY_MOUNT_DIR/<Name>:/some/path:rw
```

An fstab line is only needed to mount a *different* share.

## The mount itself

One line in `/etc/fstab`, automounted by systemd:

```
//192.168.1.6/Library  /home/lukanvanderlinde/services/library  cifs  credentials=/home/lukanvanderlinde/services/secrets/truenas,uid=1000,gid=1000,file_mode=0644,dir_mode=0755,iocharset=utf8,vers=3.0,rw,_netdev,nofail,x-systemd.automount  0  0
```

`secrets/truenas` is read by `mount.cifs`, not by Docker — which is why it is named without
the `_secrets` suffix the compose env files use, and holds no `KEY=VALUE` lines.

After editing that line:

```bash
sudo systemctl daemon-reload                                        # generates the .mount/.automount units
sudo systemctl start home-lukanvanderlinde-services-library.automount  # installs the autofs trigger
ls library                                                   # first access performs the mount
```

The `systemctl start` is easy to miss and not optional: `daemon-reload` only *generates* the
automount unit, so without starting it there is no autofs trigger and the `ls` silently
mounts nothing — it just lists an empty directory. No `systemctl enable` is needed; the
fstab generator writes the `.wants` symlink itself, so the mount returns after a reboot.

## Measuring usage: `df` is the only thing that tells the truth

The share is mounted `nounix` with no `serverino` (see `findmnt -no OPTIONS library`). Without
POSIX extensions or server-provided inode numbers, **the CIFS client invents inode numbers.**
They are fabricated per directory entry and say nothing about file identity. That breaks, all
at once:

- `stat`'s inode number — two names for one blob report *different* inodes.
- `du` — it deduplicates hardlinks *by inode*, so on this mount it **double-counts every
  hardlink**. `du` reporting more than `df` is normal here and means nothing.
- `find -samefile`, and any backup or sync tool that detects hardlinks the same way.

Only `df` reflects what the server actually stores.

**`st_nlink` is unreliable too, and it fails in the worst possible way: inconsistently.** The
same file reports a different link count depending on *how* you ask. Measured 2026-12-15 on one
confirmed hardlink pair:

| How it was queried | Reported `nlink` |
| --- | --- |
| `stat` on the single path | **2** (correct) |
| `find <single path> -printf '%n'` | **2** (correct) |
| `find <directory> -printf '%n'` over the tree | **1** (wrong) |
| `stat` again right after reading the file | **1** (wrong) |

A bulk directory walk reads cached directory-entry metadata, where the client fills in `1`; an
individual `stat` fetches real file info. So a scan of a whole folder quietly reports every
hardlink as unlinked, and the value can flip back after unrelated I/O.

This was briefly "corrected" in this document to say `nlink` is accurate, on the strength of a
controlled `ln` test plus individual `stat` calls — both of which happen to hit fresh metadata
and so agree. A directory-wide scan does not. **Do not build anything on `nlink` here.**

The ground truth is `df`: deleting a 1.66 GiB file that a tree scan reported as `nlink=1` freed
**zero bytes**, proving it had a second name all along.

Even where `nlink` is right it answers the wrong question: it says *how many* names exist, never
*where*. A file with two names may be paired with a live library file or with an expiring
`Offloads/` copy, and those mean opposite things for seeding. Since inode numbers are fabricated,
the other name's path can't be resolved that way either. Use **file size in bytes**, which is
truthful, as the join key when you need to find a blob's other names — that is what
[scripts/seed-reconcile.py](../scripts/seed-reconcile.py) does, and why it touches neither
`nlink` nor inodes.

**The worked example, 2026-11-04.** `du` summed to 1.8 TB while `df` reported 1.3 TB used. That
360 GB gap was read as "some files are stored twice", and five titles were identified as
duplicates on the strength of differing inode numbers plus `du -c` showing two copies for each
pair. Both signals came from the same fabricated numbers, so the second confirmed nothing. The
relink that followed created five extra hardlinks, freed **zero bytes**, and `df` never moved —
which was the only honest measurement in the whole exercise. The duplicates did not exist.

Before acting on any storage finding here, confirm it with `df`. If `df` doesn't agree, the
finding is wrong.

**But give it a minute.** `df` is truthful, not instant — the server reports freed space
asynchronously. Measured 2026-12-15: deleting 3.13 GiB left `used` *unchanged* immediately
afterwards, and only caught up about 90 seconds later, at which point it had dropped 3.0 GiB
(the shortfall being concurrent downloads, which were running at 6.2 MiB/s). Check `df` straight
after an `rm` and it will tell you the deletion did nothing. Wait, then re-check, and subtract
whatever the active downloads wrote in between.

Adding `serverino` to the mount options in `/etc/fstab` would make the client use the server's
real file IDs and restore all of the above. It needs a remount, so every container binding the
share has to be recreated — worth doing deliberately, not in passing.

## Hardlinks cost nothing

Radarr and Sonarr import with `copyUsingHardlinks: true`, so a seeding torrent and its library
copy are **one blob under two names** — `Torrents/…` and `Movies/…` — not two copies. That is
the whole payoff of the single mount, and it means seeding costs no extra space.

The corollary matters when reclaiming space: **the bytes die only when every name is gone.**
Replacing an oversized file moves the old name into `Offloads/` (a rename, same blob) and the
torrent still holds its own name. So the space returns only after *both* the recycle-bin copy
expires and the torrent is removed. Remove the torrent and the 90-day clock does the rest;
forget it and the space never comes back, with nothing to warn you.

## Offloads/ is a retention tier, not a bin

`Offloads/` is Sonarr's and Radarr's recycle bin (`recycleBin: /data/Offloads/`,
`recycleBinCleanupDays: 90`) **and** a Jellyfin library
([jellyfin.yaml](../compose/arr/jellyfin.yaml) mounts it at `/media/offloads`), shared with
friends over the Tailscale node so everyone can see what is leaving soon.

So: **never empty it, never run *Clean Recycle Bin*, never lower the cleanup days, never delete
from it by hand.** The 90-day expiry is the only thing that should remove anything. Content
there is deliberately retained for a last chance to watch.

One accepted consequence: the apps use the same recycle bin for deletions *and* for files
replaced by an upgrade, so a superseded copy also shows up in the Offload library as "leaving
soon" for 90 days even though its title is still in the main library. That is tolerated rather
than automated around.

## Gotchas, by symptom

**An empty directory inside the container, forever.** Mount before starting a container that
binds it. Docker binds with `rprivate` propagation and `create_host_path: true`, so a
container started while the path is unmounted captures the empty mount point and never sees
the share even after the host mounts it. Confirm with `findmnt -T library` before
`docker compose up`, and recreate (not restart) the container to fix it.

**`Read-only file system` while `docker inspect` says `rw=true`.** `:ro`/`:rw` on a volume
line cannot grant access a bind doesn't already have. The `ro`/`rw` flag in `/etc/fstab`
decides; change it there, `daemon-reload`, and remount.

**`target is busy` on unmount.** A container still holds the bind. Stop it first — with the
whole stack, `docker compose down`.

**`mount error(2): No such file or directory`.** The subpath doesn't exist in the share.
There's no `smbclient` on this host, so a path can't be verified locally before mounting —
check the TrueNAS UI.

**Root-owned files.** Shouldn't happen: the share mounts with
`uid=1000,forceuid,gid=1000,forcegid`, so everything a container creates belongs to
`lukanvanderlinde` regardless of the user inside the container. No `user:` or `group_add:`
is needed.

## Download and import conventions

- qBittorrent categories are declared in `data/qbittorrent/qBittorrent/categories.json`, but
  their save paths are inert while AutoTMM is off — see the note under [Layout](#layout).
  Categories are still useful as labels; just don't expect them to place files.
- Keep the temp path inside the same mount (`/data/Torrents/incomplete`) so completing a
  torrent stays a rename.
- Seeding is reconciled against the library by
  [scripts/seed-reconcile.py](../scripts/seed-reconcile.py) — see
  [seeding.md](seeding.md) for the lifecycle it enforces and why the arrs can't do it
  themselves.
- Arr root folders are `/data/Movies` and `/data/Shows` — the same directories Jellyfin
  reads as `/media/movies` and `/media/shows`.
- Never configure a remote path mapping in Sonarr/Radarr. The paths already agree; a mapping
  can only break them.
- Don't move downloads out of `Torrents/` by hand while they're seeding. Let the arr app
  import (hardlink) and leave the original in place.

Related: [network.md](network.md) explains why NAS traffic is unaffected by the VPN tunnel —
CIFS is mounted by the host kernel, so a container behind gluetun sends no SMB packets
through its own network stack.
