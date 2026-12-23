"""Private application storage, separate from the source checkout."""
import ctypes
import datetime
import json
import os
from pathlib import Path
import re
import stat

PRODUCT = 'IPA Loom'
CODE_ROOT = Path(__file__).resolve().parents[1]
MARKER = 'ipa-loom-data-v1\n'
CLEAR_EOL = '\x1b[K'  # ANSI: clear from the cursor to the end of the line, so nothing trails


def progress_bar(step, width=10, block=3):
    """An indeterminate progress bar: a moving block. Plain ASCII so every terminal renders it."""
    pos = step % (width - block + 1)
    cells = ['.'] * width
    for i in range(pos, min(pos + block, width)):
        cells[i] = '#'
    return '[' + ''.join(cells) + ']'
raw = os.environ.get('IPA_LOOM_DATA_HOME')
ROOT = Path(raw).expanduser() if raw else Path.home() / 'Library/Application Support' / PRODUCT
if not ROOT.is_absolute():
    raise ValueError('IPA_LOOM_DATA_HOME must be absolute.')
# Normalize spelling without resolving symlinks: those must be rejected.
ROOT = Path(os.path.abspath(ROOT))


def safe(path):
    path = Path(path)
    path.relative_to(ROOT)
    for part in [path, *path.parents]:
        if part.is_symlink():
            raise ValueError('Symlink in private data path.')
    return path


def present(path):
    """Whether anything is at the path, itself and not what a link there points to.

    False only when the system says nothing is there. Every other answer (no permission,
    an I/O error, a parent that is not a folder) is raised: something that could not be
    looked at is not something that is absent, and nothing may be removed, skipped or
    reported as finished on the strength of it.
    """
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def names(folder):
    """The names in a folder, or [] when there is no such folder. A folder that cannot be
    listed raises: pathlib's glob would quietly give nothing instead."""
    try:
        return sorted(os.listdir(folder))
    except FileNotFoundError:
        return []


_RENAME_SWAP, _RENAME_EXCL = 0x2, 0x4
_libc = None


def _renamex(source, target, flags):
    """macOS renamex_np: a rename that the system itself refuses to let replace anything
    (or that exchanges two items), in one step. A check followed by a plain rename would
    leave a moment in which something put at the target is silently replaced."""
    global _libc
    if _libc is None:
        _libc = ctypes.CDLL(None, use_errno=True)
        _libc.renamex_np.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        _libc.renamex_np.restype = ctypes.c_int
    if _libc.renamex_np(os.fsencode(source), os.fsencode(target), flags) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(source), None, str(target))


def move_exclusive(source, target):
    """Move within one volume; fails with FileExistsError when anything is at the target."""
    _renamex(source, target, _RENAME_EXCL)


def exchange(first, second):
    """Swap two existing items of one volume in a single step."""
    _renamex(first, second, _RENAME_SWAP)


def filename_component(value):
    result = re.sub(r'[/\\:\x00-\x1f\x7f]', '-', str(value)).strip(' .')
    if not result:
        raise ValueError('Empty filename component.')
    return result.encode('utf-8')[:80].decode('utf-8', errors='ignore')


def inspect():
    """Validate an existing private root without creating files or changing permissions."""
    safe(ROOT)
    if ROOT in (Path('/'), Path.home(), CODE_ROOT) or ROOT in CODE_ROOT.parents or CODE_ROOT in ROOT.parents:
        raise ValueError('Refusing unsafe data root.')
    if not ROOT.exists():
        return False
    if not ROOT.is_dir() or ROOT.stat().st_uid != os.getuid():
        raise ValueError('Private data root is not owned by this user.')
    if stat.S_IMODE(ROOT.stat().st_mode) & 0o077:
        raise ValueError('Private data root must have mode 700.')
    if safe(ROOT / '.ipa-loom-data').read_text() != MARKER:
        raise ValueError('Unrecognized data root; no files were removed.')
    return True


def ensure():
    os.umask(0o077)
    if not inspect():
        ROOT.mkdir(parents=True, mode=0o700)
        (ROOT / '.ipa-loom-data').write_text(MARKER)
    safe(ROOT / 'records').mkdir(mode=0o700, exist_ok=True)


def request_id():
    """The caller's own label for this invocation, if it gave one: 32 hex digits in
    IPA_LOOM_REQUEST. It is written into the record this invocation creates, so a caller
    such as the Mac app can tell its own result from any other."""
    value = os.environ.get('IPA_LOOM_REQUEST', '')
    return value if re.fullmatch(r'[0-9a-f]{32}', value) else None


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def load_json(text):
    """JSON in which no object names a key twice. With plain JSON the last one would win,
    and a file could say one thing to a person who reads it and another to the engine."""
    def pairs(items):
        found = dict(items)
        if len(found) != len(items):
            raise ValueError('a key is written twice')
        return found
    return json.loads(text, object_pairs_hook=pairs)


def save(path, value):
    """Write a JSON file of the data root, whole or not at all. The folder it goes into is
    opened from the data root down and held, and the file is written through it (see
    pinned.write): a folder exchanged for a link, or moved away, is never written into."""
    import pinned
    safe(path)
    pinned.write(path, json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def directory(path):
    safe(path).mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.is_dir():
        raise ValueError('not a directory')


def load_run(run_id):
    if not re.fullmatch(r'[0-9a-f]{32}', run_id):
        raise ValueError('invalid run ID')
    report = safe(ROOT / 'records' / (run_id + '.json'))
    data = json.loads(report.read_text())
    if data.get('id') != run_id or data.get('schema') != 1:
        raise ValueError('invalid run record')
    return report, data
