#!/usr/bin/env python3
"""Reconcile qBittorrent's seeding set against what is actually in the library.

Policy: seed a torrent for exactly as long as its data still has a name under
Movies/ or Shows/. When Radarr/Sonarr upgrade or delete a file, the old library
name goes away but the torrent keeps its own hardlink, so the data is never
freed and the torrent seeds something that is no longer in the library. This
finds those and, with --apply, removes them.

Offloads/ deliberately does NOT count as "in the library". It is a 90-day
recycle bin: while a file sits there the data still has two names (torrent +
recycle bin), so a plain hardlink-count check cannot see the difference and
would wait out the full 90 days before noticing. Checking for a twin under
Movies/ or Shows/ catches it immediately. Removing the stale torrent then lets
the bin expiry actually return the space, instead of freeing nothing because
the torrent still holds the other name.

Read-only by default. --apply removes stale torrents *and their data*; the
library hardlink is a separate name and is never affected.

    scripts/seed-reconcile.py                 # report only
    scripts/seed-reconcile.py --apply         # remove stale torrents
    scripts/seed-reconcile.py --json          # machine-readable

Why size and not inodes: this is a CIFS mount with nounix and no serverino, so
the client fabricates inode numbers — the same data reports a different inode
under each of its names. That breaks `du` dedup and `find -samefile`. st_nlink
is no better: a bulk directory scan reports every hardlink as nlink=1 while an
individual stat on the same file reports 2, so it flips with cache state. And
even when right it says how many names exist, never where they are, which is
the thing that matters here. File size in bytes is truthful, so size is the
join key throughout, and this script reads neither nlink nor inodes. See
docs/storage.md.
"""
import argparse, collections, datetime, json, os, subprocess, sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(REPO, 'library')
LIBRARY_DIRS = ('Movies', 'Shows')          # what counts as "in the library"
CONTAINER_LIB = '/data'
MEDIA_EXT = {'.mkv', '.mp4', '.avi', '.m2ts', '.iso', '.ts', '.m4v', '.mpg',
             '.mpeg', '.wmv', '.mov', '.divx'}
MIN_PAYLOAD = 50 * 1024 * 1024              # ignore samples/extras when matching
MAX_REMOVALS = 25                           # circuit breaker; override with --force
G = 1024 ** 3


# ---------------------------------------------------------------- plumbing

def die(msg):
    sys.exit(f"seed-reconcile: {msg}")


def curl(container, port, path, api_key=None, post=None):
    """GET/POST a container-local API through docker exec."""
    cmd = ['docker', 'exec', container, 'curl', '-s', '-o', '/tmp/_sr', '-w', '%{http_code}']
    if api_key:
        cmd += ['-H', f'X-Api-Key: {api_key}']
    if post is not None:
        cmd += ['-X', 'POST']
        for k, v in post:
            cmd += ['--data-urlencode', f'{k}={v}']
    cmd.append(f'http://127.0.0.1:{port}{path}')
    code = subprocess.run(cmd, capture_output=True, text=True).stdout.strip()
    body = subprocess.run(['docker', 'exec', container, 'cat', '/tmp/_sr'],
                          capture_output=True).stdout
    if code != '200':
        die(f"{container}{path} returned HTTP {code} — aborting rather than "
            f"treating an API failure as an empty library")
    return body


def api_key(app):
    cfg = os.path.join(REPO, 'data', app, 'config.xml')
    try:
        for line in open(cfg):
            if '<ApiKey>' in line:
                return line.split('<ApiKey>')[1].split('</ApiKey>')[0]
    except OSError as e:
        die(f"cannot read {cfg}: {e}")
    die(f"no <ApiKey> in {cfg}")


def host_path(p):
    return LIB + p[len(CONTAINER_LIB):] if p.startswith(CONTAINER_LIB + '/') else p


def disk_free():
    """df is the only honest size measure on this mount (see docs/storage.md)."""
    r = subprocess.run(['df', '-B1', '--output=size,used,avail,pcent', LIB],
                       capture_output=True, text=True)
    try:
        size, used, avail, pct = r.stdout.strip().splitlines()[-1].split()
        return (f"{int(size)/G:.0f} GiB total, {int(used)/G:.0f} used, "
                f"{int(avail)/G:.0f} free ({pct})")
    except (ValueError, IndexError):
        return 'unavailable'


def preflight():
    """A stale mount would make every file look missing and every torrent stale."""
    r = subprocess.run(['findmnt', '-T', LIB, '-o', 'FSTYPE', '-n'],
                       capture_output=True, text=True)
    if 'cifs' not in r.stdout:
        die(f"{LIB} is not a live CIFS mount (findmnt says {r.stdout.strip()!r}). "
            f"Refusing to run — see docs/storage.md.")
    probe = [d for d in LIBRARY_DIRS if not os.path.isdir(os.path.join(LIB, d))]
    if probe:
        die(f"missing library dirs {probe} under {LIB} — mount may be half-up")


# ---------------------------------------------------------------- inputs

def qbt_auth():
    """Prefer unauthenticated localhost; fall back to the secrets file."""
    probe = subprocess.run(
        ['docker', 'exec', 'qbittorrent', 'curl', '-s', '-o', '/dev/null',
         '-w', '%{http_code}', 'http://127.0.0.1:8080/api/v2/app/version'],
        capture_output=True, text=True).stdout.strip()
    if probe == '200':
        return
    sec = os.path.join(REPO, 'secrets', 'qbittorrent_secrets')
    if not os.path.exists(sec):
        die("qBittorrent needs auth (HTTP %s) and %s does not exist. Either set\n"
            "  WebUI\\LocalHostAuth=false in data/qbittorrent/qBittorrent/qBittorrent.conf\n"
            "or create the secrets file with QBT_USERNAME= and QBT_PASSWORD=."
            % (probe, sec))
    env = dict(l.strip().split('=', 1) for l in open(sec)
               if '=' in l and not l.startswith('#'))
    out = subprocess.run(
        ['docker', 'exec', 'qbittorrent', 'curl', '-s', '-c', '/tmp/_sr_cookie',
         '-X', 'POST', 'http://127.0.0.1:8080/api/v2/auth/login',
         '--data-urlencode', f"username={env.get('QBT_USERNAME','')}",
         '--data-urlencode', f"password={env.get('QBT_PASSWORD','')}"],
        capture_output=True, text=True).stdout
    if 'Ok' not in out:
        die("qBittorrent login failed using secrets/qbittorrent_secrets")


def qbt(path, post=None):
    cmd = ['docker', 'exec', 'qbittorrent', 'curl', '-s', '-b', '/tmp/_sr_cookie']
    if post is not None:
        cmd += ['-X', 'POST']
        for k, v in post:
            cmd += ['--data-urlencode', f'{k}={v}']
    cmd.append(f'http://127.0.0.1:8080/api/v2{path}')
    return subprocess.run(cmd, capture_output=True, text=True).stdout


def library_sizes():
    """size -> paths, for every file under the library dirs."""
    idx = collections.defaultdict(list)
    for d in LIBRARY_DIRS:
        root = os.path.join(LIB, d)
        for dirpath, _, names in os.walk(root):
            for n in names:
                p = os.path.join(dirpath, n)
                try:
                    idx[os.path.getsize(p)].append(p)
                except OSError:
                    pass
    return idx


def arr_state():
    """Current file paths the arrs believe in, plus hash -> media and keep tags."""
    files, owner, keep_hashes = set(), {}, set()

    rk = api_key('radarr')
    movies = json.loads(curl('radarr', 7878, '/api/v3/movie', rk))
    keep_movie = {m['id'] for m in movies if 1 in m.get('tags', [])}
    for m in movies:
        mf = m.get('movieFile')
        if m.get('hasFile') and mf and mf.get('path'):
            files.add(host_path(mf['path']))

    sk = api_key('sonarr')
    series = json.loads(curl('sonarr', 8989, '/api/v3/series', sk))
    keep_series = {s['id'] for s in series if 1 in s.get('tags', [])}
    for s in series:
        for ef in json.loads(curl('sonarr', 8989,
                                  f"/api/v3/episodefile?seriesId={s['id']}", sk)):
            if ef.get('path'):
                files.add(host_path(ef['path']))

    if not files:
        die("Radarr and Sonarr both report zero files on disk — refusing to "
            "treat that as 'everything is stale'")

    # import history maps a torrent hash to the media it became
    for app, port, key, idkey, keepset in (
            ('radarr', 7878, rk, 'movieId', keep_movie),
            ('sonarr', 8989, sk, 'seriesId', keep_series)):
        recs = json.loads(curl(app, port,
                               '/api/v3/history?page=1&pageSize=1000&eventType=3',
                               key))['records']
        for r in recs:
            h = (r.get('downloadId') or '').lower()
            if not h:
                continue
            owner.setdefault(h, {'app': app, 'id': r.get(idkey)})
            if r.get(idkey) in keepset:
                keep_hashes.add(h)
    return files, owner, keep_hashes


# ---------------------------------------------------------------- classify

def classify(torrents, lib_idx, arr_files, owner):
    out = []
    for t in torrents:
        h = t['hash'].lower()
        files = json.loads(qbt(f"/torrents/files?hash={h}") or '[]')
        payload = [f for f in files
                   if f['size'] >= MIN_PAYLOAD
                   and os.path.splitext(f['name'])[1].lower() in MEDIA_EXT]

        # size is the join key; a size hit means a library twin exists. A false
        # hit keeps a stale torrent seeding (harmless); only a false *miss*
        # could delete live data, so matching is deliberately generous.
        matched = [f for f in payload if lib_idx.get(f['size'])]
        imported = h in owner

        # One match is enough to call it live. Releases routinely bundle
        # featurettes and extras that importExtraFiles=False means the arrs
        # never import, so "1 of 7 matched" is a perfectly healthy movie.
        # Requiring a full match would flag most of the library as partial.
        if t['progress'] < 1:
            bucket = 'incomplete'
        elif not payload:
            bucket = 'no_payload'
        elif matched:
            bucket = 'live'
        elif imported:
            bucket = 'stale'
        else:
            bucket = 'unmanaged'

        out.append({'hash': h, 'name': t['name'], 'category': t.get('category', ''),
                    'size': t['size'], 'state': t['state'], 'ratio': t['ratio'],
                    'bucket': bucket, 'imported': imported,
                    'payload': len(payload), 'matched': len(matched)})
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--apply', action='store_true',
                    help='remove stale torrents and their data (default: report only)')
    ap.add_argument('--include-unmanaged', action='store_true',
                    help='also act on torrents the arrs never imported (manual downloads)')
    ap.add_argument('--force', action='store_true',
                    help=f'allow removing more than {MAX_REMOVALS} torrents at once')
    ap.add_argument('--json', action='store_true', help='emit JSON instead of a table')
    ap.add_argument('--report-dir', metavar='DIR',
                    help='where to write the run report (default: reports/)')
    ap.add_argument('--no-report', action='store_true',
                    help='do not write a report file')
    args = ap.parse_args()

    preflight()
    qbt_auth()
    torrents = json.loads(qbt('/torrents/info') or '[]')
    if not torrents:
        die('qBittorrent reports no torrents — aborting')

    lib_idx = library_sizes()
    arr_files, owner, keep_hashes = arr_state()
    rows = classify(torrents, lib_idx, arr_files, owner)

    targets = [r for r in rows if r['bucket'] == 'stale']
    if args.include_unmanaged:
        targets += [r for r in rows if r['bucket'] == 'unmanaged']

    out = []

    def say(line=''):
        out.append(line)

    counts = collections.Counter(r['bucket'] for r in rows)
    say(f"seed-reconcile  {datetime.datetime.now().isoformat(timespec='seconds')}"
        f"{'  (--apply)' if args.apply else '  (report only)'}")
    say(f"share: {disk_free()}")
    say()
    say(f"{len(torrents)} torrents, {sum(r['size'] for r in rows)/G:.1f} GiB")
    say()
    for b in ('live', 'stale', 'unmanaged', 'incomplete', 'no_payload'):
        if counts[b]:
            sz = sum(r['size'] for r in rows if r['bucket'] == b) / G
            say(f"  {b:<11} {counts[b]:>4}  {sz:>8.1f} GiB")
    for b, title in (('stale', 'STALE — no twin under Movies/ or Shows/'),
                     ('unmanaged', 'UNMANAGED — never imported by an arr'),
                     ('no_payload', 'NO PAYLOAD — nothing matching a media file')):
        sel = sorted((r for r in rows if r['bucket'] == b), key=lambda r: -r['size'])
        if not sel:
            continue
        say()
        say(title)
        for r in sel:
            tag = ' [keep]' if r['hash'] in keep_hashes else ''
            say(f"  {r['size']/G:>7.2f} GiB  ratio={r['ratio']:>5.2f}  "
                f"{r['matched']}/{r['payload']} matched{tag}  {r['name'][:62]}")

    reclaim = sum(t['size'] for t in targets) / G
    removed = False
    if targets and args.apply:
        if len(targets) > MAX_REMOVALS and not args.force:
            die(f"{len(targets)} removals exceeds the {MAX_REMOVALS} circuit breaker. "
                f"That usually means a bad mount or an arr with an empty library. "
                f"Inspect the list first, then pass --force if it is genuinely correct.")
        qbt('/torrents/delete', post=[('hashes', '|'.join(t['hash'] for t in targets)),
                                      ('deleteFiles', 'true')])
        removed = True

    say()
    if not targets:
        say('nothing to remove.')
    elif removed:
        say(f"removed {len(targets)} torrent(s) with data, {reclaim:.2f} GiB.")
        say(f"share after: {disk_free()}")
    else:
        say(f"{len(targets)} torrent(s), {reclaim:.2f} GiB — re-run with --apply to remove.")

    text = '\n'.join(out)
    if args.json:
        print(json.dumps({'generated': datetime.datetime.now().isoformat(timespec='seconds'),
                          'torrents': rows,
                          'targets': [t['hash'] for t in targets],
                          'reclaim_bytes': sum(t['size'] for t in targets),
                          'removed': removed}, indent=1))
    else:
        print(text)

    if not args.no_report:
        d = args.report_dir or os.path.join(REPO, 'reports')
        os.makedirs(d, exist_ok=True)
        stamp = datetime.datetime.now().strftime('%Y-%m-%d_%H%M')
        path = os.path.join(d, f'seed-reconcile-{stamp}.txt')
        with open(path, 'w') as fh:
            fh.write(text + '\n')
        if not args.json:
            print(f"\nreport written to {os.path.relpath(path, REPO)}")


if __name__ == '__main__':
    main()
