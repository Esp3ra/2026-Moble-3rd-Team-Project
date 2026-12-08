"""Lifetime links between the business server and the local helpers it launches.

No third-party dependency. A launched AGV adapter watches the server that
started it and closes itself (normal shutdown, no movement) when that server
is gone, even after a forced kill. SSH tunnels carry no device state, so on
Windows they are tied to the server with a kill-on-close job object.
"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path

if os.name == 'nt':
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _SYNCHRONIZE = 0x00100000
    _QUERY_LIMITED = 0x1000
    _WAIT_TIMEOUT = 0x102
    _ACCESS_DENIED = 5


def pid_alive(pid):
    """Best effort. An unreadable process counts as alive (the caller then keeps it)."""
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == 'nt':
        handle = _kernel32.OpenProcess(_SYNCHRONIZE | _QUERY_LIMITED, False, pid)
        if not handle:
            return ctypes.get_last_error() == _ACCESS_DENIED
        try:
            return _kernel32.WaitForSingleObject(handle, 0) == _WAIT_TIMEOUT
        finally:
            _kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class OwnerWatch:
    """Identity of the owner is taken when the adapter starts, so a reused PID
    can never make a stopped server look alive (Windows keeps the handle)."""

    def __init__(self, pid):
        if type(pid) is not int or pid <= 0:
            raise ValueError('A positive owner process ID is required.')
        self.pid, self._handle = pid, None
        if os.name == 'nt':
            handle = _kernel32.OpenProcess(_SYNCHRONIZE | _QUERY_LIMITED, False, pid)
            if not handle:
                raise ProcessLookupError('The owner server is not running.')
            self._handle = handle
        if not self.alive():
            self.close()
            raise ProcessLookupError('The owner server is not running.')

    def alive(self):
        if os.name == 'nt':
            return self._handle is not None and _kernel32.WaitForSingleObject(self._handle, 0) == _WAIT_TIMEOUT
        return pid_alive(self.pid)

    def close(self):
        if os.name == 'nt' and self._handle:
            _kernel32.CloseHandle(self._handle)
        self._handle = None


def owner_record_path(journal):
    return Path(str(journal) + '-owner.json')


def write_owner_record(journal, owner_pid):
    record = {'adapter_pid': os.getpid(), 'owner_pid': owner_pid,
              'started_at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
    owner_record_path(journal).write_text(json.dumps(record), encoding='utf-8')


def read_owner_record(journal):
    try:
        record = json.loads(owner_record_path(journal).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or type(record.get('owner_pid')) is not int or type(record.get('adapter_pid')) is not int:
        return None
    return record


def clear_owner_record(journal):
    record = read_owner_record(journal)
    if record and record['adapter_pid'] == os.getpid():
        try:
            owner_record_path(journal).unlink()
        except OSError:
            pass


class KillOnCloseJob:
    """Windows only: children assigned here end when this server process ends."""

    def __init__(self):
        self._handle = None
        if os.name != 'nt':
            return

        class _Limits(ctypes.Structure):
            _fields_ = [('PerProcessUserTimeLimit', ctypes.c_int64), ('PerJobUserTimeLimit', ctypes.c_int64),
                        ('LimitFlags', wintypes.DWORD), ('MinimumWorkingSetSize', ctypes.c_size_t),
                        ('MaximumWorkingSetSize', ctypes.c_size_t), ('ActiveProcessLimit', wintypes.DWORD),
                        ('Affinity', ctypes.c_size_t), ('PriorityClass', wintypes.DWORD),
                        ('SchedulingClass', wintypes.DWORD)]

        class _IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in (
                'ReadOperationCount', 'WriteOperationCount', 'OtherOperationCount',
                'ReadTransferCount', 'WriteTransferCount', 'OtherTransferCount')]

        class _Extended(ctypes.Structure):
            _fields_ = [('BasicLimitInformation', _Limits), ('IoInfo', _IoCounters),
                        ('ProcessMemoryLimit', ctypes.c_size_t), ('JobMemoryLimit', ctypes.c_size_t),
                        ('PeakProcessMemoryUsed', ctypes.c_size_t), ('PeakJobMemoryUsed', ctypes.c_size_t)]

        _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        _kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        _kernel32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        _kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        handle = _kernel32.CreateJobObjectW(None, None)
        if not handle:
            return
        info = _Extended()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not _kernel32.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            _kernel32.CloseHandle(handle)
            return
        self._handle = handle

    def assign(self, process):
        """Returns True when the child is tied to this server. Failure leaves it running as before."""
        if not self._handle:
            return False
        return bool(_kernel32.AssignProcessToJobObject(self._handle, wintypes.HANDLE(int(process._handle))))
