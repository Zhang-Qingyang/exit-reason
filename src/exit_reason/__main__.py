import argparse
import json
from pathlib import Path
import sys
import subprocess
import time

from .runtime import Recorder, load_catalog, read_snapshots
from .source import format_location, write_source_map


def main():
    parser = argparse.ArgumentParser(prog='exit-reason')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('setup-checker')
    mapping = sub.add_parser('map-sources')
    mapping.add_argument('--source', action='append', required=True)
    mapping.add_argument('--install', required=True)
    mapping.add_argument('--component', required=True)
    mapping.add_argument('--root', required=True)
    show = sub.add_parser('show')
    show.add_argument('path', type=Path)
    show.add_argument('--json', action='store_true')
    check = sub.add_parser('check')
    check.add_argument('--config', type=Path, required=True)
    check.add_argument('--json', action='store_true')
    check.add_argument('--root', type=Path)
    check.add_argument('--phase', choices=('source', 'all'), default='all')
    check.add_argument('--quiet', action='store_true', help='hide progress on stderr')
    emit = sub.add_parser('emit')
    emit.add_argument('--catalog', required=True)
    emit.add_argument('--directory', required=True)
    emit.add_argument('--component', required=True)
    emit.add_argument('--code', required=True)
    emit.add_argument('--source-file')
    emit.add_argument('--source-line', type=int)
    emit.add_argument('--source-function', default='<shell>')
    execute = sub.add_parser('exec')
    execute.add_argument('--catalog', required=True)
    execute.add_argument('--directory', required=True)
    execute.add_argument('--component', default='deployment')
    execute.add_argument('--code', required=True)
    execute.add_argument('--source-file')
    execute.add_argument('--source-line', type=int)
    execute.add_argument('--source-function', default='<shell>')
    execute.add_argument('argv', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.command == 'map-sources':
        write_source_map(args.source, args.install, args.component, args.root)
        return 0
    if args.command == 'setup-checker':
        from .dev_assets import setup
        print(setup())
        return 0
    if args.command == 'check':
        from .checker import check_project
        started = time.monotonic()
        def progress(message):
            print(f'[exit-reason {time.monotonic() - started:.1f}s] {message}', file=sys.stderr, flush=True)
        issues = check_project(args.config, phase=args.phase, root_override=args.root,
                               progress=None if args.quiet else progress)
        if args.json:
            print(json.dumps(issues, ensure_ascii=False, indent=2))
        else:
            for issue in issues:
                print(f'{issue["file"]}:{issue["line"]}: {issue["rule"]}: {issue["message"]}')
            print(f'exit-reason: {len(issues)} violation(s)')
        return bool(issues)
    if args.command in ('emit', 'exec'):
        catalog = load_catalog(args.catalog)
        if args.code not in catalog:
            parser.error('Unregistered reason')
        recorder = Recorder(catalog, args.component, args.directory)
        argv = args.argv[1:] if args.command == 'exec' and args.argv[:1] == ['--'] else getattr(args, 'argv', [])
        if args.command == 'exec' and not argv:
            parser.error('exec needs a command after --')
        source = (dict(file=args.source_file, line=args.source_line, function=args.source_function)
                  if args.source_file else dict(file='<command line>', line=0, function=args.command))
        recorder.record(args.code, evidence={'argv': argv}, source=source, callers=[])
        result = recorder.flush()
        recorder.close()
        # A diagnostic write failure must never suppress the original action.
        if args.command == 'exec':
            return subprocess.call(argv)
        return 0 if result else 1
    snapshots = read_snapshots(args.path)
    if args.json:
        print(json.dumps(snapshots, ensure_ascii=False, indent=2))
    else:
        for snapshot in snapshots:
            print(f'{snapshot["component"]} instance={snapshot["instance_id"]} pid={snapshot.get("pid", "?")} current={snapshot.get("current_process", False)}')
            if snapshot.get('state'):
                print('  state: ' + json.dumps(snapshot['state'], ensure_ascii=False))
            for event in snapshot['events']:
                print(f'  {event["timestamp"]} [{event["scope"]}/{event["outcome"]}] '
                      f'{event["code"]} subject={event["subject_id"]}: {event["description"]}')
                build = event.get('build', {})
                if build.get('revision'):
                    print(f'    revision={build["revision"]} dirty={build.get("dirty")} root={build.get("root")}')
                for label, location in [('source', event.get('source')), ('exception', event.get('exception_source'))]:
                    if location:
                        print(f'    {label}: {format_location(location)}')
                for location in event.get('callers', []):
                    print(f'    caller: {format_location(location)}')
                if event.get('caused_by'):
                    print(f'    incident={event["incident_id"]} caused_by={event["caused_by"]}')
                if event['evidence']:
                    print('    ' + json.dumps(event['evidence'], ensure_ascii=False))
            if snapshot.get('diagnostic'):
                print('  diagnostic: ' + snapshot['diagnostic'])
    return 0 if snapshots else 1


if __name__ == '__main__':
    sys.exit(main())
