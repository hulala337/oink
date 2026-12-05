#!/usr/bin/env python3
"""Manage the fork's signed Windows update-feed-state branch (init, publish, renew).

Uses the exact same OpenSSL 3 Ed25519 envelope, v1 manifest, and v2 catalog
verifiers as build-support/update/{feed,feed_v2,rules}.py so that installed
Oink clients on Windows Server 2019 / Windows 10 / 11 can check, download,
verify, and install updates directly from this fork.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'build-support'), str(ROOT / 'build-support/update')]

import feed  # noqa: E402
import feed_v2  # noqa: E402
import rules as rule_compiler  # noqa: E402

EPOCH_ID = 'win-2026-01'


def ensure_openssl_on_path() -> None:
    if os.name == 'nt':
        git_usr = Path(os.environ.get('ProgramFiles', r'C:\Program Files')) / 'Git/usr/bin'
        if (git_usr / 'openssl.exe').is_file():
            os.environ['PATH'] = str(git_usr) + os.pathsep + os.environ.get('PATH', '')


def minimum_updater_schema(version: str) -> int:
    core = version.split('-', 1)[0]
    major, minor, patch = (int(x) for x in core.split('.'))
    return 1 if (major, minor, patch) <= (0, 2, 2) else 2


def load_notes(notes_path: Path, version: str) -> tuple[str, dict[str, str]]:
    if notes_path.is_file():
        raw = json.loads(notes_path.read_text(encoding='utf-8'))
        severity = raw.get('severity', 'normal')
        notes = raw.get('notes', {})
        if severity in ('normal', 'critical'):
            try:
                return severity, feed.validate_notes(notes)
            except ValueError:
                pass
    fallback = {
        'en': f'Oink {version} (Windows Server 2019 compatible fork build).',
        'zh-Hans': f'Oink {version}（支持 Windows Server 2019 的同步构建版本）。',
    }
    return 'normal', feed.validate_notes(fallback)


def empty_state(state: Path, config: dict) -> None:
    epoch = next(e for e in config['windows'] if e['epoch'] == EPOCH_ID)
    reg = {
        'schema': 1,
        'revision': 0,
        'platforms': {
            'mac': {'enabled': False, 'revision': 0, 'files': {}},
            'windows': {'enabled': True, 'revision': 0, 'files': {}},
        },
        'feeds': {
            EPOCH_ID: {
                c: {'records': [], 'v2_records': [], 'last_allocated': 0, 'manifest_sha256': None}
                for c in epoch['channels']
            }
        },
        'v2': {},
    }
    (state / 'records').mkdir(parents=True, exist_ok=True)
    (state / 'site').mkdir(parents=True, exist_ok=True)
    feed.write(state / '.gitattributes', b'* -text\n')
    feed.write(state / 'site/.nojekyll', b'')
    feed.write(
        state / 'site/index.html',
        b'<!doctype html><meta charset="utf-8"><title>Oink Fork Update Feed</title>'
        b'<p>Signed Windows update metadata for this Oink fork.</p>\n',
    )
    feed.write(state / 'registry.json', reg)


def allocate_and_sign_all(
    state: Path,
    config: dict,
    now: int,
    release_build: int | None = None,
    local_packages: dict[str, bytes] | None = None,
) -> bool:
    compiled_rules = rule_compiler.load()
    epoch = next(e for e in config['windows'] if e['epoch'] == EPOCH_ID)

    if local_packages is not None:
        orig_download = feed.download
        ctx = patch.object(
            feed,
            'download',
            side_effect=lambda url, *a, **kw: local_packages[url] if url in local_packages else orig_download(url, *a, **kw),
        )
    else:
        from contextlib import nullcontext
        ctx = nullcontext()

    with ctx:
        feed.allocate(state, config, now, allow_catalog_change=release_build is not None)
        v1_plans = feed.read(state / 'pending-renewal.json')['plans']
        if v1_plans:
            feed.sign_plans(state, config)

        v2_plans = feed_v2.allocate(state, 'windows', config, compiled_rules, now, release_build=release_build)
        if v2_plans:
            feed_v2.sign_plans(state, 'windows', config)

    for temp_file in ('pending-renewal.json', 'pending-v2-windows.json'):
        (state / temp_file).unlink(missing_ok=True)

    changed = bool(v1_plans or v2_plans)
    reg = feed.registry(state)
    win_files = {}
    win_root = state / 'site/windows'
    if win_root.exists():
        for p in sorted(win_root.rglob('*')):
            if p.is_file():
                rel = 'windows/' + p.relative_to(win_root).as_posix()
                win_files[rel] = feed.digest(p.read_bytes())

    if changed or reg['platforms']['windows'].get('files') != win_files:
        reg['revision'] = reg.get('revision', 0) + 1
        reg['platforms']['windows'] = {
            'enabled': True,
            'revision': reg['platforms']['windows'].get('revision', 0) + 1,
            'files': win_files,
        }
        feed.write(state / 'registry.json', reg)
        feed.write(state / 'site/heartbeat.json', {'checked_at': feed.iso(now), 'revision': reg['revision']})
        changed = True

    feed_v2.verify_snapshot(state, 'windows', config, at=now)
    for channel in epoch['channels']:
        v1_raw = (state / 'site' / feed.relative(EPOCH_ID, channel)).read_bytes()
        feed.manifest(v1_raw, epoch, channel, now=now)
    return changed


def cmd_init(state: Path) -> None:
    if (state / 'registry.json').exists():
        raise RuntimeError(f'{state}/registry.json already exists')
    config = feed.trust('windows')
    now = feed_v2.now()
    empty_state(state, config)
    allocate_and_sign_all(state, config, now, release_build=None)
    print(f'Initialized signed fork update feed state in {state}')


def cmd_publish(
    state: Path,
    package_dir: Path,
    tag: str,
    channel: str,
    notes_path: Path,
    run_id: int,
    offline_verify: bool = False,
) -> None:
    config = feed.trust('windows')
    epoch = next(e for e in config['windows'] if e['epoch'] == EPOCH_ID)
    if not (state / 'registry.json').exists():
        empty_state(state, config)

    record = feed.loads((package_dir / 'release.json').read_bytes().removeprefix(b'\xef\xbb\xbf'))
    feed.require(
        record['schema'] == 1
        and record['product'] == 'Oink'
        and record['architecture'] == 'x64'
        and record['updater_included'] is True
        and record['collector_included'] is True
        and len(record['artifacts']) == 1,
        'release_provenance',
    )
    asset = record['artifacts'][0]
    msi_path = package_dir / asset['name']
    msi_bytes = msi_path.read_bytes()
    feed.require(len(msi_bytes) == asset['size'] and feed.digest(msi_bytes) == asset['sha256'], 'asset_digest')
    feed.require(bool(re.fullmatch(r'v[A-Za-z0-9_.-]+', tag)), 'invalid_tag')
    feed.require(channel in ('stable', 'beta'), 'invalid_channel')

    severity, notes = load_notes(notes_path, record['version'])
    pkg_url = f'https://github.com/{config["repository"]}/releases/download/{tag}/{asset["name"]}'
    pkg_sig = feed.sign(msi_bytes, EPOCH_ID, epoch['public_key'])
    feed.verify(msi_bytes, pkg_sig, epoch['public_key'])

    release_entry = {
        'build': int(record['build']),
        'version': record['version'],
        'tag': tag,
        'channel': channel,
        'sourceTreeSha256': record['source_tree_sha256'],
        'architecture': 'x64',
        'minimumWindowsBuild': int(record['minimumWindowsBuild']),
        'protocolBaseline': 1,
        'minimumUpdaterSchema': minimum_updater_schema(record['version']),
        'severity': severity,
        'notes': notes,
        'package': {
            'url': pkg_url,
            'length': len(msi_bytes),
            'sha256': feed.digest(msi_bytes),
            'keyId': EPOCH_ID,
            'ed25519': pkg_sig,
        },
    }
    wrapped = {
        'schema': 1,
        'approved': True,
        'published': True,
        'source_tree_sha256': record['source_tree_sha256'],
        'workflow_run_id': max(1, run_id),
        'signing_policy': 'manifest-ed25519',
        'release': release_entry,
    }
    raw_wrapped = feed.encode(wrapped)
    record_hash = feed.digest(raw_wrapped)

    reg = feed.registry(state)
    build_num = release_entry['build']
    existing_site_record = state / 'site/windows/releases' / str(build_num) / 'release.json'
    local_map = {pkg_url: msi_bytes} if offline_verify else None

    if existing_site_record.exists():
        print(f'Build {build_num} is already registered in feed state; checking renewal.')
        allocate_and_sign_all(state, config, feed_v2.now(), release_build=None, local_packages=local_map)
        return

    feed.write(state / 'records' / f'{record_hash}.json', raw_wrapped)
    feed.write(existing_site_record, raw_wrapped)

    for slot_channel in epoch['channels']:
        if slot_channel == 'stable' and channel == 'beta':
            continue
        slot = reg['feeds'][EPOCH_ID][slot_channel]
        key = 'v2_records' if channel == 'beta' else 'records'
        hashes = slot.setdefault(key, [])
        builds = [feed.read(state / 'records' / f'{h}.json')['release']['build'] for h in hashes]
        if builds and build_num <= max(builds):
            raise RuntimeError(f'Build {build_num} must be strictly higher than existing max build {max(builds)}')
        if len(hashes) >= feed_v2.MAX_RELEASES:
            hashes[:] = hashes[-(feed_v2.MAX_RELEASES - 1):]
        hashes.append(record_hash)

    releases_dir = state / 'site/windows/releases'
    build_dirs = sorted(
        (int(p.name), p) for p in releases_dir.iterdir() if p.is_dir() and p.name.isdigit()
    )
    while len(build_dirs) > feed_v2.MAX_RELEASES:
        _, oldest = build_dirs.pop(0)
        for child in oldest.rglob('*'):
            if child.is_file():
                child.unlink()
        oldest.rmdir()

    feed.write(state / 'registry.json', reg)
    now = feed_v2.now()
    allocate_and_sign_all(state, config, now, release_build=build_num, local_packages=local_map)
    print(f'Published {record["version"]} (build {build_num}) to signed fork update feed.')


def cmd_renew(state: Path, offline_verify: bool = False) -> None:
    if not (state / 'registry.json').exists():
        raise RuntimeError(f'{state}/registry.json missing; run init first')
    config = feed.trust('windows')
    if offline_verify:
        # Offline self-check: read already-verified records without HTTP download.
        orig_catalog = feed.catalog
        def offline_catalog(st, slot, cfg, ep, ch):
            out = []
            for h in slot['records']:
                rec = feed.read(st / 'records' / f'{h}.json')
                out.append(rec['release'])
            return out
        with patch.object(feed, 'catalog', side_effect=offline_catalog):
            changed = allocate_and_sign_all(state, config, feed_v2.now(), release_build=None, local_packages={})
    else:
        changed = allocate_and_sign_all(state, config, feed_v2.now(), release_build=None, local_packages=None)
    if changed:
        print('Renewed signed fork Windows v1 + v2 update manifests.')
    else:
        print('All fork Windows update manifests still have >21 days remaining; no renewal needed.')


def main() -> None:
    ensure_openssl_on_path()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)

    p_init = sub.add_parser('init', help='Initialize an empty signed update-feed-state directory')
    p_init.add_argument('--state', type=Path, required=True)

    p_pub = sub.add_parser('publish', help='Sign MSI and publish release into update-feed-state')
    p_pub.add_argument('--state', type=Path, required=True)
    p_pub.add_argument('--package-dir', type=Path, required=True, help='Directory containing release.json and *.msi')
    p_pub.add_argument('--tag', required=True, help='GitHub release tag, e.g. v0.3.7')
    p_pub.add_argument('--channel', choices=['stable', 'beta'], default='stable')
    p_pub.add_argument('--notes', type=Path, default=ROOT / '.github/update-notes.json')
    p_pub.add_argument('--run-id', type=int, default=1)
    p_pub.add_argument('--offline-verify', action='store_true',
                       help='Verify against local MSI bytes instead of fetching GitHub Release URL')

    p_renew = sub.add_parser('renew', help='Renew v1 and v2 Windows manifest signatures and expiry')
    p_renew.add_argument('--state', type=Path, required=True)
    p_renew.add_argument('--offline-verify', action='store_true')

    args = parser.parse_args()
    if args.command == 'init':
        cmd_init(args.state.resolve())
    elif args.command == 'publish':
        cmd_publish(
            args.state.resolve(),
            args.package_dir.resolve(),
            args.tag,
            args.channel,
            args.notes.resolve(),
            args.run_id,
            args.offline_verify,
        )
    elif args.command == 'renew':
        cmd_renew(args.state.resolve(), args.offline_verify)


if __name__ == '__main__':
    main()
