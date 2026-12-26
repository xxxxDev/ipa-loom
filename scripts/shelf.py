"""The Apps folder: every decrypted IPA still on disk, by app, for a person to browse.

`Apps/<app name>/<file>` is a second name (a hard link) for a run's decrypted output, not a
copy, so it takes no extra space and the run folders stay as recovery and cleanup expect
them. The folder holds nothing of its own: it is rebuilt from the records, and a kept
encrypted download is never listed in it.

A person may put files of their own there. Nothing here deletes a file because of its name
or because a record says so. A name is taken away only from the one place the engine itself
made for an output, which the record wrote down when the output was listed (or, for a
record of an earlier version, the place worked out from what the record says of the app),
and only while the run's own output file is still on disk to show that the name is a
second name of that very file. No place is guessed from how a file name is spelled. Every
move is one that cannot replace anything, made between folders that are held open and are
still inside the data root (see pinned), never through a link.
"""
import hashlib
import json
import os
import re
import stat
import uuid

import pinned
import runtime
from runtime import filename_component, names

DECISIONS = ('removed', 'kept', 'none')
HEX32 = re.compile(r'[0-9a-f]{32}')


def apps():
    return runtime.ROOT / 'Apps'


def safe(path):
    return runtime.safe(path)


def _seen(path):
    """lstat, or None when there is nothing at the path. Any other failure is raised: an
    item that cannot be looked at is not an item that is absent."""
    try:
        return os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        # Nothing there, or something that is not a folder where the folder would be.
        return None


def _inside(run_id, part, name):
    """What a name in one of a run's folders (`part`: output, encrypted) is, or None when
    there is no such folder or name. It is looked at through folders held open from the
    data root down, never by path: a folder of this user on the way that is closed to its
    owner is opened up for the look and given its mode back."""
    work = pinned.at(runtime.safe(runtime.ROOT / '.runtime/runs' / run_id), repair=True)
    if work is None:
        return None
    with work:
        info = work.find(part)
        if info is None or not stat.S_ISDIR(info.st_mode):
            return None
        with work.open(part, info, repair=True) as folder:
            return folder.find(name)


def _regular(path):
    info = _seen(path)
    return info is not None and stat.S_ISREG(info.st_mode)


def _key(info):
    return (info.st_dev, info.st_ino)


def _single(name):
    return isinstance(name, str) and bool(name) and name not in ('.', '..') and '/' not in name and '\x00' not in name


def _output(data):
    """Where a passed run's decrypted output is kept, or None. This does not depend on what
    the record says of the app: a record whose details no longer agree with its file still
    leads to the file."""
    name, run_id = data.get('output_filename'), data.get('id')
    if data.get('status') != 'passed' or not (isinstance(run_id, str) and HEX32.fullmatch(run_id) and _single(name)):
        return None
    # The way down to the run's folder is looked at here; what is inside it (its output
    # folder, the file) is only ever reached through folders held open, which take no link
    # and can look into a folder that is closed to its owner.
    return safe(runtime.ROOT / '.runtime/runs' / run_id) / 'output' / name


def _listed_at(data):
    """The place under Apps the engine listed this run's output at, as the record wrote it
    down when it did: (folder, name), or None."""
    at = data.get('listed_at')
    if isinstance(at, dict) and _single(at.get('folder')) and _single(at.get('name')):
        return at['folder'], at['name']
    return None


def _place(data):
    """Where a passed run's decrypted output belongs and its place under Apps, or None. The
    place the record wrote down when the output was listed stands, whatever the record says
    of the app by now: a record whose details were changed since does not move the listing
    to another folder, and a name found there is not taken for one the engine made. A
    record that wrote no place down (not listed yet, or an earlier version's), or whose
    written place names another file than its output, has its folder worked out from what
    it says of the app; a deletion does not take a name on that second ground (`_places`)."""
    app, source = data.get('app'), _output(data)
    if source is None:
        return None
    name = source.name
    at = _listed_at(data)
    if at and at[1] == name:
        return source, safe(apps() / at[0] / name)
    version = app.get('CFBundleShortVersionString') if isinstance(app, dict) else None
    # The output is named `<app name>_<version>_<label>.ipa`; the folder takes the name.
    cut = name.rfind('_' + filename_component(version) + '_') if isinstance(version, str) and version else -1
    if cut > 0:
        return source, safe(apps() / filename_component(name[:cut]) / name)
    return None


def _places(data, name):
    """The one place under Apps where the engine listed this run's output under `name`: the
    place the record wrote down when it did, and only for a record that wrote none down (an
    earlier version's) the place worked out from what it says of the app. A record that
    wrote its place down and no longer agrees with it about the app does not thereby name a
    second place, and one whose written place names another file than its output names no
    place at all: any other folder is a person's, and so is what is in it, whatever it is
    called and whatever file it is a name of. What cannot be told is kept and said."""
    at = _listed_at(data)
    if at and at[1] != name:
        return []
    found = _place(data)
    return [(found[1].parent.name, name)] if found and found[1].name == name else []


BAD = object()


def _recorded(data, field='output_file'):
    """What the record wrote down about a file when it made it, as (device, file number);
    None for a record of a version that did not write it down; BAD when the record has the
    field and it does not say that. A damaged field is not the same as none: it is never a
    reason to fall back to a guess."""
    if field not in data:
        return None
    item = data[field]
    if isinstance(item, dict) and type(item.get('device')) is int and type(item.get('inode')) is int:
        return (item['device'], item['inode'])
    return BAD


def identity(path):
    """What a run writes down about a file it has just made (see `_recorded`)."""
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode):
        raise OSError('not a regular file: ' + str(path))
    return {'device': info.st_dev, 'inode': info.st_ino}


def _strays(data):
    """The file numbers of what the record says arrived in the run's holding folder in
    place of the run's own file: taken out of Apps, and not the run's."""
    found = set()
    for item in data.get('unlisting') or []:
        arrived = item.get('arrived') if isinstance(item, dict) else None
        if isinstance(arrived, list) and len(arrived) == 2 and all(type(n) is int for n in arrived):
            found.add(arrived[0])
    return found


def _own(data):
    """The run's own decrypted output as it is on disk now: (key, name), or None.

    It is looked for in the run's output folder, reached without a link, and not worked out
    from what the record says of the app or of how the run ended, which may no longer agree
    with the file. A run's output folder holds one file. It is the very file the record
    wrote down when it has done so. A record that wrote nothing down (an earlier version's)
    is held to what the first attempt to delete the run wrote down about the file, once
    there was one; before that, the run's file is the only regular file there, or among
    several the one under the recorded name. Nothing else makes a file the run's: a record
    whose note about its file is damaged, or disagrees with what a deletion wrote down, has
    no file of its own; a file that the record says was taken out of Apps in place of the
    run's file is never the run's, wherever it is now; a second file put into the folder
    does not become the run's. A look that fails raises."""
    run_id = data.get('id')
    if not (isinstance(run_id, str) and HEX32.fullmatch(run_id)):
        return None
    recorded = _recorded(data)
    if recorded is BAD:
        return None
    noted = _noted(data) or None
    if noted is not None and recorded is not None and recorded not in noted:
        return None
    folder = pinned.at(_work(run_id) / 'output', repair=True)
    if folder is None:
        return None
    found, strays = {}, _strays(data)
    with folder:
        for name in folder.names():
            info = folder.find(name)
            if info is not None and stat.S_ISREG(info.st_mode) and info.st_ino not in strays:
                found[name] = _key(info)
    name = data.get('output_filename')
    if recorded is not None:
        found = {item: what for item, what in found.items() if what == recorded}
    elif noted is not None:
        found = {item: what for item, what in found.items() if what in noted}
    if len(found) == 1:
        name = next(iter(found))
    return (found[name], name) if isinstance(name, str) and name in found else None


def own(data):
    """The run's own output file on disk now: ((device, inode), name), or None."""
    return _own(data)


def _encrypted(data):
    """The key of the run's kept encrypted download, or None."""
    name, run_id = data.get('encrypted_filename'), data.get('id')
    if not (_single(name) and isinstance(run_id, str) and HEX32.fullmatch(run_id)):
        return None
    info = _inside(run_id, 'encrypted', name)
    return _key(info) if info is not None else None


def _source(data):
    """A passed run's decrypted output still on disk and its place under Apps, or None. A
    file that cannot be looked at raises: it is not treated as a run without output."""
    found, own = _place(data), _own(data)
    return found if found and own and own[1] == found[0].name else None


def _note_listing(data, listed):
    """Write into the run's record where its output is listed, once: that place, and not a
    guess from the file's name, is where a later deletion takes the name away again."""
    place = {'folder': listed.parent.name, 'name': listed.name}
    if data.get('listed_at') != place:
        data['listed_at'] = place
        runtime.save(safe(runtime.ROOT / 'records' / (data['id'] + '.json')), data)


def _unmake(there, name, origin, source):
    """Take away a name this listing has just made, but only when it is what was made: a
    second name of whatever is at the output's name now. A file of its own that came to be
    at the name is not a name that was made here, and is left where it is."""
    made, now = there.find(name), origin.find(source)
    if made is not None and now is not None and stat.S_ISREG(made.st_mode) and _key(made) == _key(now) \
            and made.st_nlink > 1:
        return there.discard(name, pinned.key(made))
    return made is None


class Altered(OSError):
    """A run's output no longer holds what the run verified."""


def _holds(origin, name, key, data):
    """Whether the run's output still holds what its record wrote down when it was verified:
    the very file, of that size, with that SHA-256, read through the held-open folder and
    one descriptor. A record of an earlier version wrote neither down and is taken as it
    is. This is asked only when a name is about to be made for the file under Apps, not
    each time an existing name is looked at."""
    noted = data.get('output_file')
    if not isinstance(noted, dict):
        return True
    size, digest = noted.get('size'), noted.get('sha256')
    if size is None and digest is None:
        return True
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=origin.fd)
    with os.fdopen(descriptor, 'rb') as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or _key(info) != key:
            return False
        if size is not None and (type(size) is not int or info.st_size != size):
            return False
        if digest is not None:
            found = hashlib.sha256()
            for block in iter(lambda: source.read(1 << 20), b''):
                found.update(block)
            if found.hexdigest() != digest:
                return False
    return True


def link(data):
    """List one run's output under Apps. Returns its path there, or None when there is none.
    A name is made only for a file that still holds what the run verified: the very file
    the record wrote down, written over or emptied since, is not listed and raises."""
    found, own = _place(data), _own(data)
    if not found or not own or own[1] != found[0].name:
        return None
    source, listed = found
    unexpected = OSError('Unexpected item in the Apps folder: ' + listed.name)
    same = OSError('The decrypted output of run ' + data['id'] + ' is the same file as its encrypted original; '
                   'it was not listed in the Apps folder.')
    changed = OSError('The output of run ' + data['id'] + ' changed while it was being listed, so it was not '
                      'listed in the Apps folder. Check ' + str(source) + ' and ' + str(listed) + '.')
    if _encrypted(data) == own[0]:
        # One file under both names: what is in the output folder is the encrypted download.
        raise same
    there, origin = pinned.at(listed.parent, create=True), pinned.at(source.parent)
    if origin is None:
        there.close()
        return None
    altered = Altered('The output of run ' + data['id'] + ' no longer holds what was verified (its size or contents '
                      'changed since), so it was not listed in the Apps folder. It was left where it is: ' + str(source)
                      + '. Delete that run, or put the verified file back.')
    with there, origin:
        held = there.find(listed.name)
        if (held is None or (stat.S_ISREG(held.st_mode) and _key(held) != own[0])) \
                and not _holds(origin, source.name, own[0], data):
            raise altered
        if held is None:
            try:
                pinned.link(origin, source.name, there, listed.name)
            except FileExistsError:
                raise unexpected
            made = there.find(listed.name)
            if made is None or not stat.S_ISREG(made.st_mode) or _key(made) != own[0]:
                # The output was exchanged between the look and the link, or the name just
                # made was replaced. Only a name this call made is taken away again; a file
                # of its own at that name is not touched.
                _unmake(there, listed.name, origin, source.name)
                raise changed
            if _encrypted(data) == own[0]:
                _unmake(there, listed.name, origin, source.name)
                raise same
            _note_listing(data, listed)
            return listed
        if not stat.S_ISREG(held.st_mode):
            raise unexpected
        if _key(held) == own[0]:
            _note_listing(data, listed)
            return listed
        # The same app and version decrypted again: the name moves to the newer file. Only a
        # name for another run's output is taken away; a file someone put here is left alone.
        if _key(held) not in _outputs():
            raise unexpected
        # The two are exchanged in one step and what came out is looked at afterwards, so a
        # file put at this name after the look above is handed back instead of being lost.
        # A name is then removed only from the very file it is known to be.
        fresh = '.' + listed.name + '.' + uuid.uuid4().hex + '.tmp'
        left = OSError('Listing ' + listed.name + ' did not finish, and ' + str(listed.with_name(fresh)) + ' is not the '
                       'file that was put there. It was kept; check it and move or remove it yourself.')
        pinned.link(origin, source.name, there, fresh)
        ours = there.find(fresh)
        if ours is None or not stat.S_ISREG(ours.st_mode) or _key(ours) != own[0] or _encrypted(data) == own[0]:
            # What was linked is not the run's verified output: it does not take the name.
            if not _unmake(there, fresh, origin, source.name):
                raise left
            raise changed
        ours = pinned.key(ours)
        try:
            pinned.swap(there, fresh, there, listed.name)
        except BaseException:
            if not there.discard(fresh, ours):
                raise left
            raise
        out, now = there.find(fresh), there.find(listed.name)
        if out is not None and stat.S_ISREG(out.st_mode) and _key(out) == _key(held) \
                and now is not None and pinned.key(now) == ours:
            if not there.discard(fresh, pinned.key(out)):
                raise left
            _note_listing(data, listed)
            return listed
        if now is not None and pinned.key(now) == ours:
            # The run's output has the name. What came out of the exchange is not the name
            # that was looked at before it: it was replaced under the temporary name. It is
            # not moved anywhere, least of all to the visible name; it stays and is named.
            _note_listing(data, listed)
            raise OSError(listed.name + ' is listed. While it was, ' + str(listed.with_name(fresh)) + ' was replaced by '
                          'something that is not the name it held before; that was kept where it is. Check it and '
                          'move or remove it yourself.')
        pinned.swap(there, fresh, there, listed.name)
        if not there.discard(fresh, ours):
            raise left
        raise unexpected


def _outputs():
    """The device and inode of every recorded run's output still on disk."""
    found = set()
    for data in _records():
        if _source(data):
            found.add(_own(data)[0])
    return found


def _records(strict=False):
    found = []
    folder = safe(runtime.ROOT / 'records')
    # A folder that cannot be listed raises. A single record that cannot be read, decoded or
    # matched to its file name is skipped, which leaves an output unlisted or a name
    # untouched; with `strict` it raises, for a caller that has to know nothing was missed.
    for name in names(folder):
        if not name.endswith('.json'):
            continue
        try:
            data = json.loads(safe(folder / name).read_text())
            if not isinstance(data, dict) or data.get('id') != name[:-5]:
                raise ValueError('not the record of ' + name[:-5])
        except (OSError, ValueError) as error:
            if strict:
                raise OSError('the record ' + name + ' cannot be read (' + str(error) + ')')
            continue
        found.append(data)
    return sorted(found, key=lambda data: str(data.get('started', '')))


def link_all(strict=False):
    """List every decrypted output still on disk, oldest first so the newest keeps a name.

    One item that cannot be listed does not stop the rest; the first such error is raised
    once every record has had its turn. With `strict`, a record that cannot be read is an
    error too, not a run to pass over.
    """
    first, left = None, []
    for data in _records(strict):
        try:
            link(data)
        except Altered:
            # An output changed since it was verified is not listed, and that is all: it
            # does not make a listing of every other run look failed. The command that
            # deletes a run, and the run that made the file, say so themselves.
            continue
        except pinned.Unrestored as error:
            # Every folder that did not get its mode back is named, not only the first.
            left.extend(item for item in error.items if item not in left)
            first = first or error
        except (OSError, ValueError) as error:
            first = first or error
    if len(left) > 1 and isinstance(first, pinned.Unrestored):
        raise pinned.Unrestored(left, first.during)
    if first:
        raise first


def owed(data):
    """The place under Apps that deleting this run frees for an earlier run of the same app
    and version: {'folder', 'name'}, or None when the run had no place there. It is the
    place the record wrote down when the output was listed; for a record that wrote none,
    the place worked out from the record."""
    found = _place(data)
    at = _listed_at(data)
    if at:
        return {'folder': at[0], 'name': at[1]}
    return {'folder': found[1].parent.name, 'name': found[1].name} if found else None


def restore(place):
    """Give the name a deleted run held to the newest earlier run that belongs at the same
    place. Only that one place is looked at: a file of a person's at any other name is not
    this deletion's business and cannot hold it up. Every record has to be readable, since
    one that is not may be the very run the name is owed to.

    Three answers are told apart. No other run belongs there: nothing is owed. A run that
    belongs there was listed: done. A run says it belongs there (by the place it wrote
    down, by what its record says of the app, or by the name of its output) and that
    cannot be shown: its output is not the file its record wrote down, is gone, or its
    record no longer says where it belongs. That is not "nothing owed": it raises, the
    name stays owed, and the same command finishes it once the record or the file is put
    right, or once that run is deleted."""
    if not (isinstance(place, dict) and _single(place.get('folder')) and _single(place.get('name'))):
        raise ValueError('the record does not say which name is owed')
    wanted = (place['folder'], place['name'])
    unsure = []
    for data in _records(strict=True):
        if data.get('status') != 'passed' or data.get('cleanup') in ('started', 'done'):
            continue
        found = _place(data)
        claims = _listed_at(data) == wanted or (found is not None and (found[1].parent.name, found[1].name) == wanted)
        if not claims and data.get('output_filename') != place['name']:
            continue
        if not claims:
            unsure.append('run ' + str(data.get('id')) + ' has an output of this name, but its record no longer says '
                          'where it belongs')
            continue
        try:
            listed = link(data)
        except OSError as error:
            # Said for this run and kept owed: among others, an output that no longer holds
            # what was verified is not given the name back.
            unsure.append(str(error).rstrip('.'))
            continue
        if listed is None:
            unsure.append('run ' + str(data.get('id')) + ' belongs there, but the file in its output folder is not the '
                          'one its record wrote down, or is gone')
    if unsure:
        raise OSError('; '.join(unsure) + '. Nothing was listed in its place. Put that record or file right, or delete '
                      'that run, then run the same command again')


def _work(run_id):
    return safe(runtime.ROOT / '.runtime/runs' / run_id)


def files(data):
    """What the run's decrypted output is, written into the record before the run is
    removed: [{'name', 'device', 'inode'}], empty when it has none. It is kept to find and
    report names the file still has once the run's folder is gone. It never makes a file
    the run's own: only the output file on disk does (see `_own`)."""
    own = _own(data)
    if not own:
        return []
    found = {'name': own[1], 'device': own[0][0], 'inode': own[0][1]}
    info = _inside(data['id'], 'output', own[1])
    if info is not None and _key(info) == own[0]:
        found['size'] = info.st_size
    return [found]


def _noted(data):
    """The keys `files` wrote into a record earlier."""
    found = {}
    for item in data.get('cleanup_files') or []:
        if isinstance(item, dict) and _single(item.get('name')) and type(item.get('device')) is int \
                and type(item.get('inode')) is int:
            found[(item['device'], item['inode'])] = item['name']
    return found


def _under_apps(keys):
    """Every regular file anywhere under Apps that is one of these very files."""
    root, found = safe(apps()), []
    if _seen(root) is None or not keys:
        return found

    def stop(error):
        raise error
    for folder, _, items in os.walk(root, onerror=stop):
        for name in items:
            info = os.lstat(os.path.join(folder, name))
            if stat.S_ISREG(info.st_mode) and _key(info) in keys and (
                    not isinstance(keys, dict) or keys[_key(info)] in (None, info.st_size)):
                found.append(os.path.join(folder, name))
    return sorted(found)


def _unaccounted():
    """IPA files one folder down under Apps (`Apps/<folder>/<name>.ipa`, the depth the
    engine lists at) that are not the output of any run still on disk. They are only ever
    reported, never touched."""
    root, found = safe(apps()), []
    if _seen(root) is None:
        return found
    accounted = _outputs()
    for folder in names(root):
        info = _seen(root / folder)
        if info is None or not stat.S_ISDIR(info.st_mode):
            continue
        for name in names(root / folder):
            info = _seen(root / folder / name)
            if info is not None and stat.S_ISREG(info.st_mode) and name.endswith('.ipa') and _key(info) not in accounted:
                found.append(str(root / folder / name))
    return sorted(found)


def _journal(data):
    """What the record says was taken out of Apps for this run: {(batch, folder, name):
    what arrived}. What arrived is 'own' (the run's own file), [file number, kind] for
    something that was found in its place, or None when the attempt was cut off before
    that was written down."""
    found = {}
    for item in data.get('unlisting') or []:
        if isinstance(item, dict) and isinstance(item.get('batch'), str) and HEX32.fullmatch(item['batch']) \
                and _single(item.get('folder')) and _single(item.get('name')):
            arrived = item.get('arrived')
            if not (arrived == 'own' or (isinstance(arrived, list) and len(arrived) == 2
                                         and all(type(n) is int for n in arrived))):
                arrived = None
            found[(item['batch'], item['folder'], item['name'])] = arrived
    return found


def _holding(work, data, own):
    """Go through a run's holding folder (`unlisting/<batch>/<app folder>/<name>`) through
    held-open folders, never through a link. Returns (theirs, unknown): `theirs` are
    (open app folder, app folder name, name) for regular files that the record says
    arrived there from Apps in place of the run's file, as the very files it wrote down;
    `unknown` are paths of everything else that is not the run's own file: nothing says
    where it came from, it is not the item the record wrote down, it is not a regular file,
    or it is not where a held file would be. A second name of the run's own output is
    neither. The caller closes what `theirs` holds open (see `_release`)."""
    theirs, unknown = [], []
    seen = work.find('unlisting')
    if seen is None:
        return theirs, unknown
    if not stat.S_ISDIR(seen.st_mode):
        return theirs, [work.path('unlisting')]
    journal = _journal(data)
    hold = work.open('unlisting', seen, repair=True)
    try:
        for batch in hold.names():
            info = hold.find(batch)
            if info is None:
                continue
            if not stat.S_ISDIR(info.st_mode) or not HEX32.fullmatch(batch):
                unknown.append(hold.path(batch))
                continue
            first = hold.open(batch, info, repair=True)
            used = False
            try:
                for folder in first.names():
                    info = first.find(folder)
                    if info is None:
                        continue
                    if not stat.S_ISDIR(info.st_mode):
                        unknown.append(first.path(folder))
                        continue
                    second = first.open(folder, info, repair=True)
                    wanted = False
                    try:
                        for name in second.names():
                            info = second.find(name)
                            if info is None:
                                continue
                            arrived = journal.get((batch, folder, name), False)
                            if own and stat.S_ISREG(info.st_mode) and _key(info) == own[0] \
                                    and (arrived == 'own' or arrived is None):
                                # A second name of the run's own output, at a place the record
                                # wrote down before it moved a name there. Without that entry
                                # nothing says the engine put it here.
                                continue
                            if isinstance(arrived, list) and stat.S_ISREG(info.st_mode) \
                                    and arrived == [info.st_ino, stat.S_IFMT(info.st_mode)]:
                                # Taken from Apps in place of the run's file, and still the
                                # very file that arrived: it goes back.
                                theirs.append((second, folder, name))
                                wanted = used = True
                            else:
                                unknown.append(second.path(name))
                    finally:
                        if not wanted:
                            second.close()
            finally:
                if not used:
                    first.close()
    finally:
        if not theirs:
            hold.close()
    return theirs, unknown


def _release(theirs):
    """Close what `_holding` left open. Every folder is closed, also when one of them could
    not be given back the mode it had; that is then raised once all are closed, naming
    every such folder."""
    left, other = [], None
    for second, _, _ in theirs:
        folder = second
        while folder is not None:
            last = folder.name == 'unlisting'
            try:
                folder.close()
            except pinned.Unrestored as error:
                left.extend(item for item in error.items if item not in left)
                other = other or error.during
            except OSError as error:
                other = other or error
            folder = None if last else folder.above
    if left:
        raise pinned.Unrestored(left, other)
    if other:
        raise other


KEPT = ('. It is not this run\'s file, and nothing was done to it. Move it where you want it, then run the same '
        'command again; until then that run is not removed.')


def _back(second, folder, name):
    """Put a file that is not this run's back where it was taken from, never over another
    item, and only between folders that are still where they were opened, inside the data
    root. When its place is taken it stays where it is, under a path the error names."""
    there = pinned.at(safe(apps() / folder), create=True)
    with there:
        try:
            pinned.move(second, name, there, name)
        except FileExistsError:
            raise OSError('"' + name + '" in the Apps folder was replaced while it was being removed, and its place '
                          'is taken again. What was found there is kept at ' + second.path(name) + KEPT)


def _settle_held(work, data, own):
    """What earlier attempts left in the run's holding folder. A second name of the run's
    own output stays: it goes with the run's folder. A file the record says arrived from
    Apps in place of the run's file goes back there. Anything else stops the removal and
    is named."""
    theirs, unknown = _holding(work, data, own)
    try:
        if unknown:
            raise OSError('In the holding folder of run ' + str(data.get('id')) + ' there is something that is not that '
                          'run\'s file and that nothing accounts for: ' + ', '.join(unknown) + KEPT)
        for second, folder, name in theirs:
            _back(second, folder, name)
    finally:
        _release(theirs)


def _original_fits(data):
    """For a record of an earlier version, which wrote down the name of its kept encrypted
    download and not what the file is: whether the file under that name is, by what it
    holds, an IPA of the app the record names. A file of another kind put under the name is
    not the download. (Another IPA of the same app and version cannot be told from it.)"""
    import plistlib
    import zipfile
    name, run_id, app = data.get('encrypted_filename'), data.get('id'), data.get('app')
    if not (_single(name) and isinstance(run_id, str) and HEX32.fullmatch(run_id) and isinstance(app, dict)):
        return True
    folder = pinned.at(_work(run_id) / 'encrypted', repair=True)
    if folder is None:
        return True
    with folder:
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder.fd)
        except FileNotFoundError:
            return True
        with os.fdopen(descriptor, 'rb') as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                return False
            try:
                with zipfile.ZipFile(source) as archive:
                    mains = [item for item in archive.namelist()
                             if item.startswith('Payload/') and item.count('/') == 2 and item.endswith('.app/Info.plist')]
                    if len(mains) != 1 or archive.getinfo(mains[0]).file_size > 8 * 1024 ** 2:
                        return False
                    info = plistlib.loads(archive.read(mains[0]))
            except (zipfile.BadZipFile, ValueError, KeyError, OSError, RuntimeError):
                return False
    return isinstance(info, dict) and all(info.get(item) == app.get(item) for item in
                                          ('CFBundleIdentifier', 'CFBundleShortVersionString', 'CFBundleVersion'))


def strangers(items, own, data):
    """Those of the things in a run's folder (path inside it -> what it is) that are not
    the run's to remove. Three places in it can hold a file of value, and each has to be a
    folder. The holding folder: everything in it but a second name of the run's own output
    was taken from the Apps folder. The output folder: it holds the run's one output, and
    when no file there can be shown to be that (the record wrote down another file than is
    there, its note is damaged, or there are several and nothing to choose by), none of
    them is taken for it. The folder of the kept encrypted download: the very file the
    record wrote down; for a record of an earlier version that kept one and wrote down only
    its name, the file under that name. A record that only planned to keep one (the run was
    cut off, or its delivery was taken back) names the file it was moving in its plan: that
    very file, under the planned name, and nothing else; a planned name with no file written
    down makes no file there the run's. A record
    that says the run left its download in that folder, without having kept it, wrote down
    which file the run put there: that very file, under that name, and nothing else. A
    record that names no file there, planned none and wrote none down has no file there:
    that the folder once held the run's download, or that one file is alone in it, shows
    nothing about the file that is there now. A file in that folder of a run that kept no
    download is a person's. Everywhere else in the folder is the run's working space."""
    planned = data.get('planned') if isinstance(data.get('planned'), dict) else {}
    kept = data.get('encrypted_filename') or planned.get('encrypted')
    original = _recorded(data, 'encrypted_file')
    journal = _journal(data)
    left = data.get('encrypted_leftover_file')
    moving = planned.get('encrypted_file')
    files = {path: what for path, what in items.items() if what[2] != stat.S_IFDIR}
    found = []
    for path, what in sorted(files.items()):
        place = path.split('/', 1)[0]
        is_own = bool(own) and what == (*own[0], stat.S_IFREG)
        if place in ('unlisting', 'output', 'encrypted') and place == path:
            # Something that is not a folder where one of the three folders would be.
            found.append(path)
        elif place == 'unlisting':
            # The run's own file, and only at a place the record wrote down before it moved
            # a name there: a file in the holding folder that no entry accounts for was not
            # put there by the engine, whatever it is.
            parts = tuple(path.split('/')[1:])
            if not (is_own and len(parts) == 3 and journal.get(parts, False) in ('own', None)):
                found.append(path)
        elif place == 'output':
            if not is_own:
                found.append(path)
        elif place == 'encrypted':
            if original is BAD:
                found.append(path)
            elif original is not None:
                if path != 'encrypted/' + str(kept) or what[:2] != original or what[2] != stat.S_IFREG:
                    found.append(path)
            elif left is not None or data.get('encrypted_leftover') is not None or not isinstance(kept, str):
                # The record does not name a kept download, or says the run could not keep
                # it (whatever name it had planned). A file there is the run's only
                # when the record says the run left its download in that folder and wrote
                # down which file that was, and this is that file under that name. A note
                # that something was left, with no file written down, proves nothing about
                # what is there now: it is kept, and named for the person to move away.
                if not (data.get('encrypted_leftover') == 'encrypted' and isinstance(left, dict)
                        and _single(left.get('name')) and path == 'encrypted/' + left['name']
                        and type(left.get('device')) is int and type(left.get('inode')) is int
                        and what == (left['device'], left['inode'], stat.S_IFREG)):
                    found.append(path)
            elif path != 'encrypted/' + kept:
                found.append(path)
            elif not isinstance(data.get('encrypted_filename'), str):
                # Only planned: the run was cut off before it wrote down that the download
                # had arrived, or its delivery was taken back. The name was written before
                # anything was moved and shows nothing about a file found under it. The
                # file is the run's only when the plan also says which file was being moved
                # and this is that file; otherwise it is kept and named.
                if not (isinstance(moving, dict) and type(moving.get('device')) is int
                        and type(moving.get('inode')) is int
                        and what == (moving['device'], moving['inode'], stat.S_IFREG)):
                    found.append(path)
            elif not _original_fits(data):
                found.append(path)
    return found


def held():
    """Everything in any run's folder that is not the run's to remove (see `strangers`):
    taken out of Apps and not put back, or put there by someone. A cleanup of all runs
    would remove it with the runs, so it looks here first. A run folder that no readable
    record describes, or whose record says the run was already removed, is not taken for a
    run of the engine's at all: nothing shows that what is in it was made by one."""
    found = []
    runs = pinned.at(safe(runtime.ROOT / '.runtime/runs'))
    if runs is None:
        return found
    with runs:
        for run_id in runs.names():
            info = runs.find(run_id)
            if info is None:
                continue
            if not stat.S_ISDIR(info.st_mode):
                found.append(runs.path(run_id) + ' (not a run folder)')
                continue
            try:
                data = json.loads(safe(runtime.ROOT / 'records' / (run_id + '.json')).read_text())
            except (OSError, ValueError):
                data = None
            if pinned.going(run_id):
                found.append(runs.path(run_id) + ' (a folder that a removal was taking away when it was cut off: when '
                             'it is empty, remove it yourself; otherwise look at what it holds and move that out '
                             'first)')
                continue
            if not (isinstance(data, dict) and data.get('id') == run_id):
                found.append(runs.path(run_id) + ' (a folder among the runs that no readable record describes)')
                continue
            if data.get('cleanup') == 'done':
                found.append(runs.path(run_id) + ' (its record says this run was already removed; the folder was '
                             'put there since)')
                continue
            inside = {path.split('/', 1)[1]: what for path, what in runs.inventory(run_id, repair=True).items()
                      if '/' in path}
            found.extend(runs.path(run_id + '/' + path) for path in strangers(inside, _own(data), data))
    return found


def _take(work, data, own, persist):
    """Move the engine's listing of the run's own file out of Apps into the run's holding
    folder, and look at what arrived. Only the place the record wrote down when it listed
    the output is looked at (for a record that wrote none, the one worked out from the
    record, see `_places`): no folder is taken for the engine's because of how it is named.
    What arrived is written into the record before anything else is done with it. The
    folder the name was in stays, also when it is empty now: a folder cannot be removed as
    the very folder that was looked at, and one put at its name meanwhile is not the
    engine's to remove. Returns whether a name was taken."""
    root = pinned.at(safe(apps()))
    if root is None:
        return False
    taken = False
    with root:
        for folder, name in _places(data, own[1]):
            info = root.find(folder)
            if info is None or not stat.S_ISDIR(info.st_mode):
                continue
            there = root.open(folder, info)
            try:
                seen = there.find(name)
                if seen is None or not stat.S_ISREG(seen.st_mode) or _key(seen) != own[0]:
                    continue
                batch = uuid.uuid4().hex
                # Written down first: whatever ends up in that batch came from this place.
                entry = {'batch': batch, 'folder': folder, 'name': name}
                data.setdefault('unlisting', []).append(entry)
                persist()
                opened = []
                try:
                    for inside, part in ((work, 'unlisting'), (None, batch), (None, folder)):
                        opened.append((inside or opened[-1]).make(part, exist_ok=part == 'unlisting'))
                    second = opened[-1]
                    pinned.move(there, name, second, name)
                    arrived = second.find(name)
                    if arrived is not None and stat.S_ISREG(arrived.st_mode) and _key(arrived) == own[0]:
                        entry['arrived'] = 'own'
                        persist()
                        taken = True
                    else:
                        # Exchanged at the last moment: it is not the run's. What it is goes
                        # into the record first; then, if it is a plain file, it goes back.
                        if arrived is not None:
                            entry['arrived'] = [arrived.st_ino, stat.S_IFMT(arrived.st_mode)]
                            persist()
                        if arrived is not None and stat.S_ISREG(arrived.st_mode):
                            _back(second, folder, name)
                        else:
                            raise OSError('"' + name + '" in the Apps folder was replaced while it was being removed. '
                                          'What was found there is kept at ' + second.path(name) + KEPT)
                finally:
                    for folder_open in reversed(opened):
                        folder_open.close()
            finally:
                there.close()
    return taken


def unlink(data, decided=None, persist=lambda: None):
    """Take one run's output off the Apps folder; call it before the run's files are removed.

    Only the name the engine itself made is taken (the place the record wrote down when it
    listed the output; for a record that wrote none, the one worked out from the record,
    see `_places`), and only while it is a second name of the run's output file that is on
    disk now. It is moved
    into a folder of its own under the run, with a move that cannot replace anything, and
    looked at there: the run's file stays there and goes with the run's folder; a file
    exchanged for it at the last moment goes back, or stays put under a path the error
    names. `persist` saves the record: where a name is moved to is written down before it
    is moved, and what arrived there before anything is done with it. Nothing is deleted
    here.

    Returns (decision, notes). The decision is 'removed', 'kept' (the run's file has another
    name under Apps that a person gave it, or its place is held by a file that is not the
    run's) or 'none'; the notes say what was kept and where. When the run's file is no
    longer on disk, a decision made earlier (`decided`) stands and nothing is touched;
    without one the answer is 'unknown' while Apps holds files no run accounts for, and a
    file no run accounts for under this run's own name raises.
    """
    run_id, notes = data.get('id'), []
    if not isinstance(run_id, str) or not HEX32.fullmatch(run_id):
        return 'none', notes
    own, taken = _own(data), False
    work = pinned.at(_work(run_id), repair=True)
    if work is not None:
        with work:
            _settle_held(work, data, own)
            if own:
                taken = _take(work, data, own, persist)
    if own:
        derived = _place(data)
        strays = _under_apps({own[0]})
        for path in strays:
            notes.append('Another name for this run\'s file was found in the Apps folder and kept: ' + path
                         + ' (file ' + str(own[0][1]) + ' on device ' + str(own[0][0]) + '). The engine did not make it, '
                         'or nothing shows that it did; it is yours to keep or remove.')
        if strays or (derived and _seen(derived[1]) is not None):
            return 'kept', notes
        return ('removed' if taken else 'none'), notes
    if decided in DECISIONS:
        return decided, notes
    recorded = _recorded(data)
    if recorded is BAD:
        notes.append('What this run\'s record wrote down about its output file cannot be read, so no name in the Apps '
                     'folder could be matched to it; nothing there was touched.')
        return 'unknown', notes
    if recorded is not None:
        # The file is not in the run's folder, and the record says what it was: any name
        # it still has under Apps is found by that, kept and said.
        strays = _under_apps({recorded})
        for path in strays:
            notes.append('The file this run made is no longer in its folder, and it still has a name in the Apps '
                         'folder, which was kept: ' + path + '. It is yours to keep or remove.')
        return ('kept' if strays else 'none'), notes
    if data.get('status') != 'passed':
        # A run that did not pass was never listed, and nothing of its own is under Apps.
        return 'none', notes
    # A record closed by an earlier version: the run's file is gone and nothing says what
    # it was. A file under its name that no run accounts for is not guessed about.
    name = data.get('output_filename')
    loose = _unaccounted()
    if _single(name):
        for path in loose:
            if os.path.basename(path) == name:
                raise OSError('the run\'s own file is gone, and Apps still holds "' + os.path.relpath(path, apps())
                              + '", which no run accounts for. It was kept; check it and move or remove it yourself.')
    if loose:
        # Whether one of them is what this run left cannot be told. That is said, each time,
        # and never written down as "nothing was left".
        notes.append('The Apps folder holds files that no run on disk accounts for: ' + ', '.join(loose[:20])
                     + ('' if len(loose) <= 20 else ' and %d more' % (len(loose) - 20))
                     + '. Whether one of them was left by this run cannot be told; they were kept.')
        return 'unknown', notes
    return 'none', notes


def leftovers(data):
    """Names anywhere under Apps that still are the run's file after its folder was
    removed: made again meanwhile, or given by a person. They are found by what the record
    wrote down about the file (see `files`), wherever under Apps they are now and whatever
    they are called, reported each time, and never removed. An Apps folder that cannot be
    gone through raises: what could not be looked for is not gone."""
    sizes = {}
    for item in data.get('cleanup_files') or []:
        if isinstance(item, dict) and type(item.get('device')) is int and type(item.get('inode')) is int:
            sizes[(item['device'], item['inode'])] = item['size'] if type(item.get('size')) is int else None
    return _under_apps(sizes)
