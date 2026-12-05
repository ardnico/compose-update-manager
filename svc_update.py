#!/usr/bin/env python3
"""Conservative Docker Compose image updater (Python 3.11+)."""
import argparse
import datetime as dt
import stat
import uuid
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import smtplib
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from email.message import EmailMessage
from typing import NamedTuple

VERSION = re.compile(r'^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([a-z0-9][a-z0-9._-]*))?$')
POLICIES = {'patch', 'minor', 'major', 'any', 'latest'}
COMPOSE_NAMES = ('compose.yaml', 'compose.yml', 'docker-compose.yaml', 'docker-compose.yml')
VARIABLE = re.compile(r'^[A-Z][A-Z0-9_]*$')
SAFE_NAME = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9_.-]*$')
IMAGE_ID = re.compile(r'sha256:[0-9a-f]{64}')
LOCAL_IMAGE = re.compile(r'(?:[a-z0-9.-]+:\d+/)?[a-z0-9][a-z0-9._/-]*(?::[\w][A-Za-z0-9_.-]{0,127})?', re.ASCII)

class UpdateError(RuntimeError):
    pass


class ImageVersion(NamedTuple):
    version: str
    ref: str
    id: str


def now():
    return dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')

def atom_write(path, data, mode=0o600, *, owner=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_name(path.name + '.tmp.' + str(os.getpid()))
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            out.write(data)
            out.flush()
            # Apply ownership first: chown can clear special mode bits.
            if owner is not None:
                info = os.fstat(out.fileno())
                if (info.st_uid, info.st_gid) != owner:
                    os.fchown(out.fileno(), *owner)
            # Explicit mode is not filtered by the process umask.
            os.fchmod(out.fileno(), mode)
            os.fsync(out.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)

def cmd(args, cwd=None, output=True, timeout=240, clean_keys=()):
    proc = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                          env={k: v for k, v in os.environ.items() if k not in {'COMPOSE_FILE', 'COMPOSE_PROJECT_NAME', 'COMPOSE_ENV_FILES', *clean_keys}})
    if proc.returncode:
        details = proc.stderr.strip() or proc.stdout.strip()
        if len(details) > 1800:
            details = f'{details[:1200]}\n...\n{details[-600:]}'
        raise UpdateError(f'Command failed ({proc.returncode}): {" ".join(args[:6])}\n{details}')
    return proc.stdout.strip() if output else ''

def parse_env(path):
    pairs = {}
    for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if '=' not in line:
            raise UpdateError(f'Invalid env line {path}:{number}')
        key, value = line.split('=', 1)
        if not VARIABLE.fullmatch(key.strip()) or not value.strip() or value.strip()[0] in "\"'":
            raise UpdateError(f'Unsupported env syntax at {path}:{number}; use KEY=plainvalue')
        if key in pairs:
            raise UpdateError(f'Duplicate key {key} in {path}')
        pairs[key] = value.strip()
    return pairs

def replace_env(path, key, value):
    metadata = path.stat()
    lines = path.read_text(encoding='utf-8').splitlines()
    count = 0
    for index, line in enumerate(lines):
        if re.match(r'^\s*' + re.escape(key) + r'\s*=', line):
            lines[index] = f'{key}={value}'
            count += 1
    if count != 1:
        raise UpdateError(f'Expected one {key} entry in {path}; found {count}')
    atom_write(path, '\n'.join(lines) + '\n', stat.S_IMODE(metadata.st_mode),
               owner=(metadata.st_uid, metadata.st_gid))

def parse_version(tag):
    """(major, minor, patch), exact flavor. Qualifiers are immutable flavors, not SemVer pre-releases."""
    match = VERSION.fullmatch(tag)
    if not match:
        raise UpdateError(f'Unsupported image tag {tag!r}; expected X.Y.Z or X.Y.Z-<flavor>')
    return tuple(map(int, match.group(1, 2, 3))), match.group(4) or ''


def select_compose_files(directory, svc):
    """Resolve explicit -f files or one standard Compose filename (never merge implicitly)."""
    selected = svc.get('compose_files')
    if selected is None:
        selected = [svc['compose_file']] if 'compose_file' in svc else [n for n in COMPOSE_NAMES if (directory / n).is_file()][:1]
    if not isinstance(selected, list) or not selected or any(not isinstance(item, str) for item in selected):
        raise UpdateError('Set compose_file or a nonempty compose_files list')
    if len(set(selected)) != len(selected):
        raise UpdateError('Duplicate Compose file configured')
    paths = []
    for relative in selected:
        rel = Path(relative)
        if rel.is_absolute() or '..' in rel.parts or not relative.endswith(('.yml', '.yaml')):
            raise UpdateError(f'Unsafe Compose path: {relative}')
        file = directory / rel
        if not file.is_file() or not file.resolve().is_relative_to(directory):
            raise UpdateError(f'Compose file not found under {directory}: {relative}')
        paths.append(file)
    return paths


def load_config(path):
    with path.open('rb') as fh:
        conf = tomllib.load(fh)
    root = Path(conf['global']['backup_root']).resolve()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    conf['_backup_root'] = root
    allowlist = conf['global'].get('allowed_bind_roots', [])
    if not isinstance(allowlist, list) or any(not isinstance(v, str) for v in allowlist):
        raise UpdateError('global.allowed_bind_roots must list existing absolute directories')
    conf['global']['allowed_bind_roots'] = normalize_bind_roots(allowlist)
    services = conf.get('services', {})
    if not services:
        raise UpdateError('No [services.*] configured')
    for name, svc in services.items():
        if not SAFE_NAME.fullmatch(name):
            raise UpdateError('Invalid service name')
        svc['_name'] = name
        svc['_dir'] = Path(svc['directory']).resolve()
        keep = svc.get('keep_previous_images')
        if keep is not None and (type(keep) is not int or keep < 0):
            raise UpdateError(f'{name}: keep_previous_images must be a nonnegative integer')
        retention_policy(svc)
        if type(svc.get('auto_recover', False)) is not bool:
            raise UpdateError(f'{name}: auto_recover must be a boolean')
        if not svc.get('enabled', False):
            continue
        if not svc['_dir'].is_dir():
            raise UpdateError(f'No directory: {svc["_dir"]}')
        for part in ('.env', 'versions.env'):
            if not (svc['_dir'] / part).is_file():
                raise UpdateError(f'Missing {part} for {name}')
        svc['_compose_files'] = select_compose_files(svc['_dir'], svc)
        policy = svc.get('policy', 'patch')
        if policy not in POLICIES:
            raise UpdateError(f'Invalid policy {policy!r}; expected one of {sorted(POLICIES)}')
        if policy in {'major', 'latest'} and svc.get('auto_update', False) and not svc.get('allow_breaking_auto_update', False):
            raise UpdateError(f'{name}: {policy} auto_update requires allow_breaking_auto_update = true')
        if not VARIABLE.fullmatch(svc['version_variable']):
            raise UpdateError('Invalid version variable')
        if not re.fullmatch(r'[a-z0-9][a-z0-9._/-]*', svc['image']):
            raise UpdateError('Unsupported image repository')
        if not SAFE_NAME.fullmatch(svc['compose_service']):
            raise UpdateError('Invalid compose_service')
        if 'local_build' in svc:
            build = svc['local_build']
            if not isinstance(build, dict) or not VARIABLE.fullmatch(str(build.get('base_argument', ''))):
                raise UpdateError(f'{name}: set local_build.base_argument to a Dockerfile ARG name')
            if type(build.get('exclusive_staging_namespace', False)) is not bool:
                raise UpdateError(f'{name}: local_build.exclusive_staging_namespace must be a boolean')
    return conf


def compose(svc, *args, version_file=None, extra_files=(), timeout=240):
    directory = svc['_dir']
    version_file = version_file or directory / 'versions.env'
    keys = set(parse_env(directory / '.env')) | set(parse_env(version_file))
    files = svc.get('_compose_files') or select_compose_files(directory, svc)
    flags = [arg for file in (*files, *extra_files) for arg in ('-f', str(file))]
    return cmd(['docker', 'compose', '--project-directory', str(directory), *flags,
                '--env-file', str(directory / '.env'), '--env-file', str(version_file), *args],
               cwd=directory, timeout=timeout, clean_keys=keys)


def compose_config(svc, version_file=None):
    return json.loads(compose(svc, 'config', '--format', 'json', version_file=version_file))


def current_version(svc):
    version = parse_env(svc['_dir'] / 'versions.env').get(svc['version_variable'], '')
    parse_version(version)
    return version

def hub_tags(image, max_pages=100):
    """List tags using Docker Registry HTTP API V2 (public Docker Hub images).

    Reject incomplete pagination rather than silently missing a patch version.
    """
    fields = image.split('/')
    if len(fields) == 1:
        ns, repo = 'library', fields[0]
    elif len(fields) == 2:
        ns, repo = fields
    else:
        raise UpdateError('Only Docker Hub namespace/repository images are supported')
    if not SAFE_NAME.fullmatch(ns) or not SAFE_NAME.fullmatch(repo):
        raise UpdateError('Invalid Docker Hub repository name')

    repository = f'{ns}/{repo}'
    auth_query = urllib.parse.urlencode({
        'service': 'registry.docker.io',
        'scope': f'repository:{repository}:pull',
    })
    auth_url = 'https://auth.docker.io/token?' + auth_query
    headers = {'User-Agent': 'compose-update-manager/0.3', 'Accept': 'application/json'}
    try:
        req = urllib.request.Request(auth_url, headers=headers)
        with urllib.request.urlopen(req, timeout=20) as res:
            token = json.load(res).get('token')
    except (urllib.error.HTTPError, urllib.error.URLError) as e:
        raise UpdateError(f'Docker Registry token request failed: {e}') from e
    if not token:
        raise UpdateError('Docker Registry token response did not include token')

    url = f'https://registry-1.docker.io/v2/{repository}/tags/list?n=1000'
    names = []
    visited = set()
    for _ in range(max_pages):
        if url in visited:
            raise UpdateError('Registry pagination loop detected')
        visited.add(url)
        req = urllib.request.Request(url, headers={
            **headers, 'Authorization': f'Bearer {token}',
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as res:
                obj = json.load(res)
                link = res.headers.get('Link', '')
        except (urllib.error.HTTPError, urllib.error.URLError) as e:
            raise UpdateError(f'Docker Registry tag listing failed: {e}') from e
        names.extend(obj.get('tags') or [])
        # Distribution API pagination uses the RFC 5988 Link header.
        match = re.search(r'<([^>]+)>\s*;\s*rel="?next"?', link, re.I)
        if not match:
            return names
        next_url = urllib.parse.urljoin(url, match.group(1))
        parsed = urllib.parse.urlparse(next_url)
        if (parsed.scheme, parsed.hostname, parsed.port) != ('https', 'registry-1.docker.io', None):
            raise UpdateError('Unexpected registry pagination URL')
        if parsed.path != f'/v2/{repository}/tags/list':
            raise UpdateError('Unexpected registry pagination path')
        url = next_url
    raise UpdateError('Registry tag listing is incomplete (page limit)')

def next_version(current, tags, policy='patch'):
    """Select version strictly within the same flavor. Never silently switch image variants."""
    if policy not in POLICIES:
        raise UpdateError(f'Unsupported update policy: {policy}')
    base, flavor = parse_version(current)
    eligible = []
    for tag in tags:
        try:
            version, candidate_flavor = parse_version(tag)
        except (UpdateError, TypeError):
            continue
        if candidate_flavor != flavor or version <= base:
            continue
        if policy == 'patch' and version[:2] != base[:2]:
            continue
        if policy == 'minor' and (version[0] != base[0] or version[1] <= base[1]):
            continue
        if policy == 'major' and version[0] <= base[0]:
            continue
        eligible.append((version, tag))
    if not eligible:
        return None
    if policy == 'minor':
        closest_minor = min(row[0][1] for row in eligible)
        eligible = [row for row in eligible if row[0][1] == closest_minor]
    if policy == 'major':
        closest_major = min(row[0][0] for row in eligible)
        eligible = [row for row in eligible if row[0][0] == closest_major]
    selector = max if policy == 'latest' else min
    return selector(eligible, key=lambda row: row[0])[1]


def next_patch(current, tags):
    """Backward-compatible helper for existing users/tests."""
    return next_version(current, tags, 'patch')


def discover(svc):
    return next_version(current_version(svc), hub_tags(svc['image']), svc.get('policy', 'patch'))

def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as file:
        for block in iter(lambda: file.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()

def under(path, root):
    """Whether path is root or a descendant of root (resolved paths)."""
    return path == root or root in path.parents


def ensure_plain_tree(source):
    """Refuse symlinks/special files; bind data must be a normal tree."""
    if source.is_symlink():
        raise UpdateError(f'Symlink bind source not supported: {source}')
    mode = source.lstat().st_mode
    if stat.S_ISREG(mode):
        return 'file'
    if not stat.S_ISDIR(mode):
        raise UpdateError(f'Special bind source not supported: {source}')
    for dirpath, dirs, files in os.walk(source, followlinks=False):
        for name in dirs + files:
            entry = Path(dirpath) / name
            st = entry.lstat().st_mode
            if not (stat.S_ISREG(st) or stat.S_ISDIR(st)):
                raise UpdateError(f'Symlink/special file in bind source: {entry}')
    return 'directory'


def normalize_bind_roots(roots):
    """Validate and normalize both TOML strings and internal Path objects."""
    normalized = []
    for value in roots:
        if not isinstance(value, (str, Path)):
            raise UpdateError('Invalid allowed_bind_roots entry')
        path = Path(value)
        if not path.is_absolute() or not path.is_dir():
            raise UpdateError(f'allowed_bind_roots must contain existing absolute directories: {path}')
        if any(p.is_symlink() for p in (path, *path.parents)):
            raise UpdateError(f'Unsafe allowed_bind_roots entry: {path}')
        resolved = path.resolve(strict=True)
        if resolved == Path('/'):
            raise UpdateError(f'Unsafe allowed_bind_roots entry: {path}')
        normalized.append(resolved)
    return normalized


def check_bind_source(source, backup_root, allowed_roots, writable):
    """Validated canonical host path, guarded against destructive restore."""
    if not source or not Path(source).is_absolute():
        raise UpdateError(f'Bind source must be an absolute existing path: {source!r}')
    raw = Path(source)
    if not raw.exists():
        raise UpdateError(f'Bind source does not exist: {source}')
    if any(p.is_symlink() for p in (raw, *raw.parents)):
        raise UpdateError(f'Symlink bind path component unsupported: {source}')
    resolved = raw.resolve(strict=True)
    if resolved == Path('/') or under(backup_root, resolved) or under(resolved, backup_root):
        raise UpdateError(f'Unsafe bind/backup overlap: {resolved}')
    if writable:
        allowed_roots = normalize_bind_roots(allowed_roots)
        if not allowed_roots:
            raise UpdateError('RW bind mount requires global.allowed_bind_roots allowlist')
        if not any(under(resolved, root) and resolved != root for root in allowed_roots):
            raise UpdateError(f'RW bind source is outside allowed_bind_roots: {resolved}')
        if os.path.ismount(resolved):
            raise UpdateError(f'RW bind source is a mount point: {resolved}')
    return resolved


def image_key(ref):
    repo, colon, tag = ref.rpartition(':')
    if not colon or '/' in tag:
        repo, tag = ref, 'latest'
    if repo.startswith(('docker.io/', 'index.docker.io/')):
        repo = repo.split('/', 1)[1]
    if '/' not in repo:
        repo = 'library/' + repo
    return f'{repo}:{tag}'


def target_image(svc, config, version):
    target = svc['compose_service']
    services = config['services']
    if target not in services:
        raise UpdateError(f'Target {target} missing in compose config')
    definition = services[target]
    ref = definition.get('image', '')
    build = definition.get('build')
    upstream = f'{svc["image"]}:{version}'
    if 'local_build' not in svc:
        if build:
            raise UpdateError('Set local_build to manage a target with build:')
        if ref != upstream:
            raise UpdateError('Target image does not match image:version in config')
        return ref

    if not LOCAL_IMAGE.fullmatch(ref) or not build:
        raise UpdateError('Local build requires Compose image: and build:')
    if ':' not in ref.rsplit('/', 1)[-1]:
        ref += ':latest'
    base_arg = svc['local_build']['base_argument']
    if build.get('args', {}).get(base_arg) != upstream:
        raise UpdateError(f'Compose build.args.{base_arg} must resolve to {upstream}')
    extra_contexts = build.get('additional_contexts', {})
    if build.get('tags') or any(context.startswith('service:') for context in extra_contexts.values()):
        raise UpdateError('Local build cannot tag extra images or build other Compose services')
    key = image_key(ref)
    repo = key.rsplit(':', 1)[0]
    if repo in {image_key(upstream).rsplit(':', 1)[0], 'library/svc-update-build', 'library/svc-update-history'}:
        raise UpdateError('Local output repository must differ from the base and updater repositories')
    if any(image_key(other['image']) == key for name, other in services.items()
           if name != target and other.get('image')):
        raise UpdateError('Local output image is shared with another Compose service')
    return ref


def inspect_stack(svc, config, backup_root=None, allowed_roots=()):
    """Inspect only target persistence. Refuse data shared with running sibling services."""
    target = svc['compose_service']
    services = config['services']
    target_image(svc, config, current_version(svc))
    volumes = config.get('volumes', {})
    named = set()
    binds = {}
    backup_root = backup_root or Path('/var/backups/svc-update').resolve()
    allowed_roots = normalize_bind_roots(allowed_roots)
    target_mounts = services[target].get('volumes', [])
    for mount in target_mounts:
        if not isinstance(mount, dict):
            raise UpdateError(f'Unsupported volume specification on {target}')
        source = mount.get('source')
        kind = mount.get('type')
        if kind == 'volume':
            if not source or source not in volumes:
                raise UpdateError(f'Undeclared/anonymous volume on {target}')
            if volumes[source].get('external'):
                raise UpdateError(f'External volume {source} is unsupported')
            named.add(source)
        elif kind == 'bind':
            writable = not mount.get('read_only', False)
            resolved = check_bind_source(source, backup_root, allowed_roots, writable)
            key = str(resolved)
            if key in binds:
                binds[key]['writable'] |= writable
            else:
                binds[key] = {'source': key, 'writable': writable}
        else:
            raise UpdateError(f'Unsupported mount type {kind!r} on {target}')

    sources = [Path(x) for x in binds]
    for i, one in enumerate(sources):
        for two in sources[i + 1:]:
            if under(one, two) or under(two, one):
                raise UpdateError(f'Nested bind mounts unsupported: {one} / {two}')
    for row in binds.values():
        if row['writable']:
            check_bind_source(row['source'], backup_root, allowed_roots, True)
        row['kind'] = ensure_plain_tree(Path(row['source']))

    # No other service may retain a mounted directory/volume that the target
    # will restore: that would modify live shared storage behind its back.
    for sibling, definition in services.items():
        if sibling == target:
            continue
        for mount in definition.get('volumes', []):
            if not isinstance(mount, dict):
                raise UpdateError(f'Unsupported volume specification on {sibling}')
            if mount.get('type') == 'volume' and mount.get('source') in named:
                raise UpdateError(f'Volume {mount.get("source")} is shared with {sibling}; --no-deps update unsafe')
            if mount.get('type') == 'bind':
                other = Path(mount.get('source') or '').resolve()
                if any(row['writable'] and (under(other, Path(row['source'])) or under(Path(row['source']), other))
                       for row in binds.values()):
                    raise UpdateError(f'RW bind path overlaps with {sibling}; --no-deps update unsafe')

    names = sorted(volumes[key].get('name', key) for key in named)
    for name in names:
        if not SAFE_NAME.fullmatch(name):
            raise UpdateError(f'Invalid volume name: {name}')
        data = json.loads(cmd(['docker', 'volume', 'inspect', name]))[0]
        if data.get('Driver') != 'local' or data.get('Options'):
            raise UpdateError(f'Only simple local volumes are supported: {name}')

    container = target_container(svc)
    if not container['State']['Running']:
        raise UpdateError(f'{target}: not running')
    return {'volumes': names, 'binds': sorted(binds.values(), key=lambda row: row['source']),
            'running_image_id': container.get('Image'), 'container_id': container.get('Id')}


def target_container(svc):
    target = svc['compose_service']
    ids = compose(svc, 'ps', '-q', target).splitlines()
    if len(ids) != 1:
        raise UpdateError(f'{target}: expected one running container')
    return json.loads(cmd(['docker', 'inspect', ids[0]]))[0]


def image_id(ref):
    return cmd(['docker', 'image', 'inspect', '-f', '{{.Id}}', ref])


def tagged_image_id(ref):
    # The reference lookup returns an empty result when the tag is absent.
    if cmd(['docker', 'image', 'ls', '--quiet', '--no-trunc', ref]):
        return image_id(ref)
    return None


@contextmanager
def candidate_env(svc, candidate):
    with tempfile.TemporaryDirectory(prefix='svc-update-') as temp:
        file = Path(temp) / 'versions.env'
        atom_write(file, (svc['_dir'] / 'versions.env').read_text(encoding='utf-8'))
        replace_env(file, svc['version_variable'], candidate)
        yield file


def verify_candidate(svc, candidate, config, file):
    old, flavor = parse_version(current_version(svc))
    new, new_flavor = parse_version(candidate)
    policy = svc.get('policy', 'patch')
    if new_flavor != flavor or new <= old:
        raise UpdateError('Candidate must be newer and preserve the image flavor')
    if policy == 'patch' and old[:2] != new[:2]:
        raise UpdateError('Patch update cannot change major/minor')
    if policy == 'minor' and (old[0] != new[0] or new[1] <= old[1]):
        raise UpdateError('Minor update must increment minor in the same major')
    if policy == 'major' and new[0] <= old[0]:
        raise UpdateError('Major update must increment major')
    after = compose_config(svc, file)
    prior_resources = {k: v for k, v in config.items() if k != 'services'}
    next_resources = {k: v for k, v in after.items() if k != 'services'}
    if prior_resources != next_resources or set(after['services']) != set(config['services']):
        raise UpdateError('Candidate changes stack topology')
    ref = target_image(svc, after, candidate)
    for name in config['services']:
        prior = config['services'][name].copy()
        future = after['services'][name].copy()
        if name == svc['compose_service']:
            prior.pop('image', None)
            future.pop('image', None)
            if 'local_build' in svc:
                base_arg = svc['local_build']['base_argument']
                for definition in (prior, future):
                    build = definition['build']
                    definition['build'] = {**build, 'args': {k: v for k, v in build['args'].items() if k != base_arg}}
        if prior != future:
            raise UpdateError(f'Candidate changes settings outside the managed image or base argument on {name}')
    return ref


def build_source_revision(svc, version_file):
    """Optional guard against dirty Git working trees; not an immutable snapshot."""
    if not svc['local_build'].get('require_clean_git', False):
        return None
    build = compose_config(svc, version_file)['services'][svc['compose_service']]['build']
    context = Path(build['context'])
    if not context.is_absolute():
        context = svc['_dir'] / context
    if not context.is_dir():
        raise UpdateError('require_clean_git requires a local Git build context')
    git = ['git', '-C', str(context)]
    if cmd(git + ['status', '--porcelain=v1', '--untracked-files=all']):
        raise UpdateError('Local build Git working tree is dirty')
    return cmd(git + ['rev-parse', 'HEAD'])


def build_candidate(svc, version_file, staged_ref):
    # A separate output tag keeps the currently deployed tag available until backup completes.
    overlay = version_file.with_name('build.json')
    overlay.write_text(json.dumps({'services': {svc['compose_service']: {'image': staged_ref}}}), encoding='utf-8')
    compose(svc, 'build', '--pull', svc['compose_service'], version_file=version_file,
            extra_files=(overlay,), timeout=3600)
    return image_id(staged_ref)

def archive_bind(source, destination):
    """Archive a host file/directory under payload/, including metadata."""
    ensure_plain_tree(source)
    with tarfile.open(destination, 'w') as tar:
        tar.add(source, arcname='payload', recursive=True)
    # Only the target is stopped; shared RW storage is rejected by inspect_stack.


def verify_bind_archive(archive):
    with tarfile.open(archive, 'r') as tar:
        members = tar.getmembers()
        if not members or members[0].name != 'payload':
            raise UpdateError(f'Malformed bind archive: {archive}')
        for member in members:
            member_path = Path(member.name)
            if (member_path.is_absolute() or '..' in member_path.parts
                    or member_path.parts[0] != 'payload'
                    or not (member.isfile() or member.isdir())):
                raise UpdateError(f'Unsafe bind archive member: {member.name}')


def backup(svc, root, mounts, old, old_image_id, *, local_image=None, old_image_ref=None):
    path = root / svc['_name'] / now()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.mkdir(exist_ok=True, mode=0o700)
    path.mkdir(exist_ok=False, mode=0o700)
    shutil.copy2(svc['_dir'] / 'versions.env', path / 'versions.env')
    (path / 'versions.env').chmod(0o600)
    records = []
    for index, volume in enumerate(mounts['volumes']):
        archive = f'volume-{index:02d}.tar'
        cmd(['docker', 'run', '--rm', '--network', 'none', '--mount', f'type=volume,source={volume},target=/source,readonly',
             '--mount', f'type=bind,source={path},target=/backup', svc.get('archive_image', 'busybox:1.36.1'),
             'sh', '-c', f'cd /source && tar -cpf /backup/{archive} .'], timeout=3600)
        (path / archive).chmod(0o600)
        with tarfile.open(path / archive) as t:
            if t.getmembers() is None:
                raise UpdateError('Unreadable archive')
        records.append({'volume': volume, 'archive': archive, 'sha256': sha256(path / archive)})
    bind_records = []
    for index, mount in enumerate(mounts['binds']):
        if not mount['writable']:
            continue  # Read-only bind paths are NOT modified by the updater.
        source = Path(mount['source'])
        kind = ensure_plain_tree(source)
        if kind != mount['kind']:
            raise UpdateError(f'Bind source type changed: {source}')
        archive = f'bind-{index:02d}.tar'
        archive_bind(source, path / archive)
        (path / archive).chmod(0o600)
        verify_bind_archive(path / archive)
        bind_records.append({'source': str(source), 'kind': kind,
                             'archive': archive, 'sha256': sha256(path / archive)})
    manifest = {'format': 3, 'scope': 'target', 'compose_service': svc['compose_service'],
                'service': svc['_name'], 'created_at': now(), 'old_version': old,
                'old_image_id': old_image_id, 'volumes': records, 'binds': bind_records,
                'versions_sha256': sha256(path / 'versions.env')}
    if local_image is not None:
        manifest.update(local_image=local_image, old_image_ref=old_image_ref)
    atom_write(path / 'manifest.json', json.dumps(manifest, indent=2) + '\n')
    return path


def replace_bind_from_archive(archive, source, expected_kind):
    """Extract to sibling staging and replace original with rollback-on-error."""
    actual_kind = ensure_plain_tree(source)
    if actual_kind != expected_kind or os.path.ismount(source):
        raise UpdateError(f'Bind source changed type or mount status: {source}')
    token = uuid.uuid4().hex
    staging = source.parent / f'.svc-update-stage-{token}'
    previous = source.parent / f'.svc-update-previous-{token}'
    try:
        staging.mkdir(mode=0o700)
        with tarfile.open(archive, 'r') as tar:
            tar.extractall(path=staging, filter='data')
        payload = staging / 'payload'
        if ensure_plain_tree(payload) != expected_kind:
            raise UpdateError(f'Bind archive source type mismatch: {source}')
        os.rename(source, previous)
        try:
            os.rename(payload, source)
        except Exception:
            os.rename(previous, source)
            raise
        # Removing the old data is only safe after the new path is committed.
        if expected_kind == 'directory':
            shutil.rmtree(previous)
        else:
            previous.unlink()
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def backup_image_identity(manifest, svc):
    """Validate identity fields shared by inventory and destructive restore."""
    if (not isinstance(manifest, dict) or type(manifest.get('format')) is not int
            or manifest['format'] != 3 or manifest.get('scope') != 'target'
            or manifest.get('service') != svc['_name']
            or manifest.get('compose_service') != svc['compose_service']):
        raise UpdateError('Incompatible backup scope or manifest (format/service)')
    version = manifest.get('old_version')
    expected = manifest.get('old_image_id')
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise UpdateError('invalid old_version')
    if not isinstance(expected, str) or not IMAGE_ID.fullmatch(expected):
        raise UpdateError('invalid old_image_id')
    ref = manifest.get('old_image_ref', f'{svc["image"]}:{version}')
    refs = [ref]
    if 'local_image' in manifest:
        refs.append(manifest['local_image'])
    if any(not isinstance(item, str) or not LOCAL_IMAGE.fullmatch(item) for item in refs):
        raise UpdateError('invalid image reference')
    return version, expected, ref, manifest.get('local_image')


def restore(svc, path, with_versions=True, allowed_roots=(), backup_root=None):
    path = path.resolve()
    manifest_path = path / 'manifest.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    _, expected_id, old_ref, local_image = backup_image_identity(manifest, svc)
    if sha256(path / 'versions.env') != manifest['versions_sha256']:
        raise UpdateError('Backup versions checksum mismatch')
    if with_versions:
        key = svc['version_variable']
        if parse_env(path / 'versions.env').get(key) != manifest['old_version']:
            raise UpdateError('Backup version does not match manifest')
        if key not in parse_env(svc['_dir'] / 'versions.env'):
            raise UpdateError('Managed version variable missing from current configuration')
    if local_image is not None:
        if with_versions:
            with candidate_env(svc, manifest['old_version']) as versions:
                restore_ref = target_image(svc, compose_config(svc, versions), manifest['old_version'])
        else:
            restore_ref = target_image(svc, compose_config(svc), manifest['old_version'])
        if image_key(restore_ref) != image_key(local_image):
            raise UpdateError('Backup local image does not match the current Compose definition')
        if tagged_image_id(local_image) == expected_id:
            old_ref = local_image
    if tagged_image_id(old_ref) != expected_id:
        raise UpdateError(f'Old image is missing or changed ({old_ref}); manual recovery required')
    for row in manifest['volumes']:
        if sha256(path / row['archive']) != row['sha256']:
            raise UpdateError('Backup archive checksum mismatch')
        with tarfile.open(path / row['archive']) as t:
            for member in t.getmembers():
                if member.name.startswith('/') or '..' in Path(member.name).parts:
                    raise UpdateError('Unsafe archive path')
    # Validate ALL bind archives and destinations before changing versions or stopping containers.
    for row in manifest.get('binds', []):
        archive = path / row['archive']
        if sha256(archive) != row['sha256']:
            raise UpdateError('Backup bind checksum mismatch')
        verify_bind_archive(archive)
        check_bind_source(row['source'], backup_root or path.parent.parent, allowed_roots, True)
        if ensure_plain_tree(Path(row['source'])) != row['kind']:
            raise UpdateError(f'Bind source type changed: {row["source"]}')
    # Stop ONLY the target: dependencies remain running during an upgrade/restore.
    target = svc['compose_service']
    compose(svc, 'stop', target, timeout=300)
    if with_versions:
        replace_env(svc['_dir'] / 'versions.env', svc['version_variable'], manifest['old_version'])
    for row in manifest['volumes']:
        cmd(['docker', 'run', '--rm', '--network', 'none', '--mount', f'type=volume,source={row["volume"]},target=/target',
             '--mount', f'type=bind,source={path},target=/backup,readonly', svc.get('archive_image', 'busybox:1.36.1'),
             'sh', '-c', f'cd /target && rm -rf -- ./* ./.[!.]* ./..?* && tar -xpf /backup/{row["archive"]}'], timeout=3600)
    for row in manifest.get('binds', []):
        replace_bind_from_archive(path / row['archive'], Path(row['source']), row['kind'])
    if local_image is not None and image_key(old_ref) != image_key(local_image):
        cmd(['docker', 'image', 'tag', expected_id, local_image])
    compose(svc, 'up', '-d', '--no-deps', '--no-build', '--pull', 'never', target, timeout=600)
    health(svc, expected_id)

def health(svc, expected_image_id=None):
    deadline = time.monotonic() + int(svc.get('health_timeout_seconds', 150))
    last = 'not yet checked'
    while time.monotonic() < deadline:
        try:
            config = compose_config(svc)
            service = svc['compose_service']
            if service not in config['services']:
                raise UpdateError(f'Missing target service: {service}')
            container = target_container(svc)
            if expected_image_id is not None and container['Image'] != expected_image_id:
                raise UpdateError(f'{service} is running an unexpected image')
            state = container['State']
            if not state['Running'] or state.get('Health', {}).get('Status') == 'unhealthy':
                raise UpdateError(f'{service} not healthy')
            if state.get('Health') and state['Health']['Status'] != 'healthy':
                raise UpdateError(f'{service} healthcheck pending')
            url = svc.get('health_url')
            if not url:
                raise UpdateError('No health_url configured')
            parsed = urllib.parse.urlparse(url)
            if parsed.hostname not in ('127.0.0.1', 'localhost') or parsed.scheme != 'http':
                raise UpdateError('Only localhost http health_url is allowed')
            with urllib.request.urlopen(url, timeout=5) as response:
                result_url = urllib.parse.urlparse(response.geturl())
                if result_url.hostname not in ("127.0.0.1", "localhost") or result_url.scheme != "http":
                    raise UpdateError("Healthcheck redirected off localhost")
                if response.status != 200:
                    raise UpdateError(f'HTTP health status {response.status}')
            return container.get('Id')
        except Exception as exc:
            last = str(exc)
            time.sleep(5)
    raise UpdateError(f'Healthcheck timed out: {last}')

def notify(conf, title, message):
    email = conf.get('email', {})
    if not email.get('enabled', False):
        print('[notification disabled]', title, message)
        return
    msg = EmailMessage()
    msg['Subject'] = '[svc-update] ' + title
    msg['From'] = email['from']
    msg['To'] = ', '.join(email['to'])
    msg.set_content(message)
    with smtplib.SMTP(email['host'], int(email.get('port', 25)), timeout=15) as smtp:
        if email.get('starttls', False):
            smtp.starttls()
        user = os.environ.get('SVC_UPDATE_SMTP_USER')
        passwd = os.environ.get('SVC_UPDATE_SMTP_PASSWORD')
        if user and passwd:
            smtp.login(user, passwd)
        smtp.send_message(msg)

def emit(conf, title, message):
    print(title + '\n' + message)
    try:
        notify(conf, title, message)
    except Exception as exc:
        print('WARNING: email delivery failed:', exc, file=sys.stderr)

def make_journal(root, svc, stage, **kwargs):
    state = root / svc['_name'] / 'inflight.json'
    atom_write(state, json.dumps({'stage': stage, 'time': now(), **kwargs}, indent=2) + '\n')
    return state



def recovery_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def recovery_scope(svc):
    return recovery_digest({'directory': str(svc['_dir']), 'name': svc['_name'],
                            'compose_service': svc['compose_service'], 'image': svc['image'],
                            'version_variable': svc['version_variable'], 'health_url': svc.get('health_url'),
                            'local_build': svc.get('local_build')})


def recovery_snapshot(svc, previous, upcoming, old_ref, mounts):
    """Persist identities, not secrets or Compose environment contents."""
    old_config = compose_config(svc)
    env = svc['_dir'] / 'versions.env'
    with candidate_env(svc, upcoming.version) as version_file:
        new_config = compose_config(svc, version_file)
        new_env = sha256(version_file)
    return {'format': 1, 'scope_hash': recovery_scope(svc), 'old_ref': old_ref,
            'previous_ref': previous.ref, 'old_id': previous.id, 'new_ref': upcoming.ref,
            'new_id': upcoming.id, 'original_container': mounts.get('container_id'),
            'old_config_hash': recovery_digest(old_config), 'new_config_hash': recovery_digest(new_config),
            'old_env_hash': sha256(env), 'new_env_hash': new_env}


def recovery_container(svc):
    ids = compose(svc, 'ps', '-a', '-q', svc['compose_service']).splitlines()
    if len(ids) != 1:
        raise UpdateError('Recovery requires exactly one existing target container')
    return json.loads(cmd(['docker', 'inspect', ids[0]]))[0]


def recover_interrupted(conf, svc, apply=False, *, automatic=False):
    """Resume only unambiguous, non-data-destructive stages; never replay restore."""
    root = conf['_backup_root']
    journal = root / svc['_name'] / 'inflight.json'
    if not os.path.lexists(journal):
        print(f'{svc["_name"]}: no interrupted deployment')
        return
    for path in (root, journal.parent):
        private_backup_entry(path, directory=True)
    private_backup_entry(journal)
    row = json.loads(journal.read_text(encoding='utf-8'))
    if not isinstance(row, dict) or type(row.get('format')) is not int or row['format'] != 1:
        raise UpdateError('Legacy or invalid recovery journal; manual review required')
    stage = row.get('stage')
    if stage not in ('stopping', 'backing_up', 'committed'):
        raise UpdateError(f'Interrupted stage {stage!r} requires manual restore/review; automatic data rollback refused')
    if automatic and stage == 'backing_up':
        raise UpdateError('Interrupted backup may have an active archive worker; manual review required')
    if row.get('scope_hash') != recovery_scope(svc):
        raise UpdateError('Recovery service configuration changed')
    for key in ('old', 'new'):
        if not isinstance(row.get(key), str) or not VERSION.fullmatch(row[key]):
            raise UpdateError('Invalid journal version')
    for key in ('old_id', 'new_id'):
        if not isinstance(row.get(key), str) or not IMAGE_ID.fullmatch(row[key]):
            raise UpdateError('Invalid journal image identity')
    for key in ('old_ref', 'previous_ref', 'new_ref'):
        if not isinstance(row.get(key), str) or not LOCAL_IMAGE.fullmatch(row[key]):
            raise UpdateError('Invalid journal image reference')
    for key in ('old_config_hash', 'new_config_hash', 'old_env_hash', 'new_env_hash'):
        if not isinstance(row.get(key), str) or not re.fullmatch(r'[0-9a-f]{64}', row[key]):
            raise UpdateError('Invalid recovery fingerprint')
    if not isinstance(row.get('original_container'), str) or not re.fullmatch(r'[0-9a-f]{64}', row['original_container']):
        raise UpdateError('Invalid original container identity')
    prefix = 'new' if stage == 'committed' else 'old'
    version, ref, expected_id = row[prefix], row[prefix + '_ref'], row[prefix + '_id']
    config = compose_config(svc)
    if (current_version(svc) != version or sha256(svc['_dir'] / 'versions.env') != row[prefix + '_env_hash']
            or recovery_digest(config) != row[prefix + '_config_hash']
            or image_key(target_image(svc, config, version)) != image_key(ref)):
        raise UpdateError('Compose configuration or version changed since interruption')
    if tagged_image_id(ref) != expected_id:
        raise UpdateError('Recovery image reference changed or missing')
    container = recovery_container(svc)
    state = container['State']
    if container.get('Image') != expected_id or state.get('Paused') or state.get('Restarting'):
        raise UpdateError('Recovery container identity/state mismatch')
    if not isinstance(container.get('Id'), str) or not re.fullmatch(r'[0-9a-f]{64}', container['Id']):
        raise UpdateError('Invalid observed container identity')
    if stage == 'committed':
        if container['Id'] != row.get('committed_container'):
            raise UpdateError('Committed container was replaced')
        if state.get('Running') is not True or state.get('Status') != 'running':
            raise UpdateError('Committed target is not running; manual review required')
        backup_value = row.get('backup')
        if not isinstance(backup_value, str):
            raise UpdateError('Missing committed backup reference')
        path = Path(backup_value)
        if path.parent != journal.parent or not re.fullmatch(r'\d{8}T\d{6}Z', path.name):
            raise UpdateError('Invalid committed backup path')
        inspect_backup_generation(path, svc, dt.datetime.now(dt.timezone.utc), mounted_paths())
        manifest = json.loads((path / 'manifest.json').read_text(encoding='utf-8'))
        old_version, old_id, old_backup_ref, _ = backup_image_identity(manifest, svc)
        if (old_version != row['old'] or old_id != row['old_id']
                or image_key(old_backup_ref) != image_key(row['previous_ref'])
                or tagged_image_id(row['previous_ref']) != old_id):
            raise UpdateError('Committed backup identity mismatch')
        action = 'finalize committed deployment (no data rollback)'
    else:
        if container.get('Id') != row['original_container']:
            raise UpdateError('Original container was replaced')
        if (state.get('Status'), state.get('Running')) not in (('running', True), ('exited', False)):
            raise UpdateError('Original container has unexpected state')
        action = 'verify original container' if state['Running'] else 'start original container'
    print(f'{svc["_name"]}: {"RECOVER" if apply else "WOULD_RECOVER"} {stage}: {action}')
    if not apply:
        return
    # Caller holds the updater lock. External Compose/Docker writers and orphan
    # updater children must be excluded by the operator.
    if stage != 'committed' and not state['Running']:
        compose(svc, 'start', svc['compose_service'], timeout=300)
    health(svc, expected_id)
    after = recovery_container(svc)
    if after.get('Id') != container['Id'] or after.get('Image') != expected_id or not after['State'].get('Running'):
        raise UpdateError('Recovery target changed during health verification')
    if stage == 'committed':
        record_previous_image(journal.with_name('image-history.json'), row['previous_ref'], row['old_id'], row['new_ref'])
    journal.unlink()
    emit(conf, f'RECOVERED {svc["_name"]}', f'{stage}: {action}; health verified. No data rollback.')
    if os.path.lexists(staging_path(root, svc)):
        print(f'{svc["_name"]}: staging record remains; review cleanup-staging separately')


def image_history(path):
    if path.exists():
        return json.loads(path.read_text(encoding='utf-8'))
    return []


def write_image_history(path, history):
    atom_write(path, json.dumps(history, indent=2) + '\n')


def record_previous_image(path, old_ref, old_id, current_ref):
    replaced = {image_key(old_ref), image_key(current_ref)}
    history = [row for row in image_history(path) if image_key(row['ref']) not in replaced]
    write_image_history(path, [{'ref': old_ref, 'id': old_id}, *history])


def containers_using_tag(ref, docker_image_id):
    ids = cmd(['docker', 'ps', '-aq', '--filter', f'ancestor={docker_image_id}']).splitlines()
    if not ids:
        return []
    containers = json.loads(cmd(['docker', 'container', 'inspect', *ids]))
    return [row for row in containers if image_key(row['Config']['Image']) == image_key(ref)]


def prune_images(conf, svc, path, current_ref):
    keep = svc.get('keep_previous_images')
    if keep is None:
        return
    history = image_history(path)
    protected = {image_key(current_ref)}
    for name, other in conf.get('services', {}).items():
        if name != svc['_name']:
            other_history = image_history(path.parent.parent / name / path.name)
            protected.update(image_key(row['ref']) for row in other_history[:other.get('keep_previous_images')])
    remaining = history[:keep]
    for row in history[keep:]:
        ref = row['ref']
        try:
            if image_key(ref) in protected:
                remaining.append(row)
                continue
            if tagged_image_id(ref) != row['id']:
                continue  # Removed or retagged since the update.
            if containers_using_tag(ref, row['id']):
                remaining.append(row)
                print(f'{svc["_name"]}: retained {ref} (used by a container)')
                continue
            cmd(['docker', 'image', 'rm', '--no-prune', ref])
            print(f'{svc["_name"]}: removed old image {ref}')
        except (UpdateError, OSError, subprocess.TimeoutExpired) as exc:
            remaining.append(row)
            print(f'WARNING: could not remove old image {ref}: {exc}', file=sys.stderr)
    if remaining != history:
        write_image_history(path, remaining)


def staging_path(root, svc):
    return root / svc['_name'] / 'staging.json'


def record_staging(root, svc, ref, image=None):
    path = staging_path(root, svc)
    atom_write(path, json.dumps({'transaction_id': ref.split(':', 1)[1],
                                 'ref': ref, 'id': image}, indent=2) + '\n')
    return path


def recover_staging(root, svc, apply=False, *, exclusive_docker=False, committed=False):
    """Clear an absent tag, or remove a verified tag under an explicit exclusive-access contract."""
    path = staging_path(root, svc)
    if not path.exists():
        print(f'{svc["_name"]}: no staging record')
        return
    if not committed and (path.parent / 'inflight.json').exists():
        raise UpdateError('Interrupted deployment: restore and verify before staging cleanup')
    row = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(row, dict):
        raise UpdateError('Invalid staging record')
    tx = row.get('transaction_id')
    ref = row.get('ref')
    expected = row.get('id')
    if not isinstance(tx, str) or not re.fullmatch(r'[0-9a-f]{32}', tx) or ref != f'svc-update-build:{tx}':
        raise UpdateError('Invalid staging record')
    found = tagged_image_id(ref)
    if found is not None:
        if not isinstance(expected, str) or not IMAGE_ID.fullmatch(expected) or found != expected:
            raise UpdateError('Staging identity unknown or changed; manual review required')
        if containers_using_tag(ref, found):
            raise UpdateError('Staging tag is used by a container')
        if apply and not exclusive_docker:
            raise UpdateError('Staging removal requires exclusive Docker access; '
                              'exclude other writers and use --exclusive-docker')
    print(f'{svc["_name"]}: {"remove" if apply else "would remove"} staging record {ref}')
    if apply:
        # Recheck detected changes, but this is NOT atomic compare-and-delete.
        # Exclusive ownership must be ensured externally, including during rm.
        if tagged_image_id(ref) != found:
            raise UpdateError('Staging identity changed during cleanup; manual review required')
        if found is not None:
            cmd(['docker', 'image', 'rm', '--no-prune', ref])
            if tagged_image_id(ref) is not None:
                raise UpdateError('Staging tag still present after cleanup')
        path.unlink()


def list_backups(root, svc):
    """Read-only inventory; image availability alone does not prove restorability."""
    parent = root / svc['_name']
    for path in sorted(parent.glob('*'), reverse=True):
        if not re.fullmatch(r'\d{8}T\d{6}Z', path.name) or not path.is_dir():
            continue
        try:
            manifest = json.loads((path / 'manifest.json').read_text(encoding='utf-8'))
            version, expected, ref, local_image = backup_image_identity(manifest, svc)
            refs = [ref] + ([local_image] if local_image is not None else [])
            available = any(tagged_image_id(item) == expected for item in refs)
            print(f'{path.name}: version={version} image={ref} '
                  f'image_status={"MATCH" if available else "MISSING_OR_CHANGED"}')
        except (OSError, ValueError, KeyError, UpdateError, subprocess.TimeoutExpired) as exc:
            print(f'{path.name}: UNKNOWN ({exc})')



def retention_policy(svc):
    """Opt-in: both a minimum generation count and minimum age must be set."""
    keep = svc.get('keep_backups')
    days = svc.get('backup_retention_days')
    if keep is None and days is None:
        return None
    if type(keep) is not int or keep < 1 or type(days) is not int or not 1 <= days <= 36500:
        raise UpdateError(f'{svc["_name"]}: set keep_backups >= 1 and backup_retention_days (1..36500)')
    return keep, days


def backup_timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{8}T\d{6}Z', value):
        raise UpdateError('invalid backup timestamp')
    return dt.datetime.strptime(value, '%Y%m%dT%H%M%SZ').replace(tzinfo=dt.timezone.utc)


def private_backup_entry(path, *, directory=False):
    """Reject linked/special or writable-by-other entries in the deletion area."""
    info = path.lstat()
    is_type = stat.S_ISDIR if directory else stat.S_ISREG
    if (not is_type(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o022 or (not directory and info.st_nlink != 1)):
        raise UpdateError(f'unsafe backup entry: {path}')
    return info


def mounted_paths():
    # Linux mountinfo also lists same-device bind mounts, which ismount can miss.
    with open('/proc/self/mountinfo', encoding='utf-8') as stream:
        return {Path(re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), line.split()[4]))
                for line in stream}


def inspect_backup_generation(path, svc, timestamp, mounts):
    """Inspect only exact format-3 flat artifacts; never trust paths from JSON."""
    info = private_backup_entry(path, directory=True)
    if any(m == path or path in m.parents for m in mounts):
        raise UpdateError('generation contains a mount point')
    entries = {p.name: p for p in path.iterdir()}
    entry_ids = {}
    for name, entry in entries.items():
        item = private_backup_entry(entry)
        entry_ids[name] = (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns, item.st_ctime_ns)
    manifest = json.loads((path / 'manifest.json').read_text(encoding='utf-8'))
    version, expected, ref, local_image = backup_image_identity(manifest, svc)
    completed = backup_timestamp(manifest.get('created_at'))
    if not backup_timestamp(path.name) <= completed <= timestamp:
        raise UpdateError('invalid generation creation time')
    files = {'manifest.json', 'versions.env'}
    checksums = {'versions.env': manifest.get('versions_sha256')}
    for key, prefix in (('volumes', 'volume'), ('binds', 'bind')):
        rows = manifest.get(key)
        if not isinstance(rows, list):
            raise UpdateError(f'invalid {key} records')
        for row in rows:
            if not isinstance(row, dict):
                raise UpdateError(f'invalid {key} record')
            name = row.get('archive')
            if not isinstance(name, str) or not re.fullmatch(prefix + r'-[0-9]{2,}\.tar', name) or name in files:
                raise UpdateError('invalid or duplicate archive name')
            files.add(name)
            checksums[name] = row.get('sha256')
            if key == 'volumes' and (not isinstance(row.get('volume'), str) or not row['volume']):
                raise UpdateError('invalid named volume')
            if key == 'binds' and (not isinstance(row.get('source'), str)
                                    or not Path(row['source']).is_absolute()
                                    or row.get('kind') not in ('file', 'directory')):
                raise UpdateError('invalid bind record')
    if set(entries) != files:
        raise UpdateError('missing or unexpected generation files')
    for name, digest in checksums.items():
        if (not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)
                or sha256(entries[name]) != digest):
            raise UpdateError(f'checksum mismatch: {name}')
    if parse_env(entries['versions.env']).get(svc['version_variable']) != version:
        raise UpdateError('backup version does not match manifest')
    # Validate archives before considering this generation complete.
    for name in files - {'manifest.json', 'versions.env'}:
        if name.startswith('bind-'):
            verify_bind_archive(entries[name])
        else:
            with tarfile.open(entries[name], 'r') as archive:
                for member in archive.getmembers():
                    if member.name.startswith('/') or '..' in Path(member.name).parts:
                        raise UpdateError('unsafe volume archive path')
    return {'path': path, 'completed': completed, 'files': sorted(files),
            'identity': (info.st_dev, info.st_ino), 'entries': entry_ids,
            'manifest_sha256': sha256(entries['manifest.json']), 'checksums': checksums, 'id': expected,
            'refs': [ref] + ([local_image] if local_image is not None else [])}


def remove_backup_generation(parent, row):
    """Quarantine first, then unlink only verified flat entries, never recursively."""
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        name = row['path'].name
        with_generation = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        try:
            info = os.fstat(with_generation)
            if (info.st_dev, info.st_ino) != row['identity']:
                raise UpdateError('generation changed before removal')
            if set(os.listdir(with_generation)) != set(row['files']):
                raise UpdateError('generation contents changed before removal')
            for file in row['files']:
                info = os.stat(file, dir_fd=with_generation, follow_symlinks=False)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or info.st_uid != os.geteuid() or info.st_mode & 0o022
                        or (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                        != row['entries'][file]):
                    raise UpdateError('generation contains unsafe or changed file')
            quarantine = f'.prune-{name}-{uuid.uuid4().hex}'
            os.rename(name, quarantine, src_dir_fd=fd, dst_dir_fd=fd)
            moved = os.stat(quarantine, dir_fd=fd, follow_symlinks=False)
            if (moved.st_dev, moved.st_ino) != row['identity']:
                raise UpdateError('generation changed during quarantine')
            os.fsync(fd)
            # A failure leaves the hidden quarantine for manual review.
            for file in row['files']:
                os.unlink(file, dir_fd=with_generation)
            os.rmdir(quarantine, dir_fd=fd)
            os.fsync(fd)
        finally:
            os.close(with_generation)
    finally:
        os.close(fd)


def prune_backups(root, svc, apply=False):
    policy = retention_policy(svc)
    if policy is None:
        print(f'{svc["_name"]}: backup retention disabled')
        return
    parent = root / svc['_name']
    private_backup_entry(root, directory=True)
    if not os.path.lexists(parent):
        print(f'{svc["_name"]}: no backups')
        return
    private_backup_entry(parent, directory=True)
    if any(os.path.lexists(parent / name) for name in ('inflight.json', 'staging.json')):
        raise UpdateError('Unresolved transaction: backup pruning refused')
    if any(parent.glob('.prune-*')):
        raise UpdateError('Interrupted backup pruning: inspect quarantine before proceeding')
    keep, days = policy
    timestamp = dt.datetime.now(dt.timezone.utc)
    cutoff = timestamp - dt.timedelta(days=days)
    mounts = mounted_paths()
    if parent in mounts:
        raise UpdateError('backup service directory is a mount point')
    complete = []
    for path in sorted(parent.iterdir(), reverse=True):
        if not re.fullmatch(r'\d{8}T\d{6}Z', path.name):
            continue
        try:
            complete.append(inspect_backup_generation(path, svc, timestamp, mounts))
        except (UpdateError, OSError, ValueError, KeyError, tarfile.TarError) as exc:
            print(f'{path.name}: KEEP_UNVERIFIED ({exc})')
    complete.sort(key=lambda row: (row['completed'], row['path'].name), reverse=True)
    retained, candidates = [], []
    for index, row in enumerate(complete):
        if index < keep or row['completed'] >= cutoff:
            retained.append(row)
            print(f'{row["path"].name}: KEEP')
        else:
            candidates.append(row)
    if not candidates:
        print(f'{svc["_name"]}: no eligible backup generations')
        return
    # A matching image and validated artifacts among retained generations are
    # necessary but do not prove that application restoration will succeed.
    if not any(tagged_image_id(ref) == row['id'] for row in retained for ref in row['refs']):
        raise UpdateError('No retained verified generation with a matching local image; pruning refused')
    for row in candidates:
        print(f'{row["path"].name}: {"PRUNING" if apply else "WOULD_PRUNE"}')
        if apply:
            # Revalidate before mutating each generation, including its name and contents.
            checked = inspect_backup_generation(row['path'], svc, timestamp, mounted_paths())
            if checked != row:
                raise UpdateError('Backup generation changed during pruning')
            # Recheck retained backup and image availability; do not depend on a
            # generation that has disappeared or changed since planning.
            if not any(inspect_backup_generation(item['path'], svc, timestamp, mounted_paths()) == item
                       and any(tagged_image_id(ref) == item['id'] for ref in item['refs'])
                       for item in retained):
                raise UpdateError('Retained verified generation changed; pruning refused')
            remove_backup_generation(parent, row)
            print(f'{row["path"].name}: PRUNED')


def remove_temporary_image(ref, expected_id=None):
    try:
        found = tagged_image_id(ref)
        if found and (expected_id is None or found == expected_id):
            cmd(['docker', 'image', 'rm', '--no-prune', ref])
    except (UpdateError, OSError, subprocess.TimeoutExpired) as exc:
        print(f'WARNING: could not remove temporary image {ref}: {exc}', file=sys.stderr)


def do_upgrade(conf, svc, candidate, apply=False):
    old = current_version(svc)
    if not candidate:
        print(f'{svc["_name"]}: {old}: no eligible {svc.get("policy", "patch")} tag')
        return
    if not apply:
        print(f'{svc["_name"]}: DRY RUN {old} -> {candidate}. --apply required for changes')
        return
    root = conf['_backup_root']
    journal = root / svc['_name'] / 'inflight.json'
    if journal.exists():
        raise UpdateError(f'Existing interrupted transaction: {journal}. Manual review required')
    if staging_path(root, svc).exists():
        raise UpdateError('Existing staging record; run cleanup-staging after review')
    local = 'local_build' in svc
    if local and svc['local_build'].get('exclusive_staging_namespace') is not True:
        raise UpdateError('Local build requires exclusive_staging_namespace = true; '
                          'reserve svc-update-build:* for this updater and exclude other Docker writers to it')
    staged_ref = archive_ref = new_ref = new_id = None
    existing_new_id = None
    committed = False
    deployment_started = False
    previous_id = None
    try:
        config = compose_config(svc)
        mounts = inspect_stack(svc, config, root, conf['global'].get('allowed_bind_roots', []))
        old_ref = target_image(svc, config, old)
        previous_id = image_id(old_ref)
        if mounts.get('running_image_id') not in (None, previous_id):
            raise UpdateError(f'Running container does not match the configured image {old_ref}')
        # Resolve and build/pull the candidate while the old container is running.
        with candidate_env(svc, candidate) as version_file:
            new_ref = verify_candidate(svc, candidate, config, version_file)
            if local:
                existing_new_id = tagged_image_id(new_ref)
                if image_key(old_ref) == image_key(new_ref):
                    running = target_container(svc)['Id']
                    if any(row['Id'] != running for row in containers_using_tag(old_ref, previous_id)):
                        raise UpdateError(f'Local image tag {old_ref} is shared with another container')
                revision = build_source_revision(svc, version_file)
                staged_ref = f'svc-update-build:{uuid.uuid4().hex}'
                if tagged_image_id(staged_ref) is not None:
                    raise UpdateError('Unexpected existing staging tag')
                record_staging(root, svc, staged_ref)
                new_id = build_candidate(svc, version_file, staged_ref)
                record_staging(root, svc, staged_ref, new_id)
                if revision is not None and build_source_revision(svc, version_file) != revision:
                    raise UpdateError('Local build Git revision changed during build')
                if image_key(old_ref) == image_key(new_ref):
                    archive_ref = f'svc-update-history:{uuid.uuid4().hex}'
                    cmd(['docker', 'image', 'tag', previous_id, archive_ref])
                elif existing_new_id not in (None, new_id):
                    raise UpdateError(f'Candidate local image tag already exists with a different image: {new_ref}')
            else:
                cmd(['docker', 'pull', new_ref], timeout=1200)
                new_id = image_id(new_ref)
        if mounts['volumes']:
            cmd(['docker', 'pull', svc.get('archive_image', 'busybox:1.36.1')], timeout=1200)
        if image_id(old_ref) != previous_id:
            raise UpdateError(f'Configured image tag changed during preparation: {old_ref}')
        previous = ImageVersion(old, archive_ref or old_ref, previous_id)
        upcoming = ImageVersion(candidate, new_ref, new_id)
        deployment_started = True
        backup_dir = deploy_update(conf, svc, mounts, previous, upcoming, old_ref, existing_new_id)
        committed = True
    except Exception as exc:
        if not deployment_started:
            emit(conf, f'ABORTED {svc["_name"]} {old} -> {candidate}',
                 f'Preparation failed: {exc}\nNo new version deployed; target was not stopped.')
        raise
    finally:
        if staged_ref and staging_path(root, svc).exists():
            # Preserve the ledger if cleanup cannot be verified or deployment is interrupted.
            if not journal.exists() or committed:
                try:
                    recover_staging(root, svc, apply=True, exclusive_docker=True,
                                    committed=committed)
                except (UpdateError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
                    print(f'WARNING: staging cleanup failed: {exc}', file=sys.stderr)
        if archive_ref and not committed and not journal.exists():
            remove_temporary_image(archive_ref, previous_id)
    journal.unlink(missing_ok=True)
    message = f'Backup: {backup_dir}'
    if local:
        message += f'\nLocal image: {new_ref}\nBase image: {svc["image"]}:{candidate}'
    emit(conf, f'SUCCESS {svc["_name"]} {old} -> {candidate}', message)
    try:
        prune_images(conf, svc, journal.with_name('image-history.json'), new_ref)
    except (UpdateError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f'WARNING: image cleanup failed: {exc}', file=sys.stderr)


def deploy_update(conf, svc, mounts, previous, upcoming, old_ref, existing_new_id):
    root = conf['_backup_root']
    journal = root / svc['_name'] / 'inflight.json'
    local = 'local_build' in svc
    if local and tagged_image_id(upcoming.ref) != existing_new_id:
        raise UpdateError(f'Candidate local image tag changed during preparation: {upcoming.ref}')
    old, candidate = previous.version, upcoming.version
    backup_dir = None
    changed = False
    created_tag = False
    committed_stage = False
    try:
        # Record the recovery fingerprint before issuing any stop command.
        recovery = recovery_snapshot(svc, previous, upcoming, old_ref, mounts)
        make_journal(root, svc, 'stopping', old=old, new=candidate, **recovery)
        compose(svc, 'stop', svc['compose_service'], timeout=360)
        make_journal(root, svc, 'backing_up', old=old, new=candidate, **recovery)
        backup_dir = backup(svc, root, mounts, old, previous.id,
                            local_image=old_ref if local else None, old_image_ref=previous.ref)
        make_journal(root, svc, 'deploying', old=old, new=candidate, backup=str(backup_dir), **recovery)
        changed = True
        if local:
            cmd(['docker', 'image', 'tag', upcoming.id, upcoming.ref])
            created_tag = existing_new_id is None
        replace_env(svc['_dir'] / 'versions.env', svc['version_variable'], candidate)
        compose(svc, 'up', '-d', '--no-deps', '--no-build', '--pull', 'never', svc['compose_service'], timeout=600)
        healthy_container = health(svc, upcoming.id)
        committed_stage = True
        make_journal(root, svc, 'committed', old=old, new=candidate, backup=str(backup_dir),
                     committed_container=healthy_container if isinstance(healthy_container, str) else None, **recovery)
        record_previous_image(journal.with_name('image-history.json'), previous.ref, previous.id, upcoming.ref)
    except Exception as exc:
        failure = str(exc)
        if committed_stage:
            emit(conf, f'RECOVERY REQUIRED {svc["_name"]}', f'Deployment verified but bookkeeping failed: {failure}\nJournal: {journal}')
            raise UpdateError('Committed deployment bookkeeping failed; recovery required (no rollback)') from exc
        if backup_dir and changed:
            try:
                make_journal(root, svc, 'rolling_back', old=old, new=candidate, backup=str(backup_dir), failure=failure, **recovery)
                restore(svc, backup_dir, allowed_roots=conf['global'].get('allowed_bind_roots', []), backup_root=root)
                if created_tag:
                    remove_temporary_image(upcoming.ref, upcoming.id)
                emit(conf, f'ROLLED BACK {svc["_name"]}', f'Update failed: {failure}\nRestore verified. Backup: {backup_dir}')
                journal.unlink(missing_ok=True)
            except Exception as restore_exc:
                emit(conf, f'CRITICAL RESTORE FAILED {svc["_name"]}', f'Update failed: {failure}\nRestore failed: {restore_exc}\nManual intervention required. Journal: {journal}')
                raise UpdateError('CRITICAL: automatic rollback failed; manual intervention required') from restore_exc
        else:
            try:
                if journal.exists():
                    compose(svc, 'start', svc['compose_service'], timeout=300)
                    health(svc)
                    journal.unlink(missing_ok=True)
            except Exception as recovery_exc:
                emit(conf, f'CRITICAL EARLY FAILURE {svc["_name"]}', f'{failure}\nStart failed: {recovery_exc}\nJournal: {journal}')
                raise
            emit(conf, f'ABORTED {svc["_name"]}', f'{failure}\nNo new version deployed.')
        raise UpdateError(f'Upgrade failed: {failure}') from exc
    return backup_dir

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', default='/etc/svc-update/config.toml')
    sub = p.add_subparsers(dest='action', required=True)
    for action in ('status', 'check', 'upgrade'):
        s = sub.add_parser(action)
        s.add_argument('service', nargs='?')
        if action == 'upgrade':
            s.add_argument('--apply', action='store_true')
    s = sub.add_parser('run', help='Check all auto_update=true services')
    s.add_argument('--apply', action='store_true')
    s = sub.add_parser('restore', help='Manual restore from a verified backup')
    s.add_argument('service')
    s.add_argument('--backup-id', required=True)
    s.add_argument('--apply', action='store_true')
    s = sub.add_parser('recover', help='Preview or resume a safely identifiable interrupted deployment')
    s.add_argument('service')
    s.add_argument('--apply', action='store_true')
    s = sub.add_parser('backups', help='List backup generations and old image availability')
    s.add_argument('service')
    s = sub.add_parser('prune-backups', help='Preview or explicitly prune expired backup generations')
    s.add_argument('service')
    s.add_argument('--apply', action='store_true')
    s = sub.add_parser('cleanup-staging', help='Review or remove a verified interrupted staging tag')
    s.add_argument('service')
    s.add_argument('--apply', action='store_true')
    s.add_argument('--exclusive-docker', action='store_true',
                   help='Assert other Docker writers are excluded throughout staging removal')
    args = p.parse_args()
    conf = load_config(Path(args.config))
    lock = conf['_backup_root'] / '.svc-update.lock'
    with open(lock, 'a+') as fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise UpdateError('Another updater process is running')
        if args.action in ('backups', 'cleanup-staging', 'prune-backups', 'recover'):
            svc = conf['services'][args.service]
            if not svc.get('enabled', False):
                raise UpdateError('Service disabled')
            if args.action == 'backups':
                list_backups(conf['_backup_root'], svc)
            elif args.action == 'recover':
                recover_interrupted(conf, svc, args.apply)
            elif args.action == 'prune-backups':
                prune_backups(conf['_backup_root'], svc, args.apply)
            else:
                recover_staging(conf['_backup_root'], svc, args.apply, exclusive_docker=args.exclusive_docker)
            return
        if args.action == 'restore':
            svc = conf['services'][args.service]
            if not re.fullmatch(r'\d{8}T\d{6}Z', args.backup_id):
                raise UpdateError('Invalid backup ID')
            path = conf['_backup_root'] / svc['_name'] / args.backup_id
            if not (path / 'manifest.json').exists():
                raise UpdateError('Backup not found')
            if not args.apply:
                print('DRY RUN: restore would overwrite current data:', path)
                return
            restore(svc, path, allowed_roots=conf['global'].get('allowed_bind_roots', []), backup_root=conf['_backup_root'])
            (conf['_backup_root'] / svc['_name'] / 'inflight.json').unlink(missing_ok=True)
            emit(conf, f'MANUAL RESTORE VERIFIED {svc["_name"]}', f'Backup: {path}')
            return
        services = conf['services']
        if getattr(args, 'service', None):
            if args.service not in services:
                raise UpdateError(f'Unknown service: {args.service}')
            services = {args.service: services[args.service]}
        if args.action == 'run':
            services = {k: v for k, v in services.items() if v.get('enabled', False) and v.get('auto_update', False)}
        failed = False
        for name, svc in services.items():
            if not svc.get('enabled', False):
                print(f'{name}: disabled')
                continue
            try:
                old = current_version(svc)
                if args.action == 'status':
                    state = conf['_backup_root'] / name / 'inflight.json'
                    print(f'{name}: configured={old}, auto_update={svc.get("auto_update", False)}, interrupted={state.exists()}')
                else:
                    if os.path.lexists(conf['_backup_root'] / name / 'inflight.json'):
                        if args.action == 'run' and args.apply and svc.get('auto_recover') is True:
                            try:
                                recover_interrupted(conf, svc, True, automatic=True)
                            except Exception as exc:
                                emit(conf, f'RECOVERY BLOCKED {name}', str(exc))
                                raise
                            # Never attempt another update in the same invocation.
                            continue
                        raise UpdateError('Interrupted transaction; inspect journal before proceeding')
                    candidate = discover(svc)
                    if args.action == 'check':
                        print(f'{name}: {old} -> {candidate or "no eligible update"}')
                    else:
                        do_upgrade(conf, svc, candidate, args.apply)
            except Exception as exc:
                failed = True
                print(f'{name}: ERROR: {exc}', file=sys.stderr)
        if failed:
            sys.exit(1)

if __name__ == '__main__':
    try:
        main()
    except (UpdateError, OSError, KeyError, ValueError, urllib.error.URLError, subprocess.TimeoutExpired) as e:
        print('ERROR:', e, file=sys.stderr)
        sys.exit(1)
