import json
from pathlib import Path
import tempfile
import threading
import unittest
import subprocess
import sys
import time

from exit_reason import Recorder, ReasonError, read_snapshots

CATALOG = {'STOP': dict(scope='process', outcome='stopped', description='Stop process'),
           'CANCEL': dict(scope='operation', outcome='canceled', description='Cancel operation')}


class Runtime(unittest.TestCase):
    def test_callback_guard_recovers_and_preserves_arguments(self):
        recorder = Recorder(CATALOG, 'test')
        def fail(value):
            raise ValueError('bad data')
        guarded = recorder.guard('STOP', fail, lambda error, value: (str(error), value))
        self.assertEqual(guarded(12), ('bad data', 12))
        self.assertEqual(recorder.latest()['code'], 'STOP')

    def test_callback_guard_contains_handler_errors_and_preserves_interrupts(self):
        recorder = Recorder(CATALOG, 'test')
        def fail(*args):
            raise ValueError('bad data')
        self.assertIsNone(recorder.guard('STOP', fail, fail)())
        self.assertEqual(recorder.latest()['evidence']['handler_error'], 'ValueError')
        def interrupt():
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            recorder.guard('STOP', interrupt, fail)()

    def test_native_guard_contains_standard_and_nonstandard_exceptions(self):
        import exit_reason
        include = Path(exit_reason.__file__).parent / 'include'
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'guard.cpp'
            binary = Path(directory) / 'guard'
            source.write_text('#include <exit_reason.hpp>\n#include <stdexcept>\nint main(){int count=0; auto f=exit_reason::guard<int>("STOP", [](int n)->int{if(n==1)throw std::runtime_error("x"); if(n==2)throw 42; return n;}, [&count](const char*) noexcept {++count; return -1;}); return (f(7)==7 && f(1)==-1 && f(2)==-1 && count==2)?0:1;}\n')
            subprocess.run(['c++','-std=c++17','-I'+str(include),str(source),'-o',str(binary)],check=True,capture_output=True)
            subprocess.run([str(binary)],check=True,capture_output=True)

    def test_gate_records_before_action_and_preserves_result(self):
        recorder = Recorder(CATALOG, 'test')
        def action():
            self.assertEqual(recorder.snapshot()['events'][-1]['code'], 'STOP')
            return 42
        self.assertEqual(recorder.run('STOP', action), 42)

    def test_unknown_reason_does_not_prevent_existing_action(self):
        recorder = Recorder(CATALOG, 'test')
        self.assertEqual(recorder.run('NEW', lambda: 7), 7)
        self.assertEqual(recorder.snapshot()['events'][0]['scope'], 'unresolved')

    def test_output_failure_is_isolated(self):
        def bad(_):
            raise OSError('unwritable')
        recorder = Recorder(CATALOG, 'test', sink=bad)
        try:
            self.assertEqual(recorder.run('STOP', lambda: 5), 5)
            self.assertFalse(recorder.flush())
            self.assertIn('unwritable', recorder.error)
        finally:
            recorder.close()

    def test_snapshot_survives_close_and_handles_nonfinite_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            recorder = Recorder(CATALOG, 'test', directory)
            recorder.record('STOP', evidence={'age': float('inf')})
            recorder.set_state(active_goal=None, last_request={'status': 'REJECTED'})
            self.assertTrue(recorder.flush())
            recorder.close()
            snapshots = read_snapshots(directory)
            self.assertEqual(snapshots[0]['events'][0]['evidence']['age'], 'inf')
            self.assertEqual(snapshots[0]['state']['last_request']['status'], 'REJECTED')
            for file in Path(directory).glob('*.json'):
                json.loads(file.read_text())

    def test_bounded_concurrent_events_and_causal_reference(self):
        recorder = Recorder(CATALOG, 'test', history=8)
        root = recorder.record('STOP', subject_id='request-1')
        recorder.record('CANCEL', incident_id=root['incident_id'], caused_by=root['event_id'])
        self.assertEqual(recorder.snapshot()['events'][0]['code'], 'STOP')
        self.assertEqual(recorder.snapshot()['events'][1]['caused_by'], root['event_id'])
        workers = [threading.Thread(target=lambda: [recorder.record('STOP') for _ in range(30)]) for _ in range(4)]
        for worker in workers: worker.start()
        for worker in workers: worker.join()
        self.assertEqual(len(recorder.snapshot()['events']), 8)
        self.assertEqual(len({event['event_id'] for event in recorder.snapshot()['events']}), 8)

    def test_cli_exec_runs_when_output_cannot_be_written(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            catalog = root / 'catalog.json'
            catalog.write_text(json.dumps(CATALOG))
            blocked = root / 'blocked'
            blocked.write_text('file, not a directory')
            result = subprocess.run([sys.executable, '-m', 'exit_reason', 'exec',
                                     '--catalog', str(catalog), '--directory', str(blocked),
                                     '--code', 'STOP', '--', sys.executable, '-c', 'print("action-ran")'],
                                    text=True, capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), 'action-ran')

    def test_close_drains_events_queued_during_a_previous_write(self):
        with tempfile.TemporaryDirectory() as directory:
            entered, release = threading.Event(), threading.Event()
            def slow(snapshot):
                if snapshot['revision'] == 1:
                    entered.set()
                    release.wait(2)
            recorder = Recorder(CATALOG, 'drain', directory, sink=slow)
            recorder.set_state(ready=True)
            self.assertTrue(entered.wait(1))
            recorder.record('STOP')
            def finish_previous_write():
                time.sleep(.03)
                release.set()
            writer = threading.Thread(target=finish_previous_write)
            writer.start()
            recorder.close()
            writer.join()
            self.assertEqual(read_snapshots(directory)[0]['events'][-1]['code'], 'STOP')

    def test_reason_exit_preserves_original_systemexit_status(self):
        recorder = Recorder(CATALOG, 'exit')
        error = recorder.exception('STOP', 'original startup error', kind='exit')
        self.assertIsInstance(error, SystemExit)
        self.assertEqual(error.code, 'original startup error')
        self.assertEqual(error.reason_id, 'STOP')
        self.assertEqual(recorder.latest()['code'], 'STOP')

    def test_reason_error_preserves_existing_exception_handlers(self):
        error = ReasonError('STOP', 'original message')
        self.assertIsInstance(error, ValueError)
        self.assertIsInstance(error, RuntimeError)
        self.assertEqual(str(error), 'original message')


if __name__ == '__main__':
    unittest.main()
