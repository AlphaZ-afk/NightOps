"""Private short-lived-name, durable execution directories for Windows.

The directories are not automatically removed: persisted jobs may need them for
recovery. Their protected DACL grants access to the creating owner only.
"""
import ctypes
import os
from pathlib import Path
import tempfile
import uuid


def filesystem_path(path):
    """Use Win32 extended paths for Python file operations, not Git arguments."""
    path = Path(path).absolute()
    if os.name != 'nt':
        return path
    value = str(path)
    if value.startswith('\\\\?\\'):
        return path
    if value.startswith('\\\\'):
        return Path('\\\\?\\UNC\\' + value[2:])
    return Path('\\\\?\\' + value)


def private_execution_directory(prefix):
    """Create an owner-only directory directly under the resolved user temp root."""
    if os.name != 'nt':
        return Path(tempfile.mkdtemp(prefix=prefix)).resolve()
    from ctypes import wintypes
    root = Path(tempfile.gettempdir()).resolve(strict=True)
    if not root.is_dir() or len(str(root)) > 110:
        raise OSError('Windows user temporary directory is unavailable or too long for Git')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    advapi = ctypes.WinDLL('advapi32', use_last_error=True)
    class SecurityAttributes(ctypes.Structure):
        _fields_ = [('nLength', wintypes.DWORD), ('lpSecurityDescriptor', wintypes.LPVOID),
                    ('bInheritHandle', wintypes.BOOL)]
    convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID),
                        ctypes.POINTER(wintypes.DWORD)]
    convert.restype = wintypes.BOOL
    create = kernel.CreateDirectoryW
    create.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(SecurityAttributes)]
    create.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel.LocalFree.restype = wintypes.HLOCAL
    descriptor = wintypes.LPVOID()
    # Protected ACL: the owner of the newly created directory has full access.
    if not convert('D:P(A;OICI;FA;;;OW)', 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
        for _ in range(10):
            path = root / (prefix + uuid.uuid4().hex[:16])
            if create(str(path), ctypes.byref(attributes)):
                if path.is_symlink() or path.resolve(strict=True).parent != root:
                    raise OSError('Execution directory failed containment validation')
                return path.resolve(strict=True)
            error = ctypes.get_last_error()
            if error != 183:
                raise ctypes.WinError(error)
        raise FileExistsError('Unable to allocate a unique execution directory')
    finally:
        kernel.LocalFree(descriptor)


def validate_execution_directory(path, prefix):
    """Reject redirected, misplaced, or malformed execution-directory mappings."""
    candidate = Path(path)
    root = Path(tempfile.gettempdir()).resolve(strict=True)
    if candidate.is_symlink() or not candidate.is_dir():
        raise ValueError('Execution directory is unavailable or replaced')
    resolved = candidate.resolve(strict=True)
    if (resolved != candidate or resolved.parent != root or
            not resolved.name.startswith(prefix) or
            len(resolved.name) != len(prefix) + 16 or
            any(c not in '0123456789abcdef' for c in resolved.name[len(prefix):])):
        raise ValueError('Invalid execution directory mapping')
    return resolved
