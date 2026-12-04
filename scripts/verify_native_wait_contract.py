#!/usr/bin/env python3
"""Compare the three committed fixtures using existing local Git checkouts.

Offline by default: caller supplies reviewed clones with fetched refs.
No credentials, network, checkout changes or runtime dependencies.
"""
import argparse
import hashlib
from pathlib import Path
import subprocess

PATHS = {
    'gway-agent-ops': 'tests/fixtures/native_wait_contract.json',
    'gway-remote': 'android/app/src/test/resources/native_wait_contract.json',
    'gway-lcd-sound': 'tests/fixtures/native_wait_contract.json',
}


def verify(root, ref='origin/main'):
    hashes = {}
    for repo, path in PATHS.items():
        data = subprocess.run(['git', '-C', str(root / repo), 'show', f'{ref}:{path}'],
                              check=True, capture_output=True, timeout=15).stdout
        hashes[repo] = hashlib.sha256(data).hexdigest()
    if len(set(hashes.values())) != 1:
        raise ValueError(f'native wait fixture divergence: {hashes}')
    return hashes


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--ref', default='origin/main')
    args = parser.parse_args()
    for name, digest in verify(args.root, args.ref).items():
        print(name, digest)
