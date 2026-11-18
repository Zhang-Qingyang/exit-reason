"""Native semantic checks use libclang, never text-search as a parser fallback."""
import hashlib
import fnmatch
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import time
from functools import lru_cache
from .policy import boundary_allows, NATIVE_LOW_LEVEL, native_callback_position, guarded_native


def qualified(cursor):
    names = [cursor.spelling]
    parent = cursor.semantic_parent
    while parent and parent.spelling and parent.kind.name != 'TRANSLATION_UNIT':
        names.append(parent.spelling)
        parent = parent.semantic_parent
    return '::'.join(reversed(names))


def semantic_hash(cursor):
    tokens = [token.spelling for token in cursor.get_tokens() if token.kind.name != 'COMMENT']
    return hashlib.sha256(json.dumps(tokens).encode()).hexdigest()


def walk(cursor):
    yield cursor
    for child in cursor.get_children():
        yield from walk(child)


def walk_context(cursor, ancestors=()):
    yield cursor, ancestors
    for child in cursor.get_children():
        yield from walk_context(child, (cursor,) + ancestors)


@lru_cache(maxsize=16384)
def in_project(filename, root):
    return Path(filename).resolve().is_relative_to(root)


def project_nodes(cursor, root):
    definitions = {'FUNCTION_DECL', 'CXX_METHOD', 'CONSTRUCTOR', 'DESTRUCTOR', 'FUNCTION_TEMPLATE'}
    for child in cursor.get_children():
        file = child.location.file
        if file and not in_project(file.name, root):
            continue
        yield child
        if child.kind.name not in definitions:
            yield from project_nodes(child, root)


def units_for(root, config, report):
    units = list(config.get('units', []))
    if config.get('mdk'):
        from .mdk import units_from_mdk
        try:
            units.extend(units_from_mdk(root, config['mdk']))
        except (OSError, ValueError) as error:
            report(root, 1, 'ER_BUILD_CONFIG', str(error))
    databases = list(config.get('compile_commands', []))
    if config.get('compile_roots'):
        profiles = [(max((p.stat().st_mtime_ns for p in (root / directory).glob('*/compile_commands.json')), default=-1), directory)
                    for directory in config['compile_roots']]
        _, directory = max(profiles)
        databases += [str(Path(directory) / package / 'compile_commands.json') for package in config['packages']]
    for database in databases:
        file = root / database
        if not file.is_file():
            report(file, 1, 'ER_BUILD_CONFIG', 'Missing compilation database')
            continue
        for unit in json.loads(file.read_text()):
            path = Path(unit['file']).resolve()
            if not path.is_relative_to(root):
                continue
            if config.get('include') and not any(fnmatch.fnmatchcase(str(path), pattern) for pattern in config['include']):
                continue
            if any(fnmatch.fnmatchcase(str(path), pattern) for pattern in config.get('exclude', [])):
                continue
            arguments = unit.get('arguments') or shlex.split(unit['command'])
            clean = []
            skip = False
            for argument in arguments[1:]:
                if skip:
                    skip = False
                elif argument in ('-o', '-MF', '-MT', '-MQ'):
                    skip = True
                elif argument not in ('-c', str(path), '-MD', '-MMD', '-MP'):
                    clean.append(argument)
            units.append(dict(file=str(path), arguments=clean, directory=unit['directory'], compiler=arguments[0]))
    return units


def source_header(root, file, config, report):
    for installed, source in config.get('header_roots', {}).items():
        prefix = root / installed
        if file.is_relative_to(prefix):
            candidate = root / source / file.relative_to(prefix)
            if candidate.is_file():
                if candidate.read_bytes() != file.read_bytes():
                    report(candidate, 1, 'ER_BUILD_STALE', 'Installed header differs from source; rebuild before checking')
                return candidate
    return file


def self_gate(ancestors, catalog, qualified_name, config, sink):
    effects = {'shutdown': 'node.shutdown', 'try_shutdown': 'node.shutdown',
               'kill': 'process.signal', 'raise': 'process.signal'}
    required = effects.get(sink, 'process.exit')
    for node in ancestors:
        if node.kind.name != 'CALL_EXPR' or not node.referenced or qualified_name(node.referenced) != 'exit_reason::run':
            continue
        args = list(node.get_arguments())
        tokens = list(args[0].get_tokens()) if args else []
        code = tokens[0].spelling[1:-1] if len(tokens) == 1 and tokens[0].spelling.startswith('"') else None
        if code in catalog:
            definition = catalog[code]
            allowed = {definition['scope'] + '.' + definition['outcome'], *definition.get('effects', [])}
            if required in allowed:
                return True
    return False


def check_c(root, config, catalog, report, expected=(), progress=None):
    if not config:
        if expected:
            report(root, 1, 'ER_COVERAGE', 'Owned native sources have no compiler configuration')
        return
    try:
        from clang.cindex import Index, CursorKind, Diagnostic
    except ImportError:
        report(root, 1, 'ER_CLANG', 'Install exit-reason[check]; native checking was not performed')
        return
    index = Index.create()
    from .dev_assets import directory
    resource = config.get('resource_directory') or str(directory() / 'usr/lib/llvm-18/lib/clang/18')
    if not (Path(resource) / 'include/omp.h').is_file():
        report(root, 1, 'ER_CLANG', 'Run exit-reason setup-checker for pinned Clang 18 builtin/OpenMP headers')
        return
    units = units_for(root, config, report)
    if not units:
        report(root, 1, 'ER_SCOPE', 'No native translation units selected')
        return
    adapters = config.get('adapters', {})
    found = set()
    callback_models = config.get('callback_models', {})
    callback_found = set()
    checked = set()
    sinks = {'exit', '_Exit', '_exit', 'abort', '__assert_fail', '__assert_rtn', '_wassert', 'quick_exit', 'terminate', 'pthread_exit', 'thrd_exit', 'kill', 'raise',
             'shutdown', 'try_shutdown', 'cancel_goal_async', 'cancel_all_goals',
             'canceled', 'terminate_current', 'terminate_all', 'NVIC_SystemReset', 'Error_Handler'}
    sinks.update(config.get('sinks', []))
    protected = config.get('protected_writes', {})
    header_models = []
    for model in config.get('header_models', []):
        file = root / model['file']
        if hashlib.sha256(file.read_bytes()).hexdigest() != model['sha256']:
            report(file, 1, 'ER_MODEL_CHANGED', 'Platform header model requires review')
        replacement = (Path(__file__).parent / 'analysis_headers' / model['sdk_header']
                       if 'sdk_header' in model else root / model['replacement'])
        if hashlib.sha256(replacement.read_bytes()).hexdigest() != model['replacement_sha256']:
            report(replacement, 1, 'ER_MODEL_CHANGED', 'Platform replacement header changed')
        header_models.append((str(file), replacement.read_text()))
    covered = set()
    for position, unit in enumerate(units, 1):
        path = (root / unit['file']).resolve()
        started = time.monotonic()
        label = str(path.relative_to(root)) if path.is_relative_to(root) else str(path)
        if progress:
            progress(f'C/C++ [{position}/{len(units)}] parsing {label}')
        args = list(unit.get('arguments', [])) + list(config.get('analysis_flags', [])) + ['-resource-dir=' + resource,
                                                '-working-directory=' + str(unit.get('directory', root))]
        if unit.get('compiler'):
            builtin = subprocess.check_output([unit['compiler'], '-print-file-name=include'], text=True).strip()
            args += ['-idirafter', builtin]
        try:
            tree = index.parse(str(path), args=args, unsaved_files=header_models)
        except Exception as error:
            report(path, 1, 'ER_CLANG', str(error))
            continue
        if progress:
            progress(f'C/C++ [{position}/{len(units)}] parsed in {time.monotonic() - started:.1f}s; checking {label}')
        covered.add(path)
        for inclusion in tree.get_includes():
            included = source_header(root, Path(inclusion.include.name).resolve(), config, report)
            if included.is_relative_to(root):
                covered.add(included)
        errors = [str(d) for d in tree.diagnostics if d.severity >= Diagnostic.Error]
        if errors:
            report(path, 1, 'ER_PARSE', '\n'.join(errors[:8]))
            continue
        functions = (c for c in project_nodes(tree.cursor, root) if c.kind in
                     (CursorKind.FUNCTION_DECL, CursorKind.CXX_METHOD, CursorKind.CONSTRUCTOR,
                      CursorKind.DESTRUCTOR, CursorKind.FUNCTION_TEMPLATE)
                     and c.is_definition() and c.location.file)
        for function in functions:
            file = source_header(root, Path(function.location.file.name).resolve(), config, report)
            if not file.is_relative_to(root) or any(fnmatch.fnmatchcase(str(file), p) for p in config.get('exclude', [])):
                continue
            identity = (str(file), function.extent.start.offset, qualified(function))
            if identity in checked:
                continue
            checked.add(identity)
            name = qualified(function)
            model = adapters.get(name)
            callback_model = callback_models.get(name)
            if callback_model:
                callback_found.add(name)
                hashes = callback_model.get('sha256', [])
                if isinstance(hashes, str):
                    hashes = [hashes]
                if semantic_hash(function) not in hashes:
                    report(file, function.location.line, 'ER_MODEL_CHANGED', f'Callback effect model requires review: {name}')
            if model:
                found.add(name)
                if semantic_hash(function) != model.get('sha256'):
                    report(file, function.location.line, 'ER_MODEL_CHANGED', f'Native adapter requires review: {name}')
            for node, ancestors in walk_context(function):
                if node.kind == CursorKind.CALL_EXPR:
                    target = node.referenced
                    called = qualified(target) if target else ''
                    short = target.spelling if target else ''
                    arguments = list(node.get_arguments())
                    if called.startswith('exit_reason::') and target.location.file and in_project(target.location.file.name, root):
                        report(file, node.location.line, 'ER_GATE', 'Application declaration cannot impersonate the SDK')
                    if called in ('exit_reason::fail', 'exit_reason::exit_process', 'exit_reason::record', 'exit_reason::run', 'exit_reason::result', 'exit_reason::guard'):
                        values = [t.spelling for t in arguments[0].get_tokens()] if arguments else []
                        code = values[0][1:-1] if len(values) == 1 and values[0].startswith('"') else None
                        parameter = list(function.get_arguments())[model['reason_argument']].spelling if model and 'reason_argument' in model else None
                        propagated = model and values == [parameter] and model.get('reason_kind') == 'catalog_string'
                        if code not in catalog and not propagated:
                            report(file, node.location.line, 'ER_REASON', f'Unregistered/unresolved native reason: {code}')
                        if called == 'exit_reason::exit_process' and code in catalog and 'process.exit' not in catalog[code].get('effects', []):
                            report(file, node.location.line, 'ER_UNCONTROLLED', 'Reason does not permit terminating a process')
                    elif called in adapters:
                        target_model = adapters[called]
                        if 'reason_argument' not in target_model:
                            if not set(target_model.get('effects', [])) <= set((model or {}).get('effects', [])):
                                report(file, node.location.line, 'ER_UNCONTROLLED', f'Internal exit adapter called without a reason: {called}')
                        else:
                            reason_position = target_model['reason_argument']
                            refs = {c.referenced.spelling for c in walk(arguments[reason_position])
                                    if c.kind == CursorKind.DECL_REF_EXPR and c.referenced} if len(arguments) > reason_position else set()
                            if target_model.get('reason_kind') == 'catalog_string':
                                tokens = list(arguments[reason_position].get_tokens()) if len(arguments) > reason_position else []
                                code = tokens[0].spelling[1:-1] if len(tokens) == 1 and tokens[0].spelling.startswith('"') else None
                                if code not in target_model.get('reason_ids', []):
                                    report(file, node.location.line, 'ER_REASON', f'Invalid reason passed to {called}: {code}')
                            else:
                                codes = target_model.get('reason_codes', {})
                                if not refs or not refs <= codes.keys() or not all(codes[v] in catalog for v in refs):
                                    report(file, node.location.line, 'ER_REASON', f'Invalid reason passed to {called}: {sorted(refs)}')
                    elif short in sinks and not self_gate(ancestors, catalog, qualified, config, short) and not ('process.exit' in (model or {}).get('effects', []) or
                            (short in config.get('sinks', []) and 'task.revoked' in (model or {}).get('effects', []))):
                        report(file, node.location.line, 'ER_UNCONTROLLED', f'Native exit outside checked adapter: {called}')
                    elif target and target.kind in (CursorKind.VAR_DECL, CursorKind.PARM_DECL, CursorKind.FIELD_DECL):
                        if short not in (callback_model or {}).get('slots', []):
                            report(file, node.location.line, 'ER_DYNAMIC', f'Indirect native call needs a bounded target model: {name} slot={short}')
                    if short in ('system', 'popen', 'execl', 'execlp', 'execv', 'execvp', 'execve'):
                        report(file, node.location.line, 'ER_DYNAMIC', 'Native command evaluation needs a bounded action model')
                    if config.get('low_level') and short in NATIVE_LOW_LEVEL:
                        report(file, node.location.line, 'ER_LOW_LEVEL', f'Low-level process control is forbidden in application code: {called}')
                    if short in sinks or called == 'exit_reason::exit_process':
                        effect = {'shutdown': 'node.shutdown', 'try_shutdown': 'node.shutdown',
                                  'kill': 'process.signal', 'raise': 'process.signal'}.get(short, 'process.exit')
                        if not boundary_allows(config, effect, name):
                            report(file, node.location.line, 'ER_BOUNDARY', f'{effect} is outside its fixed execution boundary: {name}')
                    callback_position = native_callback_position(called, short) if config.get('callbacks') else None
                    if callback_position is not None and len(arguments) > callback_position and not guarded_native(arguments[callback_position], callback_models, callback_model or {}):
                        report(file, node.location.line, 'ER_CALLBACK', f'Callback must have an exception guard: {called}')
                    if short in ('memcpy', 'memset', 'memmove') and arguments and not model:
                        refs = {c.spelling for c in walk(arguments[0]) if c.kind == CursorKind.MEMBER_REF_EXPR}
                        record = arguments[0].type.get_canonical().spelling
                        if refs & protected.keys() or any(n in record for n in config.get('protected_records', [])):
                            report(file, node.location.line, 'ER_STATE_WRITE', 'Bulk write touches protected state')
                elif node.kind in (CursorKind.DECL_REF_EXPR, CursorKind.MEMBER_REF_EXPR) and node.referenced:
                    reference = node.referenced
                    if config.get('low_level') and reference.spelling in NATIVE_LOW_LEVEL:
                        report(file, node.location.line, 'ER_LOW_LEVEL', f'Low-level control reference is forbidden: {reference.spelling}')
                    dangerous = reference.spelling in sinks or (adapters and qualified(reference) in adapters)
                    if reference.spelling in sinks:
                        effect = {'shutdown': 'node.shutdown', 'try_shutdown': 'node.shutdown',
                                  'kill': 'process.signal', 'raise': 'process.signal'}.get(reference.spelling, 'process.exit')
                        if not boundary_allows(config, effect, name):
                            report(file, node.location.line, 'ER_BOUNDARY', f'{effect} reference is outside its fixed execution boundary: {name}')
                    direct = any(a.kind == CursorKind.CALL_EXPR and a.referenced is not None and a.referenced == reference for a in ancestors
                                 if a.kind in (CursorKind.UNEXPOSED_EXPR, CursorKind.CALL_EXPR))
                    if dangerous and not direct and not model and not self_gate(ancestors, catalog, qualified, config, reference.spelling):
                        report(file, node.location.line, 'ER_UNCONTROLLED', 'Termination callback reference outside exit adapter')
                elif protected and node.kind in (CursorKind.BINARY_OPERATOR, CursorKind.COMPOUND_ASSIGNMENT_OPERATOR):
                    children = list(node.get_children())
                    tokens = [token.spelling for token in node.get_tokens()]
                    refs = {c.spelling for c in walk(children[0]) if c.kind == CursorKind.MEMBER_REF_EXPR} if children else set()
                    for member in refs & protected.keys():
                        if '=' in tokens and any(value in tokens for value in protected[member]) and not model:
                            report(file, node.location.line, 'ER_STATE_WRITE', f'Protected terminal state written: {member}')
                elif node.kind == CursorKind.RETURN_STMT and name in config.get('terminal_entries', []):
                    tagged = any(n.kind == CursorKind.CALL_EXPR and n.referenced and qualified(n.referenced) == 'exit_reason::result' for n in walk(node))
                    if not tagged:
                        report(file, node.location.line, 'ER_RETURN', 'Active task entry return needs a reason-bearing boundary')
                elif node.kind == CursorKind.CXX_THROW_EXPR and list(node.get_children()) and not model:
                    report(file, node.location.line, 'ER_EXCEPTION', 'Explicit native throw needs a reason-bearing boundary')
                elif config.get('low_level') and node.kind.name in ('ASM_STMT', 'GCC_ASM_STMT', 'MS_ASM_STMT'):
                    report(file, node.location.line, 'ER_LOW_LEVEL', 'Inline assembly is forbidden in application code')
        if progress:
            progress(f'C/C++ [{position}/{len(units)}] checked {label} in {time.monotonic() - started:.1f}s')
    # Headers outside every real translation unit are parsed in the nearest
    # package's actual compiler context; unregistered implementation files fail.
    for missing in sorted(set(expected) - covered):
        if missing.suffix in ('.cpp', '.cc', '.cxx', '.c'):
            report(missing, 1, 'ER_COVERAGE', 'Owned implementation has no compilation command')
            continue
        context = next((u for u in units if (root / u['file']).resolve().is_relative_to(missing.parents[1])), None)
        if context is None:
            package = next((part for part in missing.relative_to(root).parts if part not in ('src', 'include')), '')
            context = next((u for u in units if package in Path(u['file']).parts), None)
        if context is None:
            report(missing, 1, 'ER_COVERAGE', 'Owned header has no compiler context')
            continue
        # Reuse the same checker for this extra unit, without recursing coverage
        # or rechecking adapters that belong to other translation units.
        extra = dict(config, units=[dict(context, file=str(missing), arguments=list(context['arguments']) + ['-x', 'c++-header'])],
                     compile_commands=[], compile_roots=[], mdk=None, partial=True)
        check_c(root, extra, catalog, report, progress=progress)
    if config.get('partial'):
        return
    for name in callback_models.keys() - callback_found:
        report(root, 1, 'ER_MODEL', f'Callback model was not checked: {name}')
    for name in adapters.keys() - found:
        report(root, 1, 'ER_MODEL', f'Native adapter was not checked: {name}')
