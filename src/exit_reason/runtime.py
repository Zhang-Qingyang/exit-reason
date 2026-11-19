"""Bounded in-memory exit events; optional slow sinks run on a separate thread."""
from collections import deque
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import time
import uuid
import sys
import atexit
from functools import wraps
from .source import stack_locations, exception_location, source_context, relative_location, source_mappings


class ReasonError(RuntimeError, ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.source = next(iter(stack_locations(1)), None)


class ReasonOSError(OSError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.source = next(iter(stack_locations(1)), None)


class ReasonExit(SystemExit):
    def __init__(self, reason_id, status):
        super().__init__(status)
        self.reason_id = reason_id
        self.source = next(iter(stack_locations(1)), None)


def load_catalog(path):
    data = json.loads(Path(path).read_text())
    entries = data.get('reasons', data)
    if not isinstance(entries, dict):
        raise ValueError('Reason catalog must be an object')
    for code, entry in entries.items():
        if not code or not isinstance(entry, dict) or not {'scope', 'outcome', 'description'} <= entry.keys():
            raise ValueError(f'Invalid reason definition: {code}')
    return entries


def process_identity(pid):
    try:
        return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def read_snapshots(path):
    path = Path(path)
    files = sorted(path.glob('*.json')) if path.is_dir() else [path]
    snapshots = []
    for file in files:
        try:
            data = json.loads(file.read_text())
            if data.get('schema_version') == 1:
                data['current_process'] = bool(data.get('process_start') and
                                               data['process_start'] == process_identity(data.get('pid')))
                snapshots.append(data)
        except (OSError, ValueError, AttributeError):
            continue
    return snapshots


def json_safe(value, depth=0):
    if depth > 8:
        return '<depth limit>'
    if isinstance(value, dict):
        return {str(k)[:128]: json_safe(v, depth + 1) for k, v in list(value.items())[:128]}
    if isinstance(value, (list, tuple)):
        return [json_safe(v, depth + 1) for v in value[:128]]
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, str):
        return value[:4096]
    return value if value is None or isinstance(value, (bool, int, float)) else '<unsupported evidence>'


class Recorder:
    def __init__(self, catalog, component, directory=None, sink=None, history=32, journal=False, source_root=None):
        self.catalog = load_catalog(catalog) if isinstance(catalog, (str, Path)) else catalog
        self.build = source_context(catalog, source_root)
        self.sources = source_mappings(self.build['root'])
        self.process_start = process_identity(os.getpid())
        self.component = component
        self.journal = journal
        self.journal_position = 0
        self.instance_id = uuid.uuid4().hex
        self.events = deque(maxlen=history)
        self.lock = threading.Lock()
        self.directory = Path(directory) if directory else None
        self.sink = sink
        self.error = None
        self.revision = 0
        self.saved_revision = 0
        self.state = {}
        self.pending = threading.Event()
        self.stopping = threading.Event()
        self.thread = None
        if self.directory or sink or journal:
            self.thread = threading.Thread(target=self._worker, name='exit-reason-writer', daemon=True)
            atexit.register(self.close)
            self.thread.start()

    def record(self, code, *, subject_id='', evidence=None, incident_id=None, caused_by=None,
               source=None, callers=None, exception_source=None):
        # No serializer, logger, filesystem or user callback runs on this path.
        try:
            code = str(getattr(code, 'value', code))
            definition = self.catalog.get(code)
            locations = stack_locations() if source is None else []
            source = source or next(iter(locations), None)
            callers = locations[1:] if callers is None else callers
            if exception_source is None and sys.exc_info()[1] is not None:
                exception_source = exception_location(sys.exc_info()[1])
            event = dict(schema_version=1, event_id=uuid.uuid4().hex, code=code,
                         scope=definition['scope'] if definition else 'unresolved',
                         outcome=definition['outcome'] if definition else 'unresolved',
                         description=definition['description'] if definition else 'Unregistered reason',
                         component=self.component, instance_id=self.instance_id,
                         subject_id=str(subject_id), timestamp=datetime.now(timezone.utc).isoformat(),
                         monotonic_ns=time.monotonic_ns(), evidence=dict(evidence or {}),
                         caused_by=caused_by, source=relative_location(source, self.build['root'], self.sources),
                         callers=[relative_location(site, self.build['root'], self.sources) for site in callers],
                         exception_source=relative_location(exception_source, self.build['root'], self.sources), build=self.build)
            event['incident_id'] = incident_id or event['event_id']
            with self.lock:
                self.events.append(event)
                self.revision += 1
            self.pending.set()
            return event
        except Exception as error:
            self.error = f'Record failed: {type(error).__name__}: {error}'
            return None

    def run(self, code, action, *args, subject_id='', evidence=None, incident_id=None, caused_by=None, **kwargs):
        self.record(code, subject_id=subject_id, evidence=evidence,
                    incident_id=incident_id, caused_by=caused_by)
        return action(*args, **kwargs)

    def guard(self, code, action, on_error):
        registration = stack_locations()
        @wraps(action)
        def guarded(*args, **kwargs):
            try:
                return action(*args, **kwargs)
            except Exception as error:
                try:
                    self.record(code, evidence={'callback': getattr(action, '__qualname__', type(action).__name__),
                                                'error': str(error), 'cause_code': getattr(error, 'code', None)},
                                source=next(iter(registration), None), callers=registration[1:],
                                exception_source=exception_location(error))
                    return on_error(error, *args, **kwargs)
                except Exception as failure:
                    self.record(code, evidence={'handler_error': type(failure).__name__},
                                source=next(iter(registration), None), callers=registration[1:],
                                exception_source=exception_location(failure))
                    return None
        return guarded

    def exception(self, code, message, kind='error'):
        self.record(code, evidence={'message': str(message)})
        if kind == 'exit':
            return ReasonExit(code, message)
        if kind == 'os':
            return ReasonOSError(code, message)
        return ReasonError(code, message)

    def result(self, code, value=None, **context):
        if 'evidence' not in context:
            context['evidence'] = {'return_value': value}
        self.record(code, **context)
        return value

    def snapshot(self):
        with self.lock:
            return dict(schema_version=1, component=self.component, instance_id=self.instance_id,
                        pid=os.getpid(), process_start=self.process_start,
                        events=list(self.events), diagnostic=self.error,
                        state=dict(self.state),
                        revision=self.revision)

    def latest(self):
        with self.lock:
            return dict(self.events[-1]) if self.events else None

    def set_state(self, **state):
        with self.lock:
            if state == self.state:
                return
            self.state = state
            self.revision += 1
        self.pending.set()

    def start_output(self, directory):
        self.directory = Path(directory)
        if not self.thread:
            self.thread = threading.Thread(target=self._worker, name='exit-reason-writer', daemon=True)
            atexit.register(self.close)
            self.thread.start()
        self.pending.set()

    def _save(self, snapshot):
        snapshot = json_safe(snapshot)
        if self.directory:
            self.directory.mkdir(parents=True, exist_ok=True)
            name = ''.join(c if c.isalnum() or c in '-_' else '_' for c in self.component)
            destination = self.directory / f'{name}-{os.getpid()}.json'
            temporary = None
            try:
                with tempfile.NamedTemporaryFile('w', dir=self.directory, delete=False) as output:
                    temporary = Path(output.name)
                    json.dump(snapshot, output, ensure_ascii=False, allow_nan=False)
                    output.write('\n')
                temporary.replace(destination)
            finally:
                if temporary:
                    temporary.unlink(missing_ok=True)
        if self.journal:
            for event in snapshot['events']:
                if event['monotonic_ns'] > self.journal_position:
                    print('NAV_EXIT ' + json.dumps(event, ensure_ascii=False), file=sys.stderr, flush=True)
                    self.journal_position = event['monotonic_ns']
        if self.sink:
            self.sink(snapshot)

    def _worker(self):
        while True:
            self.pending.wait(.1)
            self.pending.clear()
            snapshot = self.snapshot()
            if snapshot['revision'] != self.saved_revision:
                try:
                    self._save(snapshot)
                    self.saved_revision = snapshot['revision']
                    self.error = None
                except Exception as error:
                    self.error = f'Output failed: {type(error).__name__}: {error}'
            if self.stopping.is_set():
                return

    def flush(self, timeout=1.):
        if not self.thread:
            return True
        target = self.snapshot()['revision']
        self.pending.set()
        deadline = time.monotonic() + timeout
        while self.saved_revision < target and time.monotonic() < deadline and not self.error:
            time.sleep(.005)
        return self.saved_revision >= target

    def close(self):
        self.flush()
        atexit.unregister(self.close)
        self.stopping.set()
        self.pending.set()
        if self.thread:
            self.thread.join(timeout=1.)


def project_recorder(file, component):
    configured = os.environ.get('NAV_EXIT_CATALOG') or os.environ.get('EXIT_REASON_CATALOG')
    catalog = configured or next((root / 'config/exit-reasons.json'
                                 for root in Path(file).resolve().parents
                                 if (root / 'config/exit-reasons.json').is_file()), None)
    if catalog is None:
        raise ValueError('Project exit reason catalog not found')
    directory = os.environ.get('NAV_EXIT_DIR') or os.environ.get('EXIT_REASON_DIR')
    return Recorder(catalog, component, directory, journal=True, source_root=file)
