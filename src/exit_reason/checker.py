"""Closed-project effect checking. Unknown critical constructs are diagnostics."""
import ast
from collections import defaultdict, deque
from dataclasses import dataclass, field
import fnmatch
import hashlib
import json
from pathlib import Path

from .runtime import load_catalog
from .policy import boundary_allows, PYTHON_LOW_LEVEL, PYTHON_CALLBACKS, PYTHON_REPLACE


def syntax_hash(node):
    def canonical(value):
        if isinstance(value, ast.AST):
            fields = [(name, canonical(item)) for name, item in ast.iter_fields(value)
                      if not (name == 'type_params' and not item)]
            return [type(value).__name__, fields]
        if isinstance(value, list):
            return [canonical(item) for item in value]
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        return repr(value)
    return hashlib.sha256(json.dumps(canonical(node), ensure_ascii=True).encode()).hexdigest()


def spelling(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return spelling(node.value) + '.' + node.attr
    if isinstance(node, ast.Call):
        return spelling(node.func) + '()'
    return '?'


@dataclass
class Function:
    name: str
    path: Path
    node: ast.AST
    owner: str = ''
    imports: dict = field(default_factory=dict)
    aliases: dict = field(default_factory=dict)
    calls: list = field(default_factory=list)
    references: set = field(default_factory=set)
    values: dict = field(default_factory=lambda: defaultdict(list))


class PythonEffects:
    def __init__(self, root, config, catalog, report):
        self.root, self.config, self.catalog, self.report = root, config, catalog, report
        self.functions = {}
        self.classes = {}
        self.fields = {}
        self.reason_fields = defaultdict(set)
        self.reason_returns = defaultdict(set)
        self.adapters = config.get('adapters', {})
        self.sinks = {'sys.exit': 'process.exit', 'os._exit': 'process.exit',
                      'exit': 'process.exit', 'quit': 'process.exit', 'builtins.exit': 'process.exit',
                      'builtins.quit': 'process.exit', 'os.kill': 'process.signal', 'os.killpg': 'process.signal', 'os.abort': 'process.exit',
                      'posix._exit': 'process.exit', 'signal.raise_signal': 'process.signal',
                      '_thread.interrupt_main': 'process.external_signal',
                      '_thread.exit': 'process.exit',
                      'argparse.ArgumentParser.error': 'process.exit', 'argparse.ArgumentParser.exit': 'process.exit',
                      'exit_reason.signals.received_signal': 'process.external_signal'}
        self.sinks.update(config.get('sinks', {}))
        self.entries = set(config.get('entries', []))
        self.current_bindings = {}

    def issue(self, function, node, rule, message):
        self.report(function.path, getattr(node, 'lineno', 1), rule, message)

    def load(self, paths):
        for path in paths:
            try:
                tree = ast.parse(path.read_text(), filename=str(path))
            except (SyntaxError, UnicodeError) as error:
                self.report(path, getattr(error, 'lineno', 1), 'ER_PARSE', str(error))
                continue
            if path.stem == 'exit_reason' or '/exit_reason/' in str(path):
                self.report(path, 1, 'ER_GATE', 'Owned application source cannot impersonate the SDK namespace')
            imports = {}
            for node in self.walk_body(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imports[alias.asname or alias.name.split('.')[0]] = alias.name
                elif isinstance(node, ast.ImportFrom):
                    for alias in node.names:
                        imports[alias.asname or alias.name] = (node.module or '') + '.' + alias.name
            module = path.stem

            def discover(body, prefix, owner='', inherited=None):
                scope_imports = imports if inherited is None else inherited
                for node in body:
                    if isinstance(node, ast.ClassDef):
                        name = prefix + '.' + node.name
                        self.classes[name] = [spelling(base) for base in node.bases]
                        discover(node.body, name, name, scope_imports)
                    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        name = prefix + '.' + node.name
                        local = scope_imports.copy()
                        for item in self.walk_body(node):
                            if isinstance(item, ast.Import):
                                local.update({a.asname or a.name.split('.')[0]: a.name for a in item.names})
                            elif isinstance(item, ast.ImportFrom):
                                local.update({a.asname or a.name: (item.module or '') + '.' + a.name for a in item.names})
                        self.functions[name] = Function(name, path, node, owner, local)
                        discover(node.body, name, inherited=local)
                    else:
                        discover(list(ast.iter_child_nodes(node)), prefix, owner, scope_imports)
            discover(tree.body, module)
            self.functions[module] = Function(module, path, tree, imports=imports)
        for function in self.functions.values():
            for node in self.walk_body(function.node):
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    pairs = []
                    for target in targets:
                        if isinstance(target, (ast.Tuple, ast.List)) and isinstance(node.value, (ast.Tuple, ast.List)):
                            pairs.extend(zip(target.elts, node.value.elts))
                        else:
                            pairs.append((target, node.value))
                    for target, value in pairs:
                        function.aliases[spelling(target)] = value
                        function.values[spelling(target)].append(value)
                        if isinstance(target, ast.Attribute):
                            self.reason_fields['.' + target.attr].update(
                                self.reason_literals(value))
                        if function.owner and spelling(target).startswith('self.'):
                            self.fields[function.owner + '.' + spelling(target)[5:]] = (function, value)
                            self.reason_fields[spelling(target)].update(self.literal_reasons(value))
                if isinstance(node, ast.Return):
                    self.reason_returns[function.name].update(self.reason_literals(node.value))

    @staticmethod
    def walk_body(node):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            yield child
            yield from PythonEffects.walk_body(child)

    def canonical(self, function, node):
        name = spelling(node)
        head, _, tail = name.partition('.')
        if head in function.imports:
            return function.imports[head] + ('.' + tail if tail else '')
        return name

    def resolve(self, function, node, seen=None):
        seen = set() if seen is None else seen
        name = spelling(node)
        if isinstance(node, ast.Name) and '@' + name in self.current_bindings:
            return self.current_bindings['@' + name]
        key = function.name + ':' + name
        if key in seen:
            return set()
        seen = seen | {key}
        module_scope = self.functions.get(function.path.stem)
        parameters = {n.arg for n in function.node.args.args} if hasattr(function.node, 'args') else set()
        if name not in function.aliases and name not in parameters and module_scope and name in module_scope.aliases:
            return self.resolve(function, module_scope.aliases[name], seen)
        if isinstance(node, (ast.Name, ast.Attribute)) and name in function.aliases:
            value = function.aliases[name]
            if value is not node and value is not None:
                resolved = self.resolve(function, value, seen)
                if resolved:
                    return resolved
        if isinstance(node, ast.Call):
            if spelling(node.func) == 'getattr' and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                return {owner + '.' + str(node.args[1].value) for owner in self.resolve(function, node.args[0], seen)}
            if isinstance(node.func, ast.Name) and node.func.id == 'super':
                result = set()
                for base in self.classes.get(function.owner, []):
                    result.update(n for n in self.classes if n.endswith('.' + base))
                return result
            targets = self.resolve(function, node.func, seen)
            if 'exit_reason.project_recorder' in targets or 'exit_reason.runtime.project_recorder' in targets:
                return {'exit_reason.Recorder'}
            return {target for target in targets if target in self.classes} or targets
        if name == 'self' and function.owner:
            return {function.owner}
        if isinstance(node, ast.Attribute):
            result = set()
            for owner in self.resolve(function, node.value, seen):
                target = owner + '.' + node.attr
                if target in self.functions or target in self.classes:
                    result.add(target)
                elif target in self.fields:
                    origin, value = self.fields[target]
                    result.update(self.resolve(origin, value, seen))
                else:
                    for base in self.classes.get(owner, []):
                        for ancestor in self.classes:
                            if ancestor.endswith('.' + base):
                                result.update(self.resolve(function, ast.Attribute(
                                    value=ast.Name(id=ancestor), attr=node.attr), seen))
                    if not result:
                        result.add(target)
            return result or {self.canonical(function, node)}
        canonical = self.canonical(function, node)
        for module, scope in self.functions.items():
            if isinstance(scope.node, ast.Module) and canonical.startswith(module + '.'):
                local = canonical[len(module) + 1:]
                if local in scope.aliases:
                    return self.resolve(scope, scope.aliases[local], seen)
        if canonical in self.functions or canonical in self.classes:
            return {canonical}
        module = function.path.stem
        candidates = {module + '.' + canonical, function.owner + '.' + canonical,
                      function.name.rsplit('.', 1)[0] + '.' + canonical}
        found = candidates & (self.functions.keys() | self.classes.keys())
        if found:
            return found
        imported = {n for n in self.functions.keys() | self.classes.keys()
                    if n.endswith('.' + canonical) or canonical.endswith('.' + n)}
        return imported or {canonical}

    @staticmethod
    def reason_literals(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return {node.value}
        if isinstance(node, ast.IfExp):
            return PythonEffects.reason_literals(node.body) | PythonEffects.reason_literals(node.orelse)
        if isinstance(node, ast.Dict):
            return set().union(*(PythonEffects.reason_literals(value) for value in node.values))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'get':
            return PythonEffects.reason_literals(node.func.value) | (
                PythonEffects.reason_literals(node.args[1]) if len(node.args) > 1 else set())
        return set()

    def literal_reasons(self, node):
        if node is None:
            return set()
        return {n.value for n in ast.walk(node) if isinstance(n, ast.Constant)
                and isinstance(n.value, str) and n.value in self.catalog}

    def reasons(self, function, node, bindings, seen=None):
        if node is None:
            return set()
        seen = set() if seen is None else seen
        key = (function.name, spelling(node) if isinstance(node, (ast.Name, ast.Attribute)) else id(node))
        if key in seen:
            return set()
        seen.add(key)
        if isinstance(node, ast.Constant):
            return {node.value} if isinstance(node.value, str) else set()
        name = spelling(node)
        if name in bindings:
            return bindings[name]
        if isinstance(node, (ast.Name, ast.Attribute)) and name in function.aliases:
            return set().union(*(self.reasons(function, value, bindings, seen)
                                 for value in function.values[name]))
        if isinstance(node, ast.Dict):
            return set().union(*(self.reasons(function, value, bindings, seen) for value in node.values))
        if isinstance(node, ast.Name) and name not in bindings:
            scope = self.functions.get(function.path.stem)
            if scope and name in scope.aliases:
                return self.reasons(scope, scope.aliases[name], bindings, seen)
            canonical = self.canonical(function, node)
            module, _, member = canonical.rpartition('.')
            scope = self.functions.get(module.rsplit('.', 1)[-1])
            if scope and member in scope.aliases:
                return self.reasons(scope, scope.aliases[member], bindings, seen)
        if isinstance(node, ast.IfExp):
            return self.reasons(function, node.body, bindings, seen) | self.reasons(function, node.orelse, bindings, seen)
        if isinstance(node, ast.Attribute):
            return self.reason_fields.get('.' + node.attr, set())
        if isinstance(node, ast.Call):
            result = set()
            for target in self.resolve(function, node.func):
                result.update(self.reason_returns.get(target, set()))
                result.update(self.config.get('reason_results', {}).get(target, []))
            if isinstance(node.func, ast.Attribute) and node.func.attr == 'get':
                result.update(self.reasons(function, node.func.value, bindings, seen))
                if len(node.args) > 1:
                    result.update(self.reasons(function, node.args[1], bindings, seen))
            return result
        return set()

    def sink_effects(self, targets):
        return {effect for pattern, effect in self.sinks.items()
                if any(fnmatch.fnmatchcase(target, pattern) for target in targets)}

    def adapter(self, name):
        return self.adapters.get(name)

    def validate_adapters(self):
        for name, model in self.adapters.items():
            function = self.functions.get(name)
            if function is None:
                self.report(self.root, 1, 'ER_MODEL', f'Adapter not found: {name}')
            elif syntax_hash(function.node) != model.get('sha256'):
                self.issue(function, function.node, 'ER_MODEL_CHANGED', f'Adapter requires review: {name}')

    def check(self):
        self.validate_adapters()
        for name in self.config.get('terminal_entries', []):
            function = self.functions.get(name)
            if not function:
                self.report(self.root, 1, 'ER_SCOPE', f'Terminal entry not found: {name}')
            elif not self.always_ends(function.node.body):
                self.issue(function, function.node, 'ER_RETURN', 'Active entry can fall through without an exit ID')
        incoming = set()
        callbacks = set()
        for function in self.functions.values():
            for node in self.walk_body(function.node):
                if not isinstance(node, ast.Call):
                    continue
                targets = self.resolve(function, node.func)
                incoming.update(targets & self.functions.keys())
                gated = any(t in ('exit_reason.Recorder.run', 'exit_reason.runtime.Recorder.run') for t in targets)
                args = node.args[1:2] if gated else node.args + [kw.value for kw in node.keywords]
                for argument in args:
                    references = self.resolve(function, argument)
                    if gated:
                        incoming.update(references & self.functions.keys())
                    else:
                        callbacks.update(references & self.functions.keys())
        roots = (self.functions.keys() - incoming) | callbacks | self.entries
        work = deque((name, frozenset(), {}) for name in sorted(roots) if name in self.functions)
        visited = set()
        while work:
            name, permits, bindings = work.popleft()
            marker = (name, permits, tuple(sorted((k, tuple(sorted(v))) for k, v in bindings.items())))
            if marker in visited:
                continue
            visited.add(marker)
            function = self.functions[name]
            self.visit(function, function.node, set(permits), bindings, work, top=True)
        # Disconnected recursive components must not disappear from coverage.
        covered = {item[0] for item in visited}
        for name in self.functions.keys() - covered:
            self.visit(self.functions[name], self.functions[name].node, set(), {}, deque(), top=True)

    def always_ends(self, body):
        if not body:
            return False
        node = body[-1]
        if isinstance(node, (ast.Return, ast.Raise)):
            return True
        if isinstance(node, ast.If):
            return self.always_ends(node.body) and self.always_ends(node.orelse)
        if isinstance(node, (ast.With, ast.AsyncWith)):
            return self.always_ends(node.body)
        if isinstance(node, ast.While) and isinstance(node.test, ast.Constant) and node.test.value is True:
            return not any(isinstance(n, ast.Break) for n in ast.walk(node))
        if isinstance(node, ast.Try):
            return self.always_ends(node.finalbody) or (self.always_ends(node.body) and
                    all(self.always_ends(handler.body) for handler in node.handlers))
        return False

    def enqueue(self, function, node, targets, permits, bindings, work):
        for target in targets & self.functions.keys():
            callee = self.functions[target]
            arguments = list(callee.node.args.args) if hasattr(callee.node, 'args') else []
            if arguments and arguments[0].arg in ('self', 'cls'):
                arguments = arguments[1:]
            defaults = list(callee.node.args.defaults) if hasattr(callee.node, 'args') else []
            values = {parameter.arg: self.reasons(callee, value, {})
                      for parameter, value in zip(arguments[-len(defaults):], defaults)} if defaults else {}
            values.update({parameter.arg: self.reasons(function, arg, bindings)
                           for parameter, arg in zip(arguments, node.args)})
            values.update({kw.arg: self.reasons(function, kw.value, bindings)
                           for kw in node.keywords if kw.arg})
            values.update({'@' + parameter.arg: self.resolve(function, arg)
                           for parameter, arg in zip(arguments, node.args)
                           if isinstance(arg, (ast.Name, ast.Attribute, ast.Lambda))})
            work.append((target, frozenset(permits), values))

    def verify_gate(self, function, node, bindings):
        codes = self.reasons(function, node, bindings)
        if not codes or not codes <= self.catalog.keys():
            self.issue(function, node or function.node, 'ER_REASON', f'Unresolved/unregistered exit ID: {sorted(codes)}')
            return set()
        effects = [{self.catalog[code]['scope'] + '.' + self.catalog[code]['outcome'],
                    *self.catalog[code].get('effects', [])} for code in codes]
        return set.intersection(*effects)

    def visit(self, function, node, permits, bindings, work, top=False):
        if not top and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        if top:
            self.current_bindings = bindings
        model = self.adapter(function.name)
        owned = set(model.get('effects', [])) if model else set()
        if isinstance(node, ast.Call):
            targets = self.resolve(function, node.func)
            guards = {'exit_reason.Recorder.guard', 'exit_reason.runtime.Recorder.guard'}
            if targets & guards:
                self.verify_gate(function, node.args[0] if node.args else None, bindings)
                for action in node.args[1:3]:
                    if isinstance(action, ast.Lambda):
                        self.visit(function, action.body, set(), bindings, work)
                    else:
                        synthetic = ast.copy_location(ast.Call(func=action, args=[], keywords=[]), node)
                        self.enqueue(function, synthetic, self.resolve(function, action), set(), bindings, work)
                return
            if self.config.get('low_level') and (targets & PYTHON_LOW_LEVEL or any(t.startswith(('ctypes.', 'cffi.')) for t in targets)):
                self.issue(function, node, 'ER_LOW_LEVEL', 'Dynamic code or native FFI is forbidden in application code')
            if self.config.get('low_level') and targets & PYTHON_REPLACE and not boundary_allows(self.config, 'process.replace', function.name):
                self.issue(function, node, 'ER_BOUNDARY', 'Process replacement is restricted to fixed launch entrypoints')
            if self.config.get('callbacks'):
                name = spelling(node.func).rsplit('.', 1)[-1]
                position = PYTHON_CALLBACKS.get(name)
                callback = next((kw.value for kw in node.keywords if kw.arg == 'callback'), None)
                if callback is None and position is not None and len(node.args) > position:
                    callback = node.args[position]
                if 'threading.Thread' in targets:
                    callback = next((kw.value for kw in node.keywords if kw.arg == 'target'), None)
                    if callback is None and len(node.args) > 1:
                        callback = node.args[1]
                if callback is not None and not (isinstance(callback, ast.Call) and self.resolve(function, callback.func) & guards):
                    self.issue(function, node, 'ER_CALLBACK', 'Callback or thread target must have an exception guard')
            gate = any(t in ('exit_reason.Recorder.run', 'exit_reason.runtime.Recorder.run') for t in targets)
            if gate:
                if len(node.args) < 2:
                    self.issue(function, node, 'ER_GATE', 'Exit boundary needs a reason and an action')
                    return
                allowed = self.verify_gate(function, node.args[0], bindings)
                action = node.args[1]
                synthetic = ast.Call(func=action, args=node.args[2:],
                                     keywords=[kw for kw in node.keywords if kw.arg not in
                                               {'subject_id', 'evidence', 'incident_id', 'caused_by'}])
                ast.copy_location(synthetic, node)
                if isinstance(action, ast.Lambda):
                    self.visit(function, action.body, allowed, bindings, work)
                else:
                    self.visit(function, synthetic, allowed, bindings, work)
                return
            if any(t in ('exit_reason.Recorder.result', 'exit_reason.runtime.Recorder.result',
                         'exit_reason.Recorder.exception', 'exit_reason.runtime.Recorder.exception') for t in targets):
                self.verify_gate(function, node.args[0] if node.args else None, bindings)
            effects = self.sink_effects(targets | {self.canonical(function, node.func)})
            if targets & {'setattr', 'delattr', 'builtins.setattr', 'builtins.delattr'} and len(node.args) > 1:
                member = node.args[1]
                if not isinstance(member, ast.Constant) or not isinstance(member.value, str):
                    self.issue(function, node, 'ER_DYNAMIC', 'Dynamic state mutation needs a bounded model')
                else:
                    for pattern, state_model in self.config.get('protected_writes', {}).items():
                        effect = state_model['effect'] if isinstance(state_model, dict) else state_model
                        if fnmatch.fnmatchcase(spelling(node.args[0]) + '.' + member.value, pattern) and effect not in permits | owned:
                            self.issue(function, node, 'ER_STATE_WRITE', 'Reflective write to protected state')

            for rule in self.config.get('call_rules', []):
                if rule['target'] not in targets:
                    continue
                position = rule.get('argument', 0)
                actual = node.args[position] if len(node.args) > position else None
                if isinstance(actual, ast.Constant) and actual.value == rule['value']:
                    keyword = next((kw.value for kw in node.keywords if kw.arg == rule['keyword']), None)
                    if keyword is None or (isinstance(keyword, ast.Constant) and keyword.value in rule['terminal_values']):
                        effects.add(rule['effect'])
            if targets & {'os.system', 'subprocess.run', 'subprocess.call', 'subprocess.check_call', 'subprocess.Popen'}:
                words = {n.value for n in ast.walk(node.args[0]) if isinstance(n, ast.Constant)
                         and isinstance(n.value, str)} if node.args else set()
                if any('systemctl' in word for word in words) and words & {'stop', 'restart', 'kill'}:
                    effects.add('process.systemctl')
                if any(Path(word).name in ('kill', 'killall', 'pkill') for word in words):
                    effects.add('process.signal')
                if targets == {'os.system'} or any(kw.arg == 'shell' and not (
                        isinstance(kw.value, ast.Constant) and kw.value.value is False) for kw in node.keywords):
                    self.issue(function, node, 'ER_DYNAMIC', 'Shell evaluation needs a bounded command model')

            for target in targets:
                allowed_callers = self.config.get('restricted_calls', {}).get(target)
                if allowed_callers is not None and function.name not in allowed_callers:
                    self.issue(function, node, 'ER_RAW_PROTOCOL', f'Raw protocol operation outside reviewed caller: {target}')
                if self.adapter(target):
                    effects.update(self.adapter(target).get('effects', []))
            if not targets & self.functions.keys():
                for argument in node.args + [kw.value for kw in node.keywords]:
                    if not isinstance(argument, (ast.Name, ast.Attribute)):
                        continue
                    references = self.resolve(function, argument) | {self.canonical(function, argument)}
                    if self.sink_effects(references):
                        self.issue(function, node, 'ER_DYNAMIC', 'Termination callback passed to an unmodeled external call')
                    for reference in references:
                        callback_model = self.adapter(reference)
                        if callback_model and callback_model.get('effects') and not targets & set(callback_model.get('registered_with', [])):
                            self.issue(function, node, 'ER_UNCONTROLLED', f'Exit adapter used as an unapproved callback: {reference}')
            for effect in effects:
                if not boundary_allows(self.config, effect, function.name):
                    self.issue(function, node, 'ER_BOUNDARY', f'{effect} is outside its fixed execution boundary: {function.name}')
            if not effects <= permits | owned:
                self.issue(function, node, 'ER_UNCONTROLLED',
                           f'Exit outside boundary: {sorted(targets)} effects={sorted(effects - permits - owned)}')
            if any(t in ('eval', 'exec', '__import__', 'importlib.import_module') for t in targets):
                self.issue(function, node, 'ER_DYNAMIC', 'Dynamic code cannot be verified')
            if 'getattr' in targets and spelling(node.func) != 'getattr':
                self.issue(function, node, 'ER_DYNAMIC', 'Unresolved callable from dynamic attribute lookup')
            if isinstance(node.func, ast.Call) and spelling(node.func.func) == 'getattr' and (
                    len(node.func.args) < 2 or not isinstance(node.func.args[1], ast.Constant)):
                self.issue(function, node, 'ER_DYNAMIC', 'Dynamic attribute dispatch needs a bounded model')
            if isinstance(node.func, ast.Name) and hasattr(function.node, 'args') and (
                    node.func.id in {p.arg for p in function.node.args.args}) and '@' + node.func.id not in bindings:
                self.issue(function, node, 'ER_DYNAMIC', 'Unresolved callable parameter')
            self.enqueue(function, node, targets, permits, bindings, work)
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                target_name = spelling(target)
                if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Attribute) and target.value.attr == '__dict__' and isinstance(target.slice, ast.Constant):
                    target_name = spelling(target.value.value) + '.' + str(target.slice.value)
                for pattern, model in self.config.get('protected_writes', {}).items():
                    effect = model['effect'] if isinstance(model, dict) else model
                    terminal = not isinstance(model, dict) or (
                        isinstance(node.value, ast.Constant) and node.value.value in model.get('values', []))
                    initializing = getattr(function.node, 'name', '') == '__init__'
                    if terminal and fnmatch.fnmatchcase(target_name, pattern) and not initializing and not boundary_allows(self.config, effect, function.name):
                        self.issue(function, node, 'ER_BOUNDARY', f'{effect} state write is outside its fixed execution boundary: {function.name}')
                    if terminal and fnmatch.fnmatchcase(target_name, pattern) and effect not in permits | owned:
                        if function.node.name != '__init__' if hasattr(function.node, 'name') else True:
                            self.issue(function, node, 'ER_STATE_WRITE', f'Protected state write: {spelling(target)}')
        if isinstance(node, ast.Assert):
            tagged = isinstance(node.msg, ast.Call) and self.resolve(function, node.msg.func) & {
                'exit_reason.Recorder.exception', 'exit_reason.runtime.Recorder.exception'}
            if not tagged:
                self.issue(function, node, 'ER_ASSERT', 'Program assertion needs a reason ID')
        if isinstance(node, ast.Raise) and node.exc is not None:
            exception = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
            name = self.canonical(function, exception)
            if name in ('SystemExit', 'KeyboardInterrupt'):
                self.issue(function, node, 'ER_PROGRAM_INTERRUPT', f'Program-generated {name} is not an external interrupt')
            if name.endswith(('.ReasonError', '.ReasonOSError', '.ReasonExit')) or (
                    isinstance(node.exc, ast.Call) and self.resolve(function, node.exc.func) &
                    {'exit_reason.Recorder.exception', 'exit_reason.runtime.Recorder.exception'}):
                self.verify_gate(function, node.exc.args[0] if node.exc.args else None, bindings)
            elif not self.locally_caught(function, node):
                # External/system exceptions have no explicit Raise AST origin.
                self.issue(function, node, 'ER_EXCEPTION', 'Explicit escaping exception needs a reason ID')
        if isinstance(node, (ast.Return, ast.Yield)) and isinstance(node.value, (ast.Name, ast.Attribute)):
            escaped = self.sink_effects(self.resolve(function, node.value))
            if escaped:
                self.issue(function, node, 'ER_ESCAPE', 'Raw termination callable cannot escape a checked boundary')
        if isinstance(node, ast.Return) and function.name in self.config.get('terminal_entries', []):
            result = isinstance(node.value, ast.Call) and any(t in ('exit_reason.Recorder.result', 'exit_reason.runtime.Recorder.result')
                      for t in self.resolve(function, node.value.func))
            if not result:
                self.issue(function, node, 'ER_RETURN', 'Active entry return needs a reason-bearing result')
            elif isinstance(self.config.get('terminal_entries'), dict):
                required = set(self.config['terminal_entries'][function.name])
                allowed = self.verify_gate(function, node.value.args[0] if node.value.args else None, bindings)
                if not required <= allowed:
                    self.issue(function, node, 'ER_RETURN_SCOPE', 'Return reason does not match this active entry scope')
        for child in ast.iter_child_nodes(node):
            self.visit(function, child, permits, bindings, work)

    def locally_caught(self, function, raised):
        exception = spelling(raised.exc.func if isinstance(raised.exc, ast.Call) else raised.exc)
        for node in self.walk_body(function.node):
            if not isinstance(node, ast.Try) or not any(raised in ast.walk(s) for s in node.body):
                continue
            for handler in node.handlers:
                names = {spelling(n) for n in ast.walk(handler.type)} if handler.type else {'BaseException'}
                if not names & {exception, 'Exception', 'BaseException'}:
                    continue
                for statement in handler.body + node.finalbody:
                    for child in ast.walk(statement):
                        if isinstance(child, ast.Raise):
                            return False
                        if isinstance(child, ast.Call):
                            targets = self.resolve(function, child.func)
                            if self.sink_effects(targets) or any(self.adapter(t) for t in targets) or targets & {
                                    'exit_reason.Recorder.run', 'exit_reason.runtime.Recorder.run'}:
                                return False
                return True
        return False


def check_project(config_path, phase='all', root_override=None, progress=None):
    config_path = Path(config_path).resolve()
    config = json.loads(config_path.read_text())
    root = Path(root_override).resolve() if root_override else (config_path.parent / config.get('root', '.')).resolve()
    issues = []
    seen = set()

    def report(path, line, rule, message):
        item = (str(path), line, rule, message)
        if item not in seen:
            seen.add(item)
            issues.append(dict(zip(('file', 'line', 'rule', 'message'), item)))

    for model in config.get('external_models', []):
        file = root / model['file']
        if not file.is_file() or hashlib.sha256(file.read_bytes()).hexdigest() != model['sha256']:
            report(file, 1, 'ER_MODEL_CHANGED', 'External dependency version/effect model requires review')
    catalog = load_catalog((config_path.parent if config.get('catalog_relative_to_config') else root) / config['catalog'])
    if progress:
        progress('Discovering owned sources')
    from .coverage import owned_sources
    sources = owned_sources(root, config.get('owned', {}))
    python = config.get('python', {})
    paths = {p for pattern in python.get('paths', []) for p in root.glob(pattern) if p.is_file()}
    paths.update(sources['python'])
    excluded = python.get('exclude', [])
    paths = sorted(p for p in paths if not any(fnmatch.fnmatchcase(str(p), pattern) for pattern in excluded))
    if python.get('paths') and not paths:
        report(root, 1, 'ER_SCOPE', 'No Python sources matched')
    from .shellcheck import check_shell
    shell = dict(config.get('shell', {}))
    shell['paths'] = sorted(set(shell.get('paths', [])) | {str(p.relative_to(root)) for p in sources['shell']})
    if progress:
        progress('Checking Shell and embedded Python')
    embedded = check_shell(root, shell, catalog, report) or []
    if progress:
        progress(f'Checking Python ({len(paths)} files, {len(embedded)} embedded programs)')
    checker = PythonEffects(root, python, catalog, report)
    checker.load(paths + embedded)
    checker.check()
    from .syntaxcheck import check_syntax
    if progress:
        progress('Checking JavaScript and CMake')
    check_syntax(sources['javascript'], 'javascript', report)
    check_syntax(sources['cmake'], 'cmake', report)
    if phase == 'all':
        from .clangcheck import check_c
        check_c(root, config.get('c', {}), catalog, report, expected=sources['native'], progress=progress)
    if progress:
        progress(f'Finished: {len(issues)} violation(s)')
    return sorted(issues, key=lambda item: (item['file'], item['line'], item['rule']))
