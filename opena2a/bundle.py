"""Export and restore portable OpenA2A settings without host state or credentials."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
import stat
import sys
import tarfile
import zipfile
import zlib

from ._setup_files import atomic_private_file, backup_private, directory_template, json_bytes, load_json, write_private
from .paths import config_dir, data_dir
from .timeutil import format_utc


_CONFIG_FILES = frozenset({
    'aa-map.toml', 'accounts.toml', 'account-labels.toml', 'labels.toml', 'purchase-prices.toml',
    'rsi.toml', 'strategy-expectations.toml',
})
_EXCLUDED = frozenset({
    'auth.json', 'ao-bindings.json', 'ao-directory.json', 'daemon.toml', 'daemon-health.json',
    'private-markers.txt',
})
_MAX_FILE_BYTES = 1024 * 1024
_MANIFEST = 'manifest.json'
_SECRET = re.compile(r'(?<![\w-])(?:sk-|ghp_)[\w-]{4,}|\bBearer[ \t]+[\w.~+/=-]{4,}', re.IGNORECASE)
_UNSAFE_CHAR = re.compile(r'[\x00-\x1f\\<>:"|?*]')
_WINDOWS_DEVICES = re.compile(r'CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]', re.IGNORECASE)


class BundleError(Exception):
    """A structured bundle failure whose code contains no archive content."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)

    def as_dict(self):
        return {'error': {'code': self.code}}


def _allowed(name):
    parts = name.split('/')
    if any(part in ('', '.', '..') or part.endswith(('.', ' ')) or _UNSAFE_CHAR.search(part)
           or _WINDOWS_DEVICES.fullmatch(part.split('.')[0].rstrip(' ')) for part in parts):
        return False
    if name == _MANIFEST:
        return True
    leaf = parts[-1].lower()
    if leaf in _EXCLUDED or leaf.endswith(('.env', '.key', '.pem')) or '.sqlite' in leaf:
        return False
    return (
        len(parts) == 2 and parts[0] == 'config' and parts[1] in _CONFIG_FILES
        or len(parts) == 3 and parts[:2] == ['config', 'rules'] and parts[-1].endswith('.toml')
        or len(parts) == 4 and parts[:3] == ['data', 'strategy', 'decisions'] and parts[-1].endswith('.md')
    )


def _check_member(name, size, seen):
    if not _allowed(name):
        raise BundleError('archive_path_invalid')
    if name.casefold() in seen:
        raise BundleError('archive_path_duplicate')
    if not 0 <= size <= _MAX_FILE_BYTES:
        raise BundleError('file_too_large')
    seen.add(name.casefold())


def _roots(config_root, data_root):
    return (
        Path(config_root).absolute() if config_root is not None else config_dir().absolute(),
        Path(data_root).absolute() if data_root is not None else data_dir().absolute(),
    )


def _portable_sources(config, data):
    for name in sorted(_CONFIG_FILES):
        yield f'config/{name}', config / name
    rules = config / 'rules'
    if not rules.is_symlink():
        for path in sorted(rules.glob('*.toml')):
            yield f'config/rules/{path.name}', path
    decisions = data / 'strategy' / 'decisions'
    if not (decisions.parent.is_symlink() or decisions.is_symlink()):
        for path in sorted(decisions.glob('*.md')):
            yield f'data/strategy/decisions/{path.name}', path


def export_bundle(output_path, *, config_root=None, data_root=None):
    """Write an allowlisted bundle. BundleError exposes a stable, redacted code."""
    config, data = _roots(config_root, data_root)
    output = Path(output_path).absolute()
    files = {}
    seen = set()
    try:
        resolved_output = output.resolve()
        for name, path in _portable_sources(config, data):
            if not _allowed(name) or path.is_symlink() or not path.is_file():
                continue
            if resolved_output == path.resolve():
                raise BundleError('output_overlaps_source')
            with path.open('rb') as handle:
                content = handle.read(_MAX_FILE_BYTES + 1)
            _check_member(name, len(content), seen)
            if _SECRET.search(name) or _SECRET.search(content.decode('utf-8')):
                raise BundleError('secret_detected')
            files[name] = content

        manifest = {
            'schema_version': 1,
            'exported_at': format_utc(),
            'source_platform': sys.platform,
            'files': [{'path': name, 'sha256': sha256(content).hexdigest()} for name, content in files.items()],
        }
        manifest_data = json_bytes(manifest)
        _check_member(_MANIFEST, len(manifest_data), seen)
        entries = {_MANIFEST: manifest_data, **files}

        with atomic_private_file(output) as handle:
            if output.suffix.lower() == '.zip':
                with zipfile.ZipFile(handle, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
                    for name, content in entries.items():
                        info = zipfile.ZipInfo(name)
                        info.create_system = 3
                        info.external_attr = (stat.S_IFREG | 0o600) << 16
                        archive.writestr(info, content, compress_type=zipfile.ZIP_DEFLATED)
            else:
                with tarfile.open(fileobj=handle, mode='w:gz') as archive:
                    for name, content in entries.items():
                        info = tarfile.TarInfo(name)
                        info.size = len(content)
                        info.mode = 0o600
                        archive.addfile(info, BytesIO(content))
    except UnicodeError:
        raise BundleError('invalid_text') from None
    except OSError:
        raise BundleError('bundle_io_error') from None

    return {'mode': 'export', 'archive': str(output), 'manifest': manifest}


def _archive_contents(path):
    files = {}
    seen = set()
    try:
        with path.open('rb') as handle:
            if zipfile.is_zipfile(handle):
                with zipfile.ZipFile(handle) as archive:
                    for info in archive.infolist():
                        kind = stat.S_IFMT(info.external_attr >> 16)
                        if info.is_dir() or info.external_attr & 0x10 or kind not in (0, stat.S_IFREG):
                            raise BundleError('archive_file_type_invalid')
                        name = info.orig_filename
                        _check_member(name, info.file_size, seen)
                        files[name] = archive.read(info)
            else:
                handle.seek(0)
                with tarfile.open(fileobj=handle, mode='r:gz') as archive:
                    for info in archive:
                        if info.type not in (tarfile.REGTYPE, tarfile.AREGTYPE):
                            raise BundleError('archive_file_type_invalid')
                        _check_member(info.name, info.size, seen)
                        with archive.extractfile(info) as member:
                            files[info.name] = member.read()
    except (OSError, ValueError, EOFError, tarfile.TarError, zipfile.BadZipFile, RuntimeError, NotImplementedError, zlib.error):
        raise BundleError('archive_unreadable') from None

    return files


def _manifest(files):
    try:
        manifest = load_json(files.pop(_MANIFEST))
        if (not isinstance(manifest, dict)
                or set(manifest) != {'schema_version', 'exported_at', 'source_platform', 'files'}
                or type(manifest.get('schema_version')) is not int
                or manifest['schema_version'] != 1
                or not isinstance(manifest.get('exported_at'), str) or not manifest['exported_at']
                or not isinstance(manifest.get('source_platform'), str) or not manifest['source_platform']
                or not isinstance(manifest.get('files'), list)):
            raise ValueError
        hashes = {}
        for row in manifest['files']:
            if not isinstance(row, dict) or set(row) != {'path', 'sha256'}:
                raise ValueError
            name, digest = row['path'], row['sha256']
            if (not isinstance(name, str) or name in hashes or not isinstance(digest, str)
                    or re.fullmatch('[0-9a-f]{64}', digest) is None):
                raise ValueError
            hashes[name] = digest
        if hashes.keys() != files.keys():
            raise ValueError
    except (KeyError, ValueError, RecursionError):
        raise BundleError('manifest_invalid') from None

    if any(sha256(files[name]).hexdigest() != digest for name, digest in hashes.items()):
        raise BundleError('digest_mismatch')
    return manifest


def _destination(root, relative):
    parts = Path(relative).parts
    target = root
    for part in parts[:-1]:
        target = target / part
        if target.is_symlink() or target.exists() and not target.is_dir():
            raise BundleError('target_path_invalid')
    target = target / parts[-1]
    if target.is_symlink() or target.exists() and not target.is_file():
        raise BundleError('target_path_invalid')
    if root.exists() and not root.is_dir():
        raise BundleError('target_path_invalid')
    return target


def import_bundle(archive_path, *, config_root=None, data_root=None, apply=False, overwrite=False):
    """Validate the whole archive and report or apply its changes."""
    files = _archive_contents(Path(archive_path))
    manifest = _manifest(files)
    config, data = _roots(config_root, data_root)
    changes = {}
    skipped = []
    for name, content in files.items():
        base, relative = name.split('/', 1)
        target = _destination(config if base == 'config' else data, relative)
        exists = target.is_file()
        if exists and not overwrite:
            skipped.append(str(target))
        else:
            changes[target] = (exists, content)
    directory = _destination(config, 'ao-directory.json')
    if not directory.exists():
        changes[directory] = (False, directory_template(data))

    backups = []
    if apply:
        try:
            for target, (exists, content) in changes.items():
                if exists:
                    backups.append(str(backup_private(target, target.read_bytes())))
                write_private(target, content, replace=exists)
        except OSError:
            raise BundleError('bundle_io_error') from None

    return {'mode': 'apply' if apply else 'dry-run', 'manifest': manifest,
            'would_write': [str(path) for path in changes], 'skipped_existing': skipped, 'applied': apply,
            'backups': backups}
