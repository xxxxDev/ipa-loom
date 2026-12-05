"""The Apps folder: every decrypted IPA still on disk, by app, for a person to browse.

`Apps/<app name>/<file>` is a second name (a hard link) for a run's decrypted output, not a
copy, so it takes no extra space and the run folders stay as recovery and cleanup expect
them. The folder holds nothing of its own: it is rebuilt from the records, and a kept
encrypted download is never listed in it.
"""
import json
import os
import stat

import runtime
from runtime import filename_component


def apps():
    return runtime.ROOT / 'Apps'


def safe(path):
    return runtime.safe(path)


def _regular(path):
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def _source(data):
    """A passed run's decrypted output and its place under Apps, or None."""
    app = data.get('app')
    name = data.get('output_filename')
    version = app.get('CFBundleShortVersionString') if isinstance(app, dict) else None
    run_id = data.get('id')
    if data.get('status') != 'passed' or not all(isinstance(v, str) and v for v in (name, version, run_id)):
        return None
    # The output is named `<app name>_<version>_<label>.ipa`; the folder takes the name.
    cut = name.rfind('_' + filename_component(version) + '_')
    if cut <= 0 or name != os.path.basename(name):
        return None
    source = safe(runtime.ROOT / '.runtime/runs' / run_id / 'output' / name)
    if not _regular(source):
        return None
    return source, safe(apps() / filename_component(name[:cut]) / name)


def link(data):
    """List one run's output under Apps. Returns its path there, or None when there is none."""
    found = _source(data)
    if not found:
        return None
    source, listed = found
    listed.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if listed.is_symlink() or (listed.exists() and not _regular(listed)):
        raise OSError('Unexpected item in the Apps folder: ' + listed.name)
    if listed.exists():
        held = listed.lstat()
        if os.path.samestat(held, source.lstat()):
            return listed
        # The same app and version decrypted again: the name moves to the newer file. Only a
        # name for another run's output is taken away; a file someone put here is left alone.
        if (held.st_dev, held.st_ino) not in _outputs():
            raise OSError('Unexpected item in the Apps folder: ' + listed.name)
        listed.unlink()
    os.link(source, listed)
    return listed


def _outputs():
    """The device and inode of every recorded run's output still on disk."""
    found = set()
    for data in _records():
        source = _source(data)
        if source:
            info = source[0].lstat()
            found.add((info.st_dev, info.st_ino))
    return found


def _records():
    found = []
    folder = safe(runtime.ROOT / 'records')
    for path in folder.glob('*.json') if folder.is_dir() else []:
        try:
            data = json.loads(safe(path).read_text())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get('id') == path.stem:
            found.append(data)
    return sorted(found, key=lambda data: str(data.get('started', '')))


def link_all():
    """List every decrypted output still on disk, oldest first so the newest keeps a name.

    One item that cannot be listed does not stop the rest; the first such error is raised
    once every record has had its turn.
    """
    first = None
    for data in _records():
        try:
            link(data)
        except (OSError, ValueError) as error:
            first = first or error
    if first:
        raise first


def unlink(data):
    """Take one run's output off the Apps folder; call it before the run's files are removed."""
    found = _source(data)
    if not found:
        return
    source, listed = found
    if _regular(listed) and os.path.samestat(listed.lstat(), source.lstat()):
        listed.unlink()
    folder = listed.parent
    if folder.is_dir() and not folder.is_symlink():
        left = [item.name for item in folder.iterdir()]
        if left == ['.DS_Store']:
            (folder / '.DS_Store').unlink()
            left = []
        if not left:
            folder.rmdir()
