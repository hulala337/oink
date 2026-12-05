#!/usr/bin/env python3
"""Generate or rotate the fork's Windows Ed25519 update-feed signing keypair.

The private PEM is written ONLY to an external path outside the repository
(never printed to stdout/stderr and never stored inside the git tree).
The derived 32-byte raw Ed25519 public key (base64) and fork feed origins are
written to packaging/update-trust.json.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / 'packaging/update-trust.json'
DER_PREFIX = bytes.fromhex('302a300506032b6570032100')


def resolve_openssl() -> str:
    found = shutil.which('openssl')
    if found:
        return found
    git_openssl = Path(os.environ.get('ProgramFiles', r'C:\Program Files')) / 'Git/usr/bin/openssl.exe'
    if git_openssl.is_file():
        return str(git_openssl)
    raise RuntimeError('OpenSSL 3.x is required on PATH or in Git/usr/bin')


def run_openssl(openssl: str, args: list[str], stdin: bytes | None = None) -> bytes:
    version = subprocess.run([openssl, 'version'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True)
    if not version.stdout.startswith(b'OpenSSL 3.'):
        raise RuntimeError('OpenSSL 3.x is required')
    result = subprocess.run([openssl, *args], input=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if result.returncode != 0:
        raise RuntimeError('OpenSSL command failed')
    return result.stdout


def restrict_windows_acl(directory: Path) -> None:
    if os.name != 'nt':
        os.chmod(directory, 0o700)
        return
    user = os.environ.get('USERNAME')
    if user:
        subprocess.run(
            ['icacls.exe', str(directory), '/inheritance:r', '/grant:r', f'{user}:(OI)(CI)F'],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repository', default='hulala337/oink', help='Fork owner/repo slug')
    parser.add_argument('--private-key-out', type=Path, required=True,
                        help='External file path outside the repository to store or reuse the private PEM')
    parser.add_argument('--force-rotate', action='store_true',
                        help='Overwrite an existing private key file with a newly generated key')
    args = parser.parse_args()

    out = args.private_key_out.resolve()
    if out.is_relative_to(ROOT):
        parser.error('--private-key-out must be outside the git repository')

    openssl = resolve_openssl()
    out.parent.mkdir(parents=True, exist_ok=True)
    restrict_windows_acl(out.parent)

    if out.is_file() and not args.force_rotate:
        private_pem = out.read_bytes()
    else:
        private_pem = run_openssl(openssl, ['genpkey', '-algorithm', 'ED25519'])
        out.write_bytes(private_pem)
        if os.name != 'nt':
            os.chmod(out, 0o600)

    pub_der = run_openssl(openssl, ['pkey', '-pubout', '-outform', 'DER'], stdin=private_pem)
    if not pub_der.startswith(DER_PREFIX) or len(pub_der) != len(DER_PREFIX) + 32:
        raise RuntimeError('Unexpected Ed25519 SubjectPublicKeyInfo DER output')
    public_b64 = base64.b64encode(pub_der[len(DER_PREFIX):]).decode('ascii')

    owner, repo = args.repository.split('/', 1)
    trust = json.loads(CONFIG.read_text(encoding='utf-8'))
    trust['repository'] = args.repository
    trust['sources'] = [
        f'https://raw.githubusercontent.com/{args.repository}/update-feed-state/site',
        f'https://{owner.lower()}.github.io/{repo}',
    ]
    for slot in trust['windows']:
        if slot['epoch'] == 'win-2026-01':
            slot['public_key'] = public_b64
            slot['authenticode_spki_sha256'] = []
            slot['enabled'] = True
    CONFIG.write_text(json.dumps(trust, indent=2) + '\n', encoding='utf-8', newline='\n')
    print(f'Configured fork trust for {args.repository}')
    print(f'Public key (win-2026-01): {public_b64}')
    print(f'Private PEM saved outside repo at: {out}')


if __name__ == '__main__':
    main()
