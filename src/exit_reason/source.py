"""Bounded source locations; repository metadata is resolved outside record()."""
import os
import hashlib
import json
from pathlib import Path
import subprocess
import sys

SDK_DIRECTORY = str(Path(__file__).parent) + os.sep


def stack_locations(limit=8):
    locations = []
    frame = sys._getframe(1)
    try:
        while frame is not None and len(locations) < limit:
            if not frame.f_code.co_filename.startswith(SDK_DIRECTORY):
                locations.append(dict(file=frame.f_code.co_filename, line=frame.f_lineno,
                                      function=getattr(frame.f_code, 'co_qualname', frame.f_code.co_name)))
            frame = frame.f_back
    finally:
        del frame
    return locations


def exception_location(error):
    location = getattr(error, 'source', None)
    trace = error.__traceback__
    while trace is not None:
        frame = trace.tb_frame
        if not frame.f_code.co_filename.startswith(SDK_DIRECTORY):
            location = dict(file=frame.f_code.co_filename, line=trace.tb_lineno,
                            function=getattr(frame.f_code, 'co_qualname', frame.f_code.co_name))
        trace = trace.tb_next
    return location


def project_info(path):
    path = Path(path).resolve()
    start = path if path.is_dir() else path.parent
    for root in (start, *start.parents):
        for name in ('REVISION', '.exit-reason-revision'):
            try:
                revision = (root / name).read_text().strip()
                if revision:
                    return dict(root=str(root), revision=revision, dirty=False)
            except OSError:
                pass
        if (root / '.git').exists():
            try:
                revision = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'],
                                                   stderr=subprocess.DEVNULL, timeout=2, text=True).strip()
                dirty = bool(subprocess.check_output(['git', '-C', str(root), 'status', '--porcelain'],
                                                     stderr=subprocess.DEVNULL, timeout=2, text=True))
                return dict(root=str(root), revision=revision, dirty=dirty)
            except (OSError, subprocess.SubprocessError):
                break
    return dict(root=None, revision=os.environ.get('EXIT_REASON_REVISION', 'unknown'), dirty=None)


def source_context(catalog, source_root=None):
    path = source_root or (catalog if isinstance(catalog, (str, Path)) else
                           os.environ.get('NAV_EXIT_CATALOG') or os.environ.get('EXIT_REASON_CATALOG'))
    if path is None:
        locations = stack_locations(1)
        path = locations[0]['file'] if locations else '.'
    return project_info(path)


def format_location(location):
    return f'{location.get("relative_file", location["file"])}:{location["line"]} ({location["function"]})'


def relative_location(location, root, mappings=None):
    if location and mappings and location['file'] in mappings:
        return dict(location, relative_file=mappings[location['file']])
    if location is None or root is None or not os.path.isabs(location['file']):
        return location
    relative = os.path.relpath(location['file'], root)
    if relative != '..' and not relative.startswith('..' + os.sep):
        return dict(location, relative_file=relative)
    return location


def source_digest(path):
    data = path.read_bytes().splitlines(keepends=True)
    if data and data[0].startswith(b'#!'):
        data[0] = b'\n'
    return hashlib.sha256(b''.join(data)).hexdigest()


def write_source_map(source, installed, component, root):
    sources = [Path(source)] if isinstance(source, (str, Path)) else [Path(p) for p in source]
    installed = Path(installed)
    root = Path(root) if root else sources[0]
    candidates = {}
    for source in sources:
        for path in source.rglob('*.py'):
            candidates.setdefault(source_digest(path), set()).add(str(path.relative_to(root)))
    files = {}
    for path in installed.rglob('*'):
        if not path.is_file() or path.suffix not in ('', '.py'):
            continue
        if not path.suffix:
            with path.open('rb') as stream:
                first = stream.readline(128)
            if not first.startswith(b'#!') or b'python' not in first:
                continue
        digest = source_digest(path)
        matches = candidates.get(digest, set())
        if len(matches) == 1:
            files[str(path.relative_to(installed))] = dict(source=next(iter(matches)), sha256=digest)
    (installed / f'exit-reason-sources-{component}.json').write_text(json.dumps(files, ensure_ascii=False))


def source_mappings(root):
    mappings = {}
    if root:
        for directory in ('install', 'install-portable'):
            for manifest in (Path(root) / directory).rglob('exit-reason-sources-*.json'):
                try:
                    for relative, entry in json.loads(manifest.read_text()).items():
                        path = manifest.parent / relative
                        if path.is_file() and source_digest(path) == entry['sha256']:
                            mappings[str(path)] = entry['source']
                except (OSError, ValueError, KeyError, TypeError):
                    continue
    return mappings
