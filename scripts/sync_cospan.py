#!/usr/bin/env python3
"""Sync unmodified upstream keli-wen/cospan runtime into opena2a/vendor/cospan."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


DEFAULT_REPO = 'https://github.com/keli-wen/cospan.git'
DEFAULT_REF = '2b8b89c1936b8d6de2151f8af025abaa60847253'
INCLUDE_TOP = ('bin', 'src', 'package.json', 'LICENSE')
REPO_ROOT = Path(__file__).resolve().parents[1]
VENDOR_DIR = REPO_ROOT / 'opena2a' / 'vendor' / 'cospan'
LICENSE_DST = REPO_ROOT / 'LICENSE.cospan'
PIN_PATH = REPO_ROOT / 'opena2a' / 'subagent' / 'UPSTREAM_PIN.json'


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run(argv: list[str], *, cwd: Path | None = None) -> str:
    proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f'Command failed ({proc.returncode}): {argv}\n{proc.stderr.strip()}')
    return proc.stdout.strip()


def _checkout_upstream(repo: str, ref: str, dest: Path) -> str:
    source = Path(repo)
    if source.is_dir():
        _run(['git', 'clone', '--no-hardlinks', str(source), str(dest)])
        _run(['git', 'checkout', '--detach', ref], cwd=dest)
    else:
        _run(['git', 'init', '-q'], cwd=dest)
        _run(['git', 'remote', 'add', 'origin', repo], cwd=dest)
        _run(['git', 'fetch', '--depth', '1', 'origin', ref], cwd=dest)
        _run(['git', 'checkout', '--detach', 'FETCH_HEAD'], cwd=dest)
    return _run(['git', 'rev-parse', 'HEAD'], cwd=dest)


def _validate_upstream(src_root: Path) -> tuple[dict, list[Path]]:
    pkg_path = src_root / 'package.json'
    lic_path = src_root / 'LICENSE'
    if not pkg_path.is_file() or not lic_path.is_file():
        raise RuntimeError('Upstream checkout is missing package.json or LICENSE.')
    pkg = json.loads(pkg_path.read_text(encoding='utf-8'))
    deps = pkg.get('dependencies') or {}
    if deps:
        raise RuntimeError(f'Upstream package.json added runtime dependencies: {sorted(deps)}')
    license_text = lic_path.read_text(encoding='utf-8')
    if 'MIT License' not in license_text:
        raise RuntimeError('Upstream LICENSE is no longer MIT License; human review required.')

    collected: list[Path] = []
    for entry in INCLUDE_TOP:
        target = src_root / entry
        if not target.exists():
            raise RuntimeError(f'Expected upstream path missing: {entry}')
        if target.is_file():
            collected.append(target)
        else:
            for item in sorted(target.rglob('*')):
                if item.is_file():
                    rel = item.relative_to(src_root)
                    if 'tests' in rel.parts or '__pycache__' in rel.parts:
                        raise RuntimeError(f'Disallowed path segment in vendor set: {rel}')
                    collected.append(item)
    return pkg, collected


def sync(*, repo: str = DEFAULT_REPO, ref: str = DEFAULT_REF, check_only: bool = False) -> dict:
    with tempfile.TemporaryDirectory(prefix='opena2a-sync-cospan-') as tmp:
        checkout = Path(tmp) / 'upstream'
        checkout.mkdir()
        commit = _checkout_upstream(repo, ref, checkout)
        pkg, files = _validate_upstream(checkout)

        manifest = {
            'upstream_repo': repo if not Path(repo).is_dir() else DEFAULT_REPO,
            'ref': ref,
            'commit': commit,
            'version': str(pkg.get('version') or ''),
            'license': str(pkg.get('license') or 'MIT'),
            'engines_node': str((pkg.get('engines') or {}).get('node') or '>=20.6'),
            'file_count': len(files),
            'files': {
                p.relative_to(checkout).as_posix(): _sha256(p)
                for p in sorted(files, key=lambda item: item.relative_to(checkout).as_posix())
            },
        }

        if check_only:
            return manifest

        if VENDOR_DIR.exists():
            shutil.rmtree(VENDOR_DIR)
        VENDOR_DIR.mkdir(parents=True, exist_ok=True)
        for src_file in files:
            rel = src_file.relative_to(checkout)
            dst_file = VENDOR_DIR / rel
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src_file, dst_file)

        shutil.copyfile(checkout / 'LICENSE', LICENSE_DST)
        PIN_PATH.parent.mkdir(parents=True, exist_ok=True)
        PIN_PATH.write_text(json.dumps(manifest, indent=2, sort_keys=False) + '\n', encoding='utf-8')
        return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Sync unmodified keli-wen/cospan into opena2a/vendor/cospan.')
    parser.add_argument('--repo', default=DEFAULT_REPO, help='Upstream git URL or local checkout path')
    parser.add_argument('--ref', default=DEFAULT_REF, help='Upstream tag, branch, or commit SHA')
    parser.add_argument('--check-only', action='store_true', help='Validate upstream without modifying workspace')
    args = parser.parse_args(argv)
    manifest = sync(repo=args.repo, ref=args.ref, check_only=args.check_only)
    print(json.dumps({
        'commit': manifest['commit'],
        'version': manifest['version'],
        'license': manifest['license'],
        'engines_node': manifest['engines_node'],
        'file_count': manifest['file_count'],
        'check_only': args.check_only,
    }, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
