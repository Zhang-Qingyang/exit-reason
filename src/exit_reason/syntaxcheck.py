"""Parse owned UI and build sources; reject new unreasoned termination forms."""


def check_syntax(paths, language_name, report):
    if not paths:
        return
    try:
        from tree_sitter import Parser, Language
        if language_name == 'javascript':
            import tree_sitter_javascript as grammar
        else:
            import tree_sitter_cmake as grammar
    except ImportError:
        report(next(iter(paths)), 1, 'ER_PARSER', f'Install exit-reason[check] for {language_name}')
        return
    parser = Parser(Language(grammar.language()))
    for path in sorted(paths):
        root = parser.parse(path.read_bytes()).root_node
        if root.has_error:
            report(path, 1, 'ER_PARSE', f'Invalid {language_name} source')
            continue
        def walk(node):
            if language_name == 'javascript':
                if node.type == 'throw_statement':
                    report(path, node.start_point.row + 1, 'ER_EXCEPTION', 'Owned UI throw needs a reason-bearing boundary')
                if node.type == 'member_expression' and node.text.decode() in (
                        'process.exit', 'process.kill', 'process.abort', 'window.close', 'self.close'):
                    report(path, node.start_point.row + 1, 'ER_UNCONTROLLED', 'UI/process termination outside a reason boundary')
            elif node.type == 'normal_command':
                name = node.named_children[0].text.decode().lower()
                arguments = node.named_children[1].text.decode() if len(node.named_children) > 1 else ''
                if name == 'message' and arguments and arguments.split(maxsplit=1)[0] in ('FATAL_ERROR', 'SEND_ERROR'):
                    report(path, node.start_point.row + 1, 'ER_UNCONTROLLED', 'Build termination needs a reason-bearing SDK boundary')
                if name == 'cmake_language' and 'EXIT' in arguments:
                    report(path, node.start_point.row + 1, 'ER_UNCONTROLLED', 'Explicit CMake exit outside reason boundary')
            for child in node.named_children:
                walk(child)
        walk(root)
