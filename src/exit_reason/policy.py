"""Small enforceable rules for exit ownership and callback registration."""
import fnmatch


def boundary_allows(config, effect, function):
    boundaries = config.get('boundaries', {})
    return effect not in boundaries or any(fnmatch.fnmatchcase(function, p) for p in boundaries[effect])


NATIVE_LOW_LEVEL = {
    'syscall', '__syscall', 'dlopen', 'dlmopen', 'dlsym', '__builtin_trap',
    '__builtin_debugtrap', '__builtin_unreachable', 'setjmp', '_setjmp', 'sigsetjmp',
    'longjmp', '_longjmp', 'siglongjmp', 'execl', 'execlp', 'execv', 'execvp', 'execve',
    'fexecve', 'system', 'popen',
    'rethrow_exception', 'throw_with_nested',
}

PYTHON_LOW_LEVEL = {
    'eval', 'exec', 'compile', '__import__', 'builtins.eval', 'builtins.exec',
    'builtins.compile', 'builtins.__import__',
}

PYTHON_REPLACE = {module + '.' + name for module in ('os', 'posix')
                  for name in ('execl', 'execle', 'execlp', 'execlpe', 'execv', 'execve', 'execvp', 'execvpe')}

PYTHON_CALLBACKS = {'create_subscription': 2, 'create_service': 2, 'create_timer': 1,
                    'add_done_callback': 0, 'start_new_thread': 0}


def native_callback_position(called, short):
    if short == 'thread' and called.startswith('std::'):
        return 0
    if short == 'create_subscription':
        return 4 if called == 'rclcpp::create_subscription' else 2
    return {'create_service': 1, 'create_wall_timer': 1, 'create_timer': 3,
            'async_send_request': 1, 'add_on_set_parameters_callback': 0,
            'createSubscription': 2}.get(short)


def guarded_native(cursor, models, function_model):
    from .clangcheck import qualified
    kind = cursor.kind.name
    if kind == 'CALL_EXPR' and cursor.referenced:
        name = qualified(cursor.referenced)
        if name == 'exit_reason::guard' or models.get(name, {}).get('exception_guard'):
            return True
        if name in ('std::forward', 'std::move'):
            return any(guarded_native(c, models, function_model) for c in cursor.get_arguments())
    if kind == 'DECL_REF_EXPR' and cursor.spelling in function_model.get('guarded_parameters', []):
        return True
    if kind in ('UNEXPOSED_EXPR', 'PAREN_EXPR'):
        return any(guarded_native(c, models, function_model) for c in cursor.get_children())
    return False
