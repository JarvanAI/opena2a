#!/usr/bin/env python3
"""Scan git-tracked or staged files for secrets, emails, and private markers."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys

AA_KEY_RE = re.compile(r'(?<![A-Za-z0-9_])aa_[A-Za-z0-9]{32}(?![A-Za-z0-9_])')
OPENAI_KEY_RE = re.compile(r'(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])')
GITHUB_TOKEN_RE = re.compile(r'(?<![A-Za-z0-9_])ghp_[A-Za-z0-9]{36}(?![A-Za-z0-9_])')
EMAIL_RE = re.compile(
    r'(?<![A-Za-z0-9.%+-])[A-Za-z0-9][A-Za-z0-9._%+-]*@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?![A-Za-z0-9-])'
)

ALLOWLISTED_EMAILS = frozenset({'noreply@anthropic.com'})
ALLOWLISTED_EMAIL_DOMAINS = ('@users.noreply.github.com', '@example.com')


def _is_allowlisted_email(addr: str) -> bool:
    lower = addr.lower()
    if lower in ALLOWLISTED_EMAILS:
        return True
    return any(lower.endswith(suffix) for suffix in ALLOWLISTED_EMAIL_DOMAINS)


def _is_git_ssh_address(line: str, match: re.Match[str]) -> bool:
    if not match.group(0).lower().startswith('git@'):
        return False
    if line[match.end():match.end() + 1] == ':':
        return True
    prefix_start = max(0, match.start() - 6)
    return line[prefix_start:match.start()].lower() == 'ssh://'


def scan_text(text: str, markers: list[str]) -> list[tuple[int, str]]:
    """Return (line_number, kind) findings without ever returning matched text."""
    norm_markers = [m.strip().lower() for m in markers if m and m.strip()]
    findings: list[tuple[int, str]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        if AA_KEY_RE.search(line):
            findings.append((line_no, 'aa-key'))
        if OPENAI_KEY_RE.search(line):
            findings.append((line_no, 'openai-key'))
        if GITHUB_TOKEN_RE.search(line):
            findings.append((line_no, 'github-token'))
        for match in EMAIL_RE.finditer(line):
            if _is_git_ssh_address(line, match):
                continue
            if not _is_allowlisted_email(match.group(0)):
                findings.append((line_no, 'email'))
                break
        if norm_markers:
            lower_line = line.lower()
            if any(marker in lower_line for marker in norm_markers):
                findings.append((line_no, 'private-marker'))
    return findings


def _config_dir() -> Path:
    override = os.environ.get('OPENA2A_CONFIG_DIR')
    if override:
        return Path(override)
    return Path.home() / '.config' / 'opena2a'


def _load_markers() -> list[str]:
    marker_file = _config_dir() / 'private-markers.txt'
    if not marker_file.is_file():
        return []
    markers: list[str] = []
    for raw in marker_file.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        markers.append(line)
    return markers


def _git_paths(args: list[str]) -> list[str]:
    res = subprocess.run(
        ['git', *args],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return [p.decode('utf-8', errors='surrogateescape') for p in res.stdout.split(b'\x00') if p]


def _read_staged(path: str) -> bytes | None:
    res = subprocess.run(
        ['git', 'show', f':{path}'],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if res.returncode != 0:
        return None
    return res.stdout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Scan repository files for private markers and secrets.')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--staged', action='store_true', help='Scan git staged contents')
    mode.add_argument('--all', action='store_true', help='Scan all git-tracked files')
    args = parser.parse_args(argv)

    markers = _load_markers()
    if args.staged:
        paths = _git_paths(['diff', '--cached', '--name-only', '--diff-filter=ACMR', '-z'])
    else:
        paths = _git_paths(['ls-files', '-z'])

    found = False
    for path in paths:
        if args.staged:
            data = _read_staged(path)
        else:
            file_path = Path(path)
            data = file_path.read_bytes() if file_path.is_file() else None
        if data is None or b'\x00' in data:
            continue
        text = data.decode('utf-8', errors='replace')
        for line_no, kind in scan_text(text, markers):
            print(f'{path}:{line_no} {kind}')
            found = True
    return 1 if found else 0


if __name__ == '__main__':
    raise SystemExit(main())
