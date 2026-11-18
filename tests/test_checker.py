import ast
import json
from pathlib import Path
import tempfile
import unittest
import subprocess
import sys

from exit_reason.checker import check_project, syntax_hash


class Checker(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.catalog = {'STOP': dict(scope='process', outcome='stopped', description='Stop'),
                        'CANCEL': dict(scope='operation', outcome='canceled', description='Cancel')}
        (self.root / 'catalog.json').write_text(json.dumps(self.catalog))
        self.config = dict(catalog='catalog.json', python=dict(paths=['app.py'], sinks={
            'os.kill': 'process.stopped', 'sys.exit': 'process.stopped',
            '*.cancel_goal_async': 'operation.canceled'}, protected_writes={'self.key': 'task.revoked'}))

    def check(self, source):
        (self.root / 'app.py').write_text(source)
        (self.root / 'check.json').write_text(json.dumps(self.config))
        return check_project(self.root / 'check.json')

    def rules(self, source):
        return {issue['rule'] for issue in self.check(source)}

    def test_direct_and_import_alias_exit(self):
        self.assertIn('ER_UNCONTROLLED', self.rules('from os import kill as k\ndef worker():\n k(123, 9)\n'))

    def test_logging_does_not_authorize_an_exit(self):
        source = "from exit_reason import Recorder\nimport os\nr=Recorder({},'x')\ndef worker():\n r.record('STOP')\n os.kill(123,9)\n"
        self.assertIn('ER_UNCONTROLLED', self.rules(source))

    def test_gate_covers_wrapper_and_preserves_reason(self):
        source = "from exit_reason import Recorder\nimport os\nr=Recorder({},'x')\ndef stop():\n os.kill(123,9)\ndef worker():\n r.run('STOP',stop)\n"
        self.assertEqual(self.check(source), [])

    def test_new_ungated_caller_is_rejected(self):
        source = "from exit_reason import Recorder\nimport os\nr=Recorder({},'x')\ndef stop():\n os.kill(123,9)\ndef a():\n r.run('STOP',stop)\ndef b():\n stop()\n"
        self.assertIn('ER_UNCONTROLLED', self.rules(source))

    def test_wrong_scope_or_unknown_reason_is_rejected(self):
        for code in ('CANCEL', 'UNKNOWN'):
            source = f"from exit_reason import Recorder\nimport os\nr=Recorder({{}},'x')\ndef f():\n r.run('{code}',os.kill,123,9)\n"
            self.assertIn('ER_UNCONTROLLED', self.rules(source))

    def test_protected_write_and_alias_dispatch(self):
        self.assertIn('ER_STATE_WRITE', self.rules('class Peer:\n def clear(self):\n  self.key=None\n'))
        self.assertIn('ER_UNCONTROLLED', self.rules("import os\nk=getattr(os,'kill')\ndef f():\n k(1,9)\n"))
        self.assertIn('ER_DYNAMIC', self.rules('def f(obj,method):\n getattr(obj,method)()\n'))

    def test_program_keyboard_interrupt_is_not_an_external_interrupt(self):
        self.assertIn('ER_PROGRAM_INTERRUPT', self.rules('def f():\n raise KeyboardInterrupt\n'))
        self.assertIn('ER_UNCONTROLLED', self.rules('import os,signal\ndef f():\n os.kill(1,signal.SIGINT)\n'))
        self.assertEqual(self.check('def f():\n try:\n  input()\n except KeyboardInterrupt:\n  pass\n'), [])

    def test_exception_recovered_locally_is_not_process_exit(self):
        self.assertEqual(self.check('def f():\n try:\n  raise ValueError("bad")\n except ValueError:\n  return False\n'), [])
        self.assertIn('ER_EXCEPTION', self.rules('def f():\n raise RuntimeError("quit")\n'))

    def test_reason_error_and_terminal_return(self):
        self.assertEqual(self.check("from exit_reason import ReasonError\ndef f():\n raise ReasonError('CANCEL','bad')\n"), [])
        self.config['python']['terminal_entries'] = ['app.worker']
        self.assertIn('ER_RETURN', self.rules('def worker():\n return 0\n'))
        self.assertEqual(self.check("from exit_reason import Recorder\nr=Recorder({},'x')\ndef worker():\n return r.result('STOP',0)\n"), [])

    def test_adapter_body_is_not_a_blanket_file_exemption(self):
        source = 'import os\ndef native_stop(pid):\n os.kill(pid,9)\n'
        function = ast.parse(source).body[1]
        self.config['python']['adapters'] = {'app.native_stop': dict(effects=['process.stopped'],sha256=syntax_hash(function))}
        self.assertEqual(self.check(source), [])
        self.assertIn('ER_MODEL_CHANGED', self.rules(source.replace('os.kill(pid,9)', 'os.kill(pid,15)')))

    def test_finally_cleanup_does_not_hide_uncontrolled_exit(self):
        source = 'import os\ndef f():\n try:\n  input()\n finally:\n  os.kill(1,9)\n'
        self.assertIn('ER_UNCONTROLLED', self.rules(source))

    def test_higher_order_wrapper_cannot_hide_raw_exit(self):
        source = "import os\ndef invoke(action):\n action(1,9)\ndef f():\n invoke(os.kill)\n"
        self.assertIn('ER_UNCONTROLLED', self.rules(source))

    def test_fake_recorder_does_not_authorize_actions(self):
        source = "import os\nclass Recorder:\n def run(self,reason,action):\n  action(1,9)\nr=Recorder()\ndef f():\n r.run('STOP',os.kill)\n"
        self.assertTrue(self.check(source))

    def test_default_reason_and_conditional_reason(self):
        source = "from exit_reason import Recorder\nimport os\nr=Recorder({},'x')\ndef stop(reason='STOP'):\n r.run(reason,os.kill,1,9)\ndef f(flag):\n stop('STOP' if flag else 'STOP')\n"
        self.assertEqual(self.check(source), [])
        self.assertIn('ER_REASON', self.rules(source.replace("else 'STOP'", "else 'NEW'")))

    def test_data_getattr_is_not_dynamic_dispatch(self):
        self.assertEqual(self.check('def f(data,key):\n return getattr(data,key,None)\n'), [])

    def test_shell_gate_consumes_reason_for_that_command_only(self):
        self.config['python']['paths'] = []
        self.config['shell'] = {'paths':['deploy.sh']}
        (self.root / 'deploy.sh').write_text('python -m exit_reason exec --code STOP -- sudo systemctl stop navigation.service\n')
        self.assertEqual(self.check(''), [])
        with (self.root / 'deploy.sh').open('a') as stream:
            stream.write('sudo systemctl stop localization.service\n')
        self.assertIn('ER_UNCONTROLLED', self.rules(''))

    def test_rethrow_does_not_hide_program_exception(self):
        self.assertIn('ER_EXCEPTION', self.rules('def f():\n try:\n  raise RuntimeError("quit")\n except Exception:\n  raise\n'))

    def test_caught_exception_cannot_smuggle_a_generic_exit(self):
        source = "from exit_reason import Recorder\nimport os\nr=Recorder({},'x')\ndef f():\n try:\n  raise RuntimeError('new condition')\n except Exception:\n  r.run('STOP',os.kill,1,9)\n"
        self.assertIn('ER_EXCEPTION', self.rules(source))

    def test_implicit_terminal_return_is_checked(self):
        self.config['python']['terminal_entries'] = ['app.worker']
        self.assertIn('ER_RETURN', self.rules('def worker():\n pass\n'))

    def test_nested_definition_in_control_block_is_scanned(self):
        self.assertIn('ER_UNCONTROLLED', self.rules('import os\ndef main():\n if True:\n  def nested():\n   os.kill(1,9)\n  nested()\n'))

    def test_dynamic_callable_alias_is_rejected(self):
        self.assertIn('ER_DYNAMIC', self.rules('def f(obj,name):\n action=getattr(obj,name)\n action()\n'))

    def test_signal_bridge_cannot_be_invoked_as_a_program_exit(self):
        self.assertIn('ER_UNCONTROLLED', self.rules('from exit_reason.signals import received_signal\ndef f():\n received_signal(2)\n'))

    def test_external_dependency_model_is_version_locked(self):
        (self.root / 'dependency.lock').write_text('one')
        self.config['external_models'] = [{'file':'dependency.lock','sha256':'invalid'}]
        self.assertIn('ER_MODEL_CHANGED', self.rules(''))

    def test_termination_callback_needs_a_known_consumer(self):
        source = 'import os\ndef f(obj):\n obj.run("STOP",os.kill,1,9)\n'
        self.assertIn('ER_DYNAMIC', self.rules(source))

    def test_unknown_reason_in_lookup_cannot_disappear(self):
        source = "from exit_reason import Recorder\nimport os\nr=Recorder({},'x')\ndef reason(key):\n return {'x':'NEW'}.get(key,'STOP')\ndef f():\n r.run(reason('x'),os.kill,1,9)\n"
        self.assertIn('ER_REASON', self.rules(source))

    def test_terminal_return_reason_must_match_entry_scope(self):
        self.config['python']['terminal_entries'] = {'app.worker':['process.stopped']}
        source = "from exit_reason import Recorder\nr=Recorder({},'x')\ndef worker():\n return r.result('CANCEL',0)\n"
        self.assertIn('ER_RETURN_SCOPE', self.rules(source))

    def test_reflective_state_clear_is_an_exit(self):
        self.config['python']['protected_writes'] = {'*.key':'task.revoked'}
        self.assertIn('ER_STATE_WRITE', self.rules("def f(peer):\n setattr(peer,'key',None)\n"))
        self.assertIn('ER_STATE_WRITE', self.rules("def f(peer):\n peer.__dict__['key']=None\n"))

    def test_builtin_exit_is_not_a_recovery_return(self):
        self.assertIn('ER_UNCONTROLLED', self.rules('def f():\n quit(1)\n'))

    def test_fingerprint_is_stable_across_empty_type_parameter_fields(self):
        node = ast.parse('def f():\n return 1\n').body[0]
        expected = syntax_hash(node)
        if hasattr(node, 'type_params'):
            del node.type_params
        self.assertEqual(syntax_hash(node), expected)

    def test_owned_discovery_checks_a_new_file_without_glob_registration(self):
        self.config['owned'] = {'roots':['src']}
        (self.root / 'src').mkdir()
        (self.root / 'src/new_worker.py').write_text('import os\ndef f():\n os._exit(4)\n')
        self.assertIn('ER_UNCONTROLLED', self.rules(''))

    def test_embedded_python_exit_is_checked(self):
        self.config['shell'] = {'paths':['run.sh']}
        (self.root / 'run.sh').write_text("python3 - <<'PY'\nimport sys\nsys.exit(3)\nPY\n")
        self.assertIn('ER_UNCONTROLLED', self.rules(''))

    def test_reason_status_is_consumed_by_the_return(self):
        self.config['shell'] = {'paths':['run.sh']}
        (self.root / 'run.sh').write_text('return "$(reason_status STOP 3)"\n')
        self.assertEqual(self.check(''), [])
        (self.root / 'run.sh').write_text('reason_status STOP 3\nreturn 3\n')
        self.assertIn('ER_UNCONTROLLED', self.rules(''))

    def test_project_recorder_and_reason_exit_are_checked(self):
        source = "from exit_reason import project_recorder\nr=project_recorder(__file__,'app')\ndef f():\n raise r.exception('STOP','bad',kind='exit')\n"
        self.assertEqual(self.check(source), [])
        self.assertIn('ER_REASON', self.rules(source.replace("'STOP'", "'NEW'")))

    def test_javascript_and_cmake_termination_are_not_silently_omitted(self):
        self.config['owned'] = {'roots':['src']}
        (self.root / 'src').mkdir()
        (self.root / 'src/ui.js').write_text('process.exit(2);')
        (self.root / 'src/CMakeLists.txt').write_text('message(FATAL_ERROR "bad")')
        self.assertIn('ER_UNCONTROLLED', self.rules(''))

    def test_native_gate_consumes_a_reason_at_the_shutdown(self):
        import exit_reason
        include = Path(exit_reason.__file__).parent / 'include'
        self.catalog['STOP']['effects'] = ['node.shutdown']
        (self.root / 'catalog.json').write_text(json.dumps(self.catalog))
        self.config['c'] = {'units':[{'file':'sample.cpp','arguments':['-std=c++17','-I'+str(include)]}]}
        (self.root / 'sample.cpp').write_text('#include <exit_reason.hpp>\nnamespace rclcpp {void shutdown();}\nvoid f(){exit_reason::run("STOP", [] { rclcpp::shutdown(); });}\n')
        self.assertEqual(self.check(''), [])
        (self.root / 'sample.cpp').write_text('namespace rclcpp {void shutdown();}\nvoid f(){rclcpp::shutdown();}\n')
        self.assertIn('ER_UNCONTROLLED', self.rules(''))

    def test_program_assertion_requires_a_reason(self):
        self.assertIn('ER_ASSERT', self.rules('def f():\n assert False\n'))

    def test_raw_exit_callable_cannot_escape_a_factory(self):
        self.assertIn('ER_ESCAPE', self.rules('import os\ndef factory():\n return os._exit\n'))

    def test_native_command_evaluation_is_not_an_exit_bypass(self):
        self.config['c'] = {'units':[{'file':'sample.c','arguments':['-std=c11']}]}
        (self.root / 'sample.c').write_text('#include <stdlib.h>\nvoid f(){system("kill -TERM 123");}\n')
        self.assertIn('ER_DYNAMIC', self.rules(''))

    def test_unreferenced_owned_header_is_still_checked(self):
        self.config['owned'] = {'roots':['src']}
        (self.root / 'src').mkdir()
        (self.root / 'src/sample.cpp').write_text('void f(){}')
        (self.root / 'src/unused.hpp').write_text('#include <cstdlib>\ninline void quit(){std::exit(3);}\n')
        self.config['c'] = {'units':[{'file':'src/sample.cpp','arguments':['-std=c++17']}]}
        self.assertIn('ER_UNCONTROLLED', self.rules(''))

    def test_cli_progress_keeps_json_output_machine_readable(self):
        self.check('')
        command = [sys.executable, '-m', 'exit_reason', 'check', '--config',
                   str(self.root / 'check.json'), '--phase', 'source', '--json']
        result = subprocess.run(command, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout), [])
        self.assertIn('Checking Python', result.stderr)
        self.assertIn('Finished: 0 violation(s)', result.stderr)
        result = subprocess.run(command + ['--quiet'], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout), [])
        self.assertEqual(result.stderr, '')

    def test_external_compilation_units_are_excluded_without_merging_owned_variants(self):
        from exit_reason.clangcheck import units_for
        source = str(self.root / 'owned.cpp')
        entries = [dict(file=file, directory=str(self.root), arguments=['c++', *flags, '-c', file])
                   for file, flags in [(source, []), (source, ['-DOTHER_CONTEXT']), ('/external/library.cpp', [])]]
        (self.root / 'compile_commands.json').write_text(json.dumps(entries))
        units = units_for(self.root, {'compile_commands':['compile_commands.json']}, self.fail)
        self.assertEqual([u['file'] for u in units], [source, source])
        self.assertNotEqual(units[0]['arguments'], units[1]['arguments'])

    def test_owned_native_file_without_compiler_configuration_is_an_error(self):
        self.config['owned'] = {'roots':['src']}
        (self.root / 'src').mkdir()
        (self.root / 'src/new.cpp').write_text('void f(){}')
        self.assertIn('ER_COVERAGE', self.rules(''))

    def test_cli_validation_exit_requires_a_boundary(self):
        self.assertIn('ER_UNCONTROLLED', self.rules("import argparse\ndef f():\n p=argparse.ArgumentParser()\n p.error('bad')\n"))

    def test_valid_reason_does_not_grant_a_new_execution_boundary(self):
        self.config['python']['boundaries'] = {'process.stopped':['app.main']}
        source = "from exit_reason import Recorder\nimport sys\nr=Recorder({},'x')\ndef worker():\n r.run('STOP',sys.exit,1)\n"
        self.assertIn('ER_BOUNDARY', self.rules(source))
        self.assertNotIn('ER_BOUNDARY', self.rules(source.replace('worker()', 'main()')))

    def test_python_thread_requires_a_guard_that_does_not_authorize_raw_exits(self):
        self.config['python']['callbacks'] = True
        source = "from exit_reason import Recorder\nimport threading\nr=Recorder({},'x')\ndef worker():\n pass\ndef error(*args):\n pass\nthreading.Thread(target=worker)\n"
        self.assertIn('ER_CALLBACK', self.rules(source))
        source = source.replace('target=worker', "target=r.guard('STOP',worker,error)")
        self.assertEqual(self.check(source), [])
        self.assertIn('ER_UNCONTROLLED', self.rules(source.replace('def worker():\n pass', 'def worker():\n import sys\n sys.exit(1)')))

    def test_ffi_is_not_a_business_layer_operation(self):
        self.config['python']['low_level'] = True
        self.assertIn('ER_LOW_LEVEL', self.rules('import ctypes\nlib=ctypes.CDLL(None)\n'))

    def test_process_replacement_is_only_a_launch_entrypoint_operation(self):
        self.config['python']['low_level'] = True
        self.config['python']['boundaries'] = {'process.replace':['app.main']}
        source = 'import os\ndef worker():\n os.execv("/bin/true",["true"])\n'
        self.assertIn('ER_BOUNDARY', self.rules(source))
        self.assertNotIn('ER_BOUNDARY', self.rules(source.replace('worker()', 'main()')))

    def test_shell_reason_does_not_authorize_a_new_control_script(self):
        self.config['shell'] = {'paths':['deploy.sh'],'control_paths':[]}
        (self.root / 'deploy.sh').write_text('python -m exit_reason exec --code STOP -- sudo systemctl stop navigation.service\n')
        self.assertIn('ER_BOUNDARY', self.rules(''))
        self.config['shell']['control_paths'] = ['deploy.sh']
        self.assertEqual(self.check(''), [])

    def test_field_specific_effect_survives_publisher_type_resolution(self):
        self.config['python']['sinks']['*.publisher.publish'] = 'operation.canceled'
        self.config['python']['boundaries'] = {'operation.canceled':[]}
        source = "from exit_reason import Recorder\nr=Recorder({},'x')\nclass Worker:\n def __init__(self,node):\n  self.publisher=node.create_publisher()\n def stop(self):\n  r.run('CANCEL',self.publisher.publish)\n"
        self.assertIn('ER_BOUNDARY', self.rules(source))
        self.config['python']['boundaries']['operation.canceled'] = ['app.Worker.stop']
        self.assertEqual(self.check(source), [])

    def test_native_system_call_and_assembly_are_rejected(self):
        self.config['c'] = {'low_level':True,'units':[{'file':'sample.cpp','arguments':['-std=c++17']}]}
        (self.root / 'sample.cpp').write_text('#include <unistd.h>\n#include <sys/syscall.h>\nvoid f(){syscall(SYS_exit_group,73); asm("nop");}\n')
        self.assertIn('ER_LOW_LEVEL', self.rules(''))

    def test_native_shutdown_needs_both_a_reason_and_a_fixed_boundary(self):
        import exit_reason
        include = Path(exit_reason.__file__).parent / 'include'
        self.catalog['STOP']['effects'] = ['node.shutdown']
        (self.root / 'catalog.json').write_text(json.dumps(self.catalog))
        self.config['c'] = {'boundaries':{'node.shutdown':['main']},'units':[{'file':'sample.cpp','arguments':['-std=c++17','-I'+str(include)]}]}
        (self.root / 'sample.cpp').write_text('#include <exit_reason.hpp>\nnamespace rclcpp{void shutdown();}\nvoid worker(){exit_reason::run("STOP", []{rclcpp::shutdown();});}\n')
        self.assertIn('ER_BOUNDARY', self.rules(''))

    def test_native_callback_registration_requires_an_exception_guard(self):
        import exit_reason
        include = Path(exit_reason.__file__).parent / 'include'
        self.config['c'] = {'callbacks':True,'units':[{'file':'sample.cpp','arguments':['-std=c++17','-I'+str(include)]}]}
        source = '#include <exit_reason.hpp>\ntemplate<class F>void create_wall_timer(int,F){}\nvoid f(){create_wall_timer(1, []{});}\n'
        (self.root / 'sample.cpp').write_text(source)
        self.assertIn('ER_CALLBACK', self.rules(''))
        source = source.replace('1, []{}', '1, exit_reason::guard<>("STOP", []{}, [](const char*) noexcept {})')
        (self.root / 'sample.cpp').write_text(source)
        self.assertEqual(self.check(''), [])

    def test_native_and_shell_bypasses(self):
        self.config['python']['paths'] = []
        (self.root / 'sample.c').write_text('#include <stdlib.h>\nvoid task(void){exit(1);}\n')
        self.config['c'] = dict(units=[dict(file='sample.c', arguments=['-std=c11'])])
        self.assertIn('ER_UNCONTROLLED', self.rules(''))
        self.config.pop('c')
        (self.root / 'deploy.sh').write_text('echo reason\nsudo systemctl stop navigation.service\n')
        self.config['shell'] = dict(paths=['deploy.sh'])
        self.assertIn('ER_UNCONTROLLED', self.rules(''))


if __name__ == '__main__':
    unittest.main()
