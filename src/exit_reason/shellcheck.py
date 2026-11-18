"""Parse restricted Bash and literal Actions run blocks; unknown syntax fails closed."""
import re
from pathlib import Path


def check_shell(root, config, catalog, report):
    if not config:
        return
    try:
        from tree_sitter import Language, Parser
        import tree_sitter_bash
        import yaml
        import shlex
    except ImportError:
        report(root, 1, 'ER_SHELL', 'Install exit-reason[check] to parse shell sources')
        return
    parser = Parser(Language(tree_sitter_bash.language()))

    def parse(path, source, offset=0):
        tree = parser.parse(source.encode())
        if tree.root_node.has_error:
            report(path, offset + 1, 'ER_PARSE', 'Unsupported or invalid Bash syntax')
            return

        def words_for(node):
            words = []
            for child in node.named_children:
                if child.type in ('command_name', 'word', 'string', 'raw_string', 'concatenation', 'number'):
                    try:
                        parts = shlex.split(child.text.decode())
                        words.append(parts[0] if len(parts) == 1 else child.text.decode())
                    except ValueError:
                        words.append(child.text.decode())
            return words

        def walk(node):
            if node.type == 'command':
                check_command(path, offset + node.start_point.row + 1, words_for(node))
            if node.type == 'heredoc_body':
                statement = node.parent.parent
                command = next((c for c in statement.named_children if c.type == 'command'), None)
                names = words_for(command) if command else []
                if any(n in ('bash', 'sh') for n in names):
                    parse(path, node.text.decode(), offset + node.start_point.row)
                elif not any(n in ('cat', 'printf') for n in names):
                    report(path, offset + node.start_point.row + 1, 'ER_DYNAMIC',
                           'Embedded program needs its own checked source file')
                return
            for child in node.named_children:
                walk(child)
        walk(tree.root_node)

    def check_command(path, line, words):
        if not words:
            return
        permitted = False
        if len(words) >= 4 and words[1:4] == ['-m', 'exit_reason', 'exec']:
            try:
                separator = words.index('--', 4)
                code = words[words.index('--code', 4, separator) + 1]
            except (ValueError, IndexError):
                report(path, line, 'ER_REASON', 'Exit command needs a literal reason and --')
                return
            definition = catalog.get(code)
            if not definition or definition['scope'] != 'process':
                report(path, line, 'ER_REASON', f'Invalid process exit reason: {code}')
            else:
                permitted = True
            words = words[separator + 1:]
        names = [Path(word).name for word in words]
        stopping = (any(n in ('kill', 'killall', 'pkill') for n in names) or
                    ('systemctl' in names and any(w in ('stop', 'restart', 'kill') for w in words)) or
                    (names[0] == 'exit' and words[1:] != ['0']))
        if stopping and not permitted:
            report(path, line, 'ER_UNCONTROLLED', 'Shell termination must consume a reason through exit-reason exec')
        interpreters = ('python', 'python3', 'perl', 'ruby', 'node')
        embedded = names[0] in interpreters and any(w in ('-c', '-e', '--eval') for w in words)
        if names[0] == 'eval' or embedded or (names[0] in ('bash', 'sh') and '-c' in words):
            report(path, line, 'ER_DYNAMIC', 'Dynamic shell evaluation needs an explicit bounded model')
        if words[0].startswith('$') and not (words[0] == '$EXIT_REASON_PYTHON' and words[1:3] == ['-m', 'exit_reason']) and words[0] not in config.get('launchers', []):
            report(path, line, 'ER_DYNAMIC', 'Unresolved shell executable')

    for pattern in config.get('paths', []):
        paths = sorted(root.glob(pattern))
        if not paths:
            report(root, 1, 'ER_SCOPE', f'No shell sources matched {pattern}')
        for path in paths:
            text = path.read_text()
            if path.suffix in ('.yaml', '.yml'):
                try:
                    document = yaml.safe_load(text)
                except yaml.YAMLError as error:
                    report(path, 1, 'ER_PARSE', str(error))
                    continue
                for job in document.get('jobs', {}).values():
                    for step in job.get('steps', []):
                        if 'run' in step:
                            parse(path, step['run'])
            else:
                parse(path, text)
