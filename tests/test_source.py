import json
import os
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from exit_reason import Recorder
from exit_reason.source import project_info, write_source_map, source_mappings

CATALOG = {'STOP': dict(scope='process', outcome='stopped', description='Stop')}


class SourceLocations(unittest.TestCase):
    def test_source_map_handles_renamed_scripts_and_rewritten_shebangs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, installed = root / 'scripts/tool.py', root / 'install/bin/tool'
            source.parent.mkdir()
            installed.parent.mkdir(parents=True)
            source.write_text('#!/usr/bin/env python3\nprint("hello")\n')
            installed.write_text('#!/usr/bin/python3\nprint("hello")\n')
            write_source_map([root / 'scripts'], root / 'install', 'example', root)
            self.assertEqual(source_mappings(root)[str(installed)], 'scripts/tool.py')

    def test_installed_python_maps_to_repository_source_without_source_files_at_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'src/module.py'
            installed = root / 'install/lib/module.py'
            source.parent.mkdir()
            installed.parent.mkdir(parents=True)
            source.write_text('def stop(recorder):\n    return recorder.record("STOP")\n')
            installed.write_bytes(source.read_bytes())
            write_source_map(root / 'src', root / 'install', 'example', root)
            source.unlink()
            (root / 'REVISION').write_text('installed-sha')
            (root / 'catalog.json').write_text(json.dumps(CATALOG))
            module_spec = importlib.util.spec_from_file_location('installed_module', installed)
            module = importlib.util.module_from_spec(module_spec)
            module_spec.loader.exec_module(module)
            recorder = Recorder(root / 'catalog.json', 'test')
            event = module.stop(recorder)
            self.assertEqual(event['source']['relative_file'], 'src/module.py')
            self.assertEqual(event['source']['line'], 2)
            self.assertEqual(event['build']['revision'], 'installed-sha')
            installed.write_text('# changed after installation\n')
            self.assertEqual(source_mappings(root), {})

    def test_source_map_does_not_guess_when_identical_source_candidates_are_ambiguous(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('src/one/module.py', 'src/two/module.py', 'install/lib/module.py'):
                file = root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text('pass\n')
            write_source_map(root / 'src', root / 'install', 'example', root)
            self.assertEqual(source_mappings(root), {})

    def test_same_reason_distinguishes_callers_of_a_shared_exit(self):
        recorder = Recorder(CATALOG, 'test')
        def stop():
            recorder.run('STOP', lambda: None)
        first = sys._getframe().f_lineno + 1
        stop()
        a = recorder.latest()
        second = sys._getframe().f_lineno + 1
        stop()
        b = recorder.latest()
        self.assertEqual(a['source'], b['source'])
        self.assertEqual(a['source']['file'], __file__)
        self.assertEqual(a['callers'][0]['line'], first)
        self.assertEqual(b['callers'][0]['line'], second)
        self.assertNotIn('runtime.py', a['source']['file'])
        self.assertLessEqual(len(a['callers']), 7)

    def test_exception_origin_and_guard_registration_are_distinct(self):
        recorder = Recorder(CATALOG, 'test')
        thrown = sys._getframe().f_lineno + 2
        def fail():
            raise ValueError('bad')
        registered = sys._getframe().f_lineno + 1
        guarded = recorder.guard('STOP', fail, lambda error: None)
        guarded()
        event = recorder.latest()
        self.assertEqual(event['source']['line'], registered)
        self.assertEqual(event['exception_source']['line'], thrown)
        self.assertTrue(event['exception_source']['function'].endswith('fail'))

    def test_caught_exception_origin_is_kept_in_a_later_exit_record(self):
        recorder = Recorder(CATALOG, 'test')
        thrown = sys._getframe().f_lineno + 2
        try:
            raise ValueError('bad')
        except ValueError:
            recorder.run('STOP', lambda: None)
        self.assertEqual(recorder.latest()['exception_source']['line'], thrown)

    def test_build_metadata_uses_release_revision_and_marks_dirty_checkouts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'config').mkdir()
            catalog = root / 'config/catalog.json'
            catalog.write_text(json.dumps(CATALOG))
            (root / 'REVISION').write_text('release-123\n')
            recorder = Recorder(catalog, 'test')
            recorder.record('STOP')
            self.assertEqual(recorder.latest()['build'], dict(root=str(root), revision='release-123', dirty=False))
            (root / 'REVISION').unlink()
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            subprocess.run(['git', '-C', str(root), 'add', 'config'], check=True)
            subprocess.run(['git', '-C', str(root), '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
                            'commit', '-qm', 'Initial catalog'], check=True)
            self.assertFalse(project_info(catalog)['dirty'])
            catalog.write_text('{}')
            self.assertTrue(project_info(catalog)['dirty'])
            self.assertEqual(len(project_info(catalog)['revision']), 40)

    def test_cli_displays_new_locations_and_reads_legacy_events(self):
        with tempfile.TemporaryDirectory() as directory:
            recorder = Recorder(CATALOG, 'test', directory)
            recorder.record('STOP')
            recorder.close()
            result = subprocess.run([sys.executable, '-m', 'exit_reason', 'show', directory],
                                    text=True, capture_output=True, check=True)
            self.assertIn('tests/test_source.py:', result.stdout)
            self.assertIn('revision=', result.stdout)
            path = next(Path(directory).glob('*.json'))
            snapshot = json.loads(path.read_text())
            for key in ('source', 'callers', 'exception_source', 'build'):
                snapshot['events'][0].pop(key)
            path.write_text(json.dumps(snapshot))
            result = subprocess.run([sys.executable, '-m', 'exit_reason', 'show', directory],
                                    text=True, capture_output=True, check=True)
            self.assertIn('STOP', result.stdout)

    def test_native_locations_are_call_sites_and_exception_origins_survive_guards(self):
        import exit_reason
        include = Path(exit_reason.__file__).parent / 'include'
        with tempfile.TemporaryDirectory() as directory:
            source, binary = Path(directory) / 'source.cpp', Path(directory) / 'source'
            source.write_text('''#include <exit_reason.hpp>
#include <stdexcept>
void wrapper(exit_reason::location site = exit_reason::location::current()) {
  exit_reason::context caller(site);
  exit_reason::run("STOP", []{});
}
int main() {
  wrapper();
  auto guarded = exit_reason::guard<>("STOP", [] {
    exit_reason::fail<std::runtime_error>("STOP", "bad");
  }, [](const char*) noexcept { exit_reason::run("STOP", []{}); });
  guarded();
  return exit_reason::result("STOP", 0);
}
''')
            subprocess.run(['c++', '-std=c++17', '-DEXIT_REASON_REVISION="test-sha"',
                            '-I'+str(include), str(source), '-o', str(binary)], check=True, capture_output=True)
            result = subprocess.run([str(binary)], text=True, capture_output=True, check=True)
            self.assertIn(f'source={source}:5', result.stderr)
            self.assertIn(f'caller={source}:8', result.stderr)
            self.assertIn(f'caller={source}:10', result.stderr)
            self.assertIn(f'source={source}:13', result.stderr)
            self.assertIn('status=0', result.stderr)
            self.assertIn('revision=test-sha', result.stderr)
            self.assertNotIn('source='+str(include), result.stderr)

    def test_native_records_from_parallel_threads_do_not_mix_source_fields(self):
        import exit_reason
        include = Path(exit_reason.__file__).parent / 'include'
        with tempfile.TemporaryDirectory() as directory:
            source, binary = Path(directory) / 'parallel.cpp', Path(directory) / 'parallel'
            source.write_text('''#include <exit_reason.hpp>
#include <thread>
int main(){
  auto action=[] {for(int i=0;i<100;++i)exit_reason::record("STOP");};
  std::thread a(action),b(action),c(action); a.join();b.join();c.join();
}
''')
            subprocess.run(['c++', '-std=c++17', '-pthread', '-I'+str(include), str(source), '-o', str(binary)],
                           check=True, capture_output=True)
            result = subprocess.run([str(binary)], check=True, text=True, capture_output=True)
            lines = result.stderr.splitlines()
            self.assertEqual(len(lines), 300)
            for line in lines:
                self.assertEqual(line.count('NAV_EXIT '), 1)
                self.assertIn(f'source={source}:4', line)
                self.assertTrue(line.endswith(' root='), line)

    def test_shell_snapshot_points_to_the_script_call_not_the_sdk(self):
        import exit_reason
        runtime = Path(exit_reason.__file__).with_name('runtime.bash')
        with tempfile.TemporaryDirectory(prefix='exit reason ') as directory:
            root = Path(directory)
            (root / 'catalog.json').write_text(json.dumps(CATALOG))
            script = root / 'source.sh'
            script.write_text(f'''source "{runtime}"
export EXIT_REASON_CATALOG="{root / 'catalog.json'}"
export EXIT_REASON_DIR="{root / 'events'}"
reason_exit STOP 0
''')
            subprocess.run(['bash', str(script)], text=True, capture_output=True, check=True,
                           env=dict(os.environ, PYTHONPATH=str(runtime.parent.parent)))
            snapshot = json.loads(next((root / 'events').glob('*.json')).read_text())
            self.assertEqual(snapshot['events'][0]['source']['file'], str(script))
            self.assertEqual(snapshot['events'][0]['source']['line'], 4)

    def test_cmake_embeds_archive_revision_and_portable_source_paths(self):
        import exit_reason
        package = Path(exit_reason.__file__).resolve().parent
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / '.exit-reason-revision').write_text('archive-sha\n')
            (root / 'main.cpp').write_text('#include <exit_reason.hpp>\nint main(){return exit_reason::result("STOP",0);}\n')
            (root / 'CMakeLists.txt').write_text(f'''cmake_minimum_required(VERSION 3.20)
project(source_test LANGUAGES CXX)
set(Python3_EXECUTABLE "{sys.executable}")
include("{package / 'include/exit_reason.cmake'}")
add_executable(source_test main.cpp)
target_include_directories(source_test PRIVATE "{package / 'include'}")
target_compile_features(source_test PRIVATE cxx_std_17)
''')
            env = dict(os.environ, PYTHONPATH=str(package.parent))
            subprocess.run(['cmake', '-S', str(root), '-B', str(root / 'build')],
                           check=True, capture_output=True, env=env)
            subprocess.run(['cmake', '--build', str(root / 'build'), '-j2'], check=True, capture_output=True)
            result = subprocess.run([str(root / 'build/source_test')], check=True, text=True, capture_output=True)
            self.assertIn('source=main.cpp:2', result.stderr)
            self.assertIn('revision=archive-sha', result.stderr)


if __name__ == '__main__':
    unittest.main()
