"""Pinned development headers; no root installation or runtime dependency."""
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import urllib.request


def directory():
    return Path.home() / '.cache/exit-reason/clang-18'


def setup():
    manifest = json.loads(Path(__file__).with_name('dev-assets.json').read_text())
    destination = directory()
    destination.mkdir(parents=True, exist_ok=True)
    receipt = destination / 'manifest.json'
    if receipt.is_file() and json.loads(receipt.read_text()) == manifest:
        return destination / 'usr/lib/llvm-18/lib/clang/18'
    with tempfile.TemporaryDirectory(prefix='exit-reason-headers-') as temporary:
        for index, artifact in enumerate(manifest):
            file = Path(temporary) / f'{index}.deb'
            with urllib.request.urlopen(artifact['url'], timeout=60) as response:
                file.write_bytes(response.read())
            if hashlib.sha256(file.read_bytes()).hexdigest() != artifact['sha256']:
                raise ValueError('Checker header artifact hash mismatch')
            subprocess.run(['dpkg-deb', '-x', str(file), str(destination)], check=True)
    receipt.write_text(json.dumps(manifest))
    return destination / 'usr/lib/llvm-18/lib/clang/18'
