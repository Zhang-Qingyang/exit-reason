"""Discover owned sources; newly added files enter the check without a glob edit."""
from dataclasses import dataclass
import fnmatch
from pathlib import Path


@dataclass(frozen=True)
class EmbeddedSource:
    path: Path
    source: str
    line: int

    @property
    def stem(self):
        return self.path.stem + '__inline_' + str(self.line)

    def read_text(self):
        return '\n' * (self.line - 1) + self.source

    def __str__(self):
        return str(self.path)


def owned_sources(root, config):
    result = {'python': set(), 'shell': set(), 'native': set(), 'javascript': set(), 'cmake': set()}
    for directory in config.get('roots', []):
        for path in (root / directory).rglob('*'):
            if not path.is_file() or any(fnmatch.fnmatchcase(str(path), p) for p in config.get('exclude', [])):
                continue
            suffix = path.suffix
            if suffix == '.js':
                result['javascript'].add(path)
            elif suffix == '.cmake' or path.name == 'CMakeLists.txt':
                result['cmake'].add(path)
            elif suffix == '.py':
                result['python'].add(path)
            elif suffix in ('.cpp', '.cc', '.cxx', '.c', '.hpp', '.hxx', '.h', '.hh'):
                result['native'].add(path)
            elif suffix in ('.bash', '.sh', '.yml', '.yaml'):
                if suffix not in ('.yml', '.yaml') or '.github/workflows' in str(path):
                    result['shell'].add(path)
            elif not suffix and path.read_bytes()[:80].startswith(b'#!'):
                first = path.read_bytes().split(b'\n', 1)[0]
                if b'python' in first:
                    result['python'].add(path)
                elif b'bash' in first or first.endswith(b'/sh'):
                    result['shell'].add(path)
    return result
