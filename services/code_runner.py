"""Isolated runner for LLM-generated pandas code.

Launched by ``llm_service._safe_exec`` as ``python -I -B code_runner.py`` with a
scrubbed environment, a throw-away working directory and a wall-clock timeout, so
model-written code never runs inside the Flask worker.

Protocol: stdin carries one pickle ``{"code": str, "df": DataFrame, "builtins": [names]}`` that the
parent itself wrote (trusted); stdout carries exactly one JSON envelope built from
the result, never a pickle.  Before the model's code runs, an audit hook is
installed that refuses process creation, network, file writes, reads outside the
Python installation, and unpickling.  That hook is a defence-in-depth layer on top
of the process boundary, not a formally verified sandbox: do not expose the
endpoint to untrusted networks.
"""
import builtins
import io
import json
import os
import pickle
import sys
import sysconfig

try:
    import resource
except ImportError:  # pragma: no cover - non-POSIX
    resource = None

MAX_OUTPUT_ROWS = 50
_DENIED_PREFIXES = (
    'subprocess.', 'socket.', 'ctypes.', 'shutil.', 'pty.', 'webbrowser.',
    'urllib.', 'http.', 'ftplib.', 'smtplib.', 'imaplib.', 'poplib.',
    'telnetlib.', 'nntplib.', 'sqlite3.', 'tempfile.', 'multiprocessing.',
    'gc.', 'pickle.', 'code.', 'winreg.', 'msvcrt.', 'mmap.',
    'signal.', 'fcntl.', 'resource.', 'syslog.', 'readline.', 'zipimport.',
)
_WRITE_FLAGS = (
    os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
)


def _limit_resources():
    if resource is None:
        return
    for name, value in (
        ('RLIMIT_CPU', 10),
        ('RLIMIT_AS', 3 * 1024 ** 3),
        ('RLIMIT_FSIZE', 0),
        ('RLIMIT_CORE', 0),
        ('RLIMIT_NOFILE', 256),
    ):
        limit = getattr(resource, name, None)
        if limit is not None:
            resource.setrlimit(limit, (value, value))


def _readable_roots():
    """Directories the interpreter itself needs to import modules and timezone data."""
    paths = sysconfig.get_paths()
    roots = {sys.prefix, sys.exec_prefix, '/usr/share/zoneinfo', '/etc/localtime'}
    for key in ('stdlib', 'platstdlib', 'purelib', 'platlib'):
        if paths.get(key):
            roots.add(paths[key])
    roots.update(p for p in sys.path if p and os.path.isdir(p))
    roots.update([os.path.realpath(r) for r in roots])
    return tuple(sorted(os.path.normpath(r) for r in roots))


def _install_guard():
    """Install the audit hook. It keeps its state in its own closure/defaults and
    uses no module-level lookups, so code that reaches the ``os``/``builtins``
    module dicts cannot rewire it."""
    roots = _readable_roots()
    cwd = os.getcwd()

    def readable(path, isinstance, str, bytes):
        if isinstance(path, bytes):
            path = path.decode('utf-8', 'surrogateescape')
        if not isinstance(path, str):
            return False
        if not path.startswith('/'):
            path = cwd + '/' + path
        parts = []
        for part in path.split('/'):
            if part == '..':
                if parts:
                    parts.pop()
            elif part not in ('', '.'):
                parts.append(part)
        norm = '/' + '/'.join(parts)
        for root in roots:
            if norm == root or norm.startswith(root + '/'):
                return True
        return False

    def guard(event, args, *, denied=_DENIED_PREFIXES, write_flags=_WRITE_FLAGS,
              readable=readable, blocked=PermissionError, isinstance=isinstance,
              str=str, bytes=bytes):
        if event.startswith(denied) or event == 'object.__setattr__':
            raise blocked('blocked: ' + event)
        if event.startswith('os.'):
            if event in ('os.listdir', 'os.scandir') and args and readable(args[0], isinstance, str, bytes):
                return
            raise blocked('blocked: ' + event)
        if event == 'open':
            path, mode, flags = args
            writing = (flags or 0) & write_flags
            for letter in (mode or ''):
                if letter in 'wax+':
                    writing = True
            if writing or not readable(path, isinstance, str, bytes):
                raise blocked('blocked: open')

    sys.addaudithook(guard)


def _encode(val, np, pd):
    if val is None:
        return {'kind': 'none'}
    if isinstance(val, pd.DataFrame):
        head = val.head(MAX_OUTPUT_ROWS)
        return {
            'kind': 'frame',
            'columns': [c if isinstance(c, str) else str(c) for c in head.columns],
            'rows': json.loads(head.to_json(orient='values', date_format='iso', default_handler=str)),
        }
    if isinstance(val, pd.Series):
        head = val.head(MAX_OUTPUT_ROWS)
        return {
            'kind': 'series',
            'name': None if val.name is None else str(val.name),
            'values': json.loads(head.to_json(orient='values', date_format='iso', default_handler=str)),
        }
    if isinstance(val, np.generic):
        val = val.item()
    if isinstance(val, (bool, int, float, str)):
        return {'kind': 'scalar', 'value': val}
    return {'kind': 'text', 'value': str(val)}


def main():
    sys.dont_write_bytecode = True
    _limit_resources()
    request = pickle.loads(sys.stdin.buffer.read())
    import numpy as np
    import pandas as pd

    code_obj = compile(request['code'], '<llm-code>', 'exec')
    safe_builtins = {name: getattr(builtins, name) for name in request['builtins']}

    namespace = {'df': request['df'], 'pd': pd, 'np': np}
    real_stdout, real_stderr = sys.stdout, sys.stderr
    _install_guard()
    sys.stdout = sys.stderr = io.StringIO()
    try:
        exec(code_obj, {'__builtins__': safe_builtins}, namespace)
        envelope = _encode(namespace.get('result'), np, pd)
    except BaseException as exc:  # noqa: BLE001 - report any failure to the parent
        envelope = {'kind': 'error', 'message': f'{type(exc).__name__}: {exc}'[:300]}
    finally:
        sys.stdout, sys.stderr = real_stdout, real_stderr
    real_stdout.write(json.dumps(envelope))
    real_stdout.flush()


if __name__ == '__main__':
    main()
