"""Folders of the data root, held open.

A path is a description: between two looks it can come to mean another folder. Whatever
removes, moves, writes or judges files here therefore works from descriptors. The data root
is opened once; every folder below it is opened from its parent's descriptor, never through
a link, and what is done in a folder is done through that descriptor. Before anything is
removed, moved or written, each name on the way down from the data root is looked at again
and must still lead to the folder that was opened.

macOS has no call that removes a name only if it is a given file. A file is therefore not
removed under the name it was found at: it is first moved, in one step, to a name of the
engine's own in the same folder, looked at there, and removed only when it is the file that
was expected. Something exchanged for it at the last moment is caught by that move, put
back and kept. What this does not give: something exchanged for the file under the engine's
own name, in the moment between that look and the removal, goes with it.
"""
import ctypes
import os
import re
import stat
import sys
import uuid
from pathlib import Path

import runtime

_OPEN = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_SWAP, _EXCL = 0x2, 0x4
_libc = None
# The name a file is given for the moment in which it is removed.
_GOING = re.compile(r'\.[0-9a-f]{32}\.removing')


class Changed(OSError):
    """What a name leads to is not what was opened, or not what was looked at before."""

    def __init__(self, where, what='is not what it was when it was checked'):
        super().__init__(str(where) + ' ' + what + '; it was kept.')


class Unrestored(OSError):
    """A folder that this command had opened up did not get the mode back that it had, or
    whether it did could not be found out. The two are said apart."""

    def __init__(self, items, during=None, beside=()):
        # items: (path, the mode it had, the mode it was last seen to have after the last
        # attempt to give it back, or None when no look at it succeeded, the error);
        # during: the error the command was already stopping for when this was found, if
        # any; beside: what else went wrong in the same command, in its own words.
        told, known = [], [now is not None for _, _, now, _ in items]
        for path, was, now, error in items:
            why = ' (' + (getattr(error, 'strerror', None) or str(error)) + '); check it with: ls -ld "' + path + '", and '
            if now is not None:
                told.append(path + ' had mode %03o and now has mode %03o' % (was, now) + why
                            + 'give the mode back with: chmod %03o "' % was + path + '"')
            else:
                told.append(path + ' had mode %03o, and whether it has that mode again could not be found out' % was
                            + why + 'if it does not show that mode, give it back with: chmod %03o "' % was + path + '"')
        one = len(items) == 1
        if all(known):
            lead = ('The permissions of a folder were not put back. It is closed to its owner, this command opened '
                    'it up, and giving it its mode back failed: ')
            then = 'Put the mode back, then run the same command again.'
        elif not any(known):
            lead = ('Whether the permissions of a folder were put back could not be found out. It is closed to its '
                    'owner, this command opened it up, and after giving it its mode back that mode could not be read: ')
            then = 'Check the mode, put it back if it is not the one it had, then run the same command again.'
        else:
            lead = ('The permissions of folders were not put back, or whether they were could not be found out. They '
                    'are closed to their owner, this command opened them up, and giving them their modes back failed '
                    'or could not be checked: ')
            then = 'Check each mode, put it back where it is not the one it had, then run the same command again.'
        reason = None if during is None else (str(during) or type(during).__name__)
        super().__init__(lead + '; '.join(told) + '. This is about the mode of '
                         + ('that folder' if one else 'those folders') + ' only: whatever else was '
                         'done up to here stands. ' + then
                         + ('' if reason is None else ' (This was found while the command was stopping for another '
                            'reason: ' + reason + ')')
                         + ('' if not beside else ' Apart from that, in the same command: ' + ' Also: '.join(beside)))
        self.items, self.during, self.beside = list(items), during, list(beside)


def _unrestored(left):
    """Say that folders did not get their modes back (`left`: items as Unrestored takes
    them), from where an error may already be on its way. That error is kept in the words
    of this one; folders an earlier Unrestored named are named again with these, so none
    is lost on the way out. An interruption (Ctrl-C, an exit) stays what it is, so that
    nothing takes it for an ordinary error and goes on: the folders are then said on the
    error output instead."""
    during, beside = sys.exc_info()[1], ()
    if isinstance(during, Unrestored):
        left, during, beside = (during.items + [item for item in left if item not in during.items], during.during,
                                during.beside)
    error = Unrestored(left, during, beside)
    if during is not None and not isinstance(during, Exception):
        print('Warning: ' + str(error), file=sys.stderr, flush=True)
        return
    raise error


def _mode_by_identity(info, was, path):
    """Give the very folder a look found (`info`) the mode it had, by what it is (see
    _set_mode), and look whether it has it. A failed attempt is made once more, and the
    folder is looked at one last time after that: what counts is the mode it is last seen
    to have, not that an earlier look failed. Returns None when it has its mode again or is
    no longer there, else the item to report (its mode None when no look succeeded)."""
    failed, mode = None, None
    for attempt in range(3):
        if attempt < 2:
            mode = None
            try:
                _set_mode(info, was)
            except OSError as error:
                failed = failed or error
        try:
            now = os.lstat('/.vol/%d/%d' % (info.st_dev, info.st_ino))
        except FileNotFoundError:
            return None
        except OSError as error:
            failed = failed or error
            continue
        if key(now) != key(info):
            return None
        mode = stat.S_IMODE(now.st_mode)
        if mode == was:
            return None
        failed = failed or OSError('the mode did not change')
    return (path, was, mode, failed)


def key(info):
    """What tells one file or folder from any other: device, file number and kind."""
    return (info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode))


def _as_key(known):
    return key(known) if isinstance(known, os.stat_result) else tuple(known)


def _set_mode(info, mode):
    """Give the very folder a look found (`info`) a mode, whatever name it has by now. A
    folder closed to its owner cannot be opened, so its mode cannot be changed through a
    descriptor; a change by name would land on whatever was put at the name meanwhile.
    macOS reaches an item by its volume and file number (/.vol/<volume>/<number>), which
    no rename or exchange can point at anything else. Where the volume does not offer
    that, this raises and the folder stays as it is."""
    path = '/.vol/%d/%d' % (info.st_dev, info.st_ino)
    now = os.lstat(path)
    if key(now) != key(info) or not stat.S_ISDIR(now.st_mode):
        raise Changed(path, 'is not the folder that was looked at')
    os.chmod(path, mode)


def going(name):
    """Whether a name is one the engine gives a file while it removes it."""
    return isinstance(name, str) and bool(_GOING.fullmatch(name))


def _renameat(source, name, target, new, flags):
    global _libc
    if _libc is None:
        _libc = ctypes.CDLL(None, use_errno=True)
        _libc.renameatx_np.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        _libc.renameatx_np.restype = ctypes.c_int
    if _libc.renameatx_np(source.fd, os.fsencode(name), target.fd, os.fsencode(new), flags) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), source.path(name), None, target.path(new))


def _plain(name):
    if not isinstance(name, str) or not name or name in ('.', '..') or '/' in name or '\x00' in name:
        raise ValueError('not a single name: ' + repr(name))
    return name


class Folder:
    """One folder, open. `above` is the open folder it was reached from (None for the data
    root) and `name` its name there."""

    def __init__(self, fd, above, name):
        self.fd, self.above, self.name = fd, above, name
        try:
            self.info = os.fstat(fd)
        except BaseException:
            # No folder object comes of this, so nothing else would ever close it.
            self.fd = None
            os.close(fd)
            raise
        # The mode this folder had before it was opened up to be looked into, if it was.
        self.was = None
        # Set on the folder that at() or root() hands out: closing it closes the way down too.
        self.whole = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _mode_back(self):
        """Give this folder the mode it had before it was opened up, through its descriptor:
        this folder and no other. A failed attempt is made once more, and the folder is
        looked at one last time after that. What counts is the mode it is last seen to
        have after the last attempt: a look that failed before a later one succeeded does
        not make a folder that has its mode again one that has not. Returns None when it
        has its mode again, else the item to report (see Unrestored; its mode None when no
        look after the last attempt succeeded, so that it is not known)."""
        if self.was is None or self.fd is None:
            return None
        failed, now = None, None
        for attempt in range(3):
            if attempt < 2:
                now = None
                try:
                    os.fchmod(self.fd, self.was)
                except OSError as error:
                    failed = failed or error
            try:
                now = stat.S_IMODE(os.fstat(self.fd).st_mode)
            except OSError as error:
                failed = failed or error
                continue
            if now == self.was:
                self.was = None
                return None
            failed = failed or OSError('the mode did not change')
        return (self.path(), self.was, now, failed)

    def close(self, also=()):
        """Close this folder; one handed out by at() or root() also closes the folders it
        was reached through. A folder that was opened up and has not been given its mode
        back gets it back here. When that fails, every folder is still given its mode and
        closed, and then it is said (Unrestored, with `also`: folders the caller could not
        give their modes back): a command that left a folder open that was closed has not
        changed nothing."""
        folder, left = self, list(also)
        while folder is not None:
            if folder.fd is not None:
                item = folder._mode_back()
                if item is not None:
                    left.append(item)
                    folder.was = None
                os.close(folder.fd)
                folder.fd = None
            folder = folder.above if self.whole else None
        if left:
            _unrestored(left)

    def path(self, name=None):
        """The path this folder was opened by, for messages only."""
        parts, folder = [], self
        while folder is not None:
            parts.append(folder.name)
            folder = folder.above
        return os.path.join(*reversed(parts), *([name] if name else []))

    def find(self, name):
        """What a name here is (not what a link there points to), or None when nothing is
        there. Any other failure raises: what could not be looked at is not absent."""
        try:
            return os.stat(_plain(name), dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            return None

    def names(self):
        return sorted(os.listdir(self.fd))

    def verify(self):
        """Every name from the data root down still leads to the folder that was opened."""
        folder = self
        while folder is not None:
            if folder.above is None:
                try:
                    now = os.lstat(folder.name)
                except FileNotFoundError:
                    now = None
            else:
                now = folder.above.find(folder.name)
            if now is None or not os.path.samestat(now, folder.info):
                raise Changed(folder.path(), 'was moved or replaced while it was in use')
            folder = folder.above

    def restore(self):
        """Give this folder back the mode it had before it was opened up, if it was. When
        that fails the folder is still open and still knows its mode: closing it tries
        once more, and says so if it fails again."""
        item = self._mode_back()
        if item is not None:
            raise Unrestored([item])

    def open(self, name, known=None, repair=False):
        """Open a folder inside this one. With `known` (what a look found there) it must be
        that very folder. With `repair`, a folder of this user whose mode keeps its owner
        out is given its owner's access, added to the mode it has; `was` then holds the
        mode it had, and `restore` gives it back. Whenever opening it up does not end with
        that very folder open, inside the data root, the mode is given back before the
        error is raised: a failed look changes nothing."""
        was = None
        try:
            fd = os.open(_plain(name), _OPEN, dir_fd=self.fd)
        except PermissionError:
            # The names down to here still lead here: a folder that has left the data root
            # is not opened up where it went.
            self.verify()
            seen = self.find(name)
            if (not repair or seen is None or not stat.S_ISDIR(seen.st_mode) or seen.st_uid != os.getuid()
                    or (known is not None and not os.path.samestat(seen, known))):
                raise
            # A folder closed to its owner cannot be opened to have its mode changed through
            # a descriptor. Its mode is changed by what it is (see _set_mode), after the
            # name was seen to be that folder: something put at the name meanwhile is not
            # touched, and wherever the folder went, it is the one that gets its mode back.
            was = stat.S_IMODE(seen.st_mode)
            try:
                _set_mode(seen, was | 0o700)
            except OSError:
                # It cannot be reached that way on this volume: left closed, as it was.
                raise PermissionError(13, 'the folder is closed to its owner and could not be opened up', self.path(name))
            opened = seen
            try:
                fd = os.open(name, _OPEN, dir_fd=self.fd)
            except BaseException:
                # It could not be opened after all: the mode goes back. If it does not,
                # that is said as what it is, with the reason the folder did not open; it
                # is not passed on as a folder that merely cannot be looked into.
                left = _mode_by_identity(seen, was, self.path(name))
                if left is not None:
                    _unrestored([left])
                raise
            known = seen
        else:
            opened = None
        try:
            child = Folder(fd, self, name)
        except BaseException:
            # The folder was opened and could not be looked at through its descriptor (which
            # is closed by now). If its mode was changed to open it, it goes back, by what
            # the folder is; the failed look stays the error, and a mode that did not go
            # back is said with it.
            left = _mode_by_identity(opened, was, self.path(name)) if was is not None else None
            if left is not None:
                _unrestored([left])
            raise
        try:
            if known is not None and not os.path.samestat(child.info, known):
                raise Changed(child.path())
            if repair and was is None and child.info.st_uid == os.getuid() and child.info.st_mode & 0o700 != 0o700:
                # Through the descriptor: this folder and no other.
                was = stat.S_IMODE(child.info.st_mode)
                os.fchmod(fd, was | 0o700)
            child.was = was
            if was is not None:
                # Still inside the data root, now that its mode was changed.
                child.verify()
        except BaseException:
            left = None
            if was is not None and opened is not None:
                # The folder whose mode was changed gets it back: the one that was looked
                # at, which need not be the one that is open here.
                left = _mode_by_identity(opened, was, child.path())
                child.was = None
            elif was is not None:
                # Through the descriptor, when it is closed.
                child.was = was
            child.close(() if left is None else (left,))
            raise
        return child

    def make(self, name, exist_ok=False):
        """Make a folder here and open it."""
        self.verify()
        try:
            os.mkdir(_plain(name), 0o700, dir_fd=self.fd)
        except FileExistsError:
            if not exist_ok:
                raise
        return self.open(name)

    def read(self, name, limit=1 << 20):
        """The bytes of a small regular file here, read through this folder, never through
        a link. Returns (bytes, what the file is)."""
        descriptor = os.open(_plain(name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=self.fd)
        with os.fdopen(descriptor, 'rb') as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise OSError('not a regular file: ' + self.path(name))
            return source.read(limit), info

    def inventory(self, name, repair=False):
        """Everything at and under a name here: relative path -> key. A folder that cannot
        be opened is listed as itself; what is in it is then not known. With `repair`, a
        folder of this user that is closed to its owner is opened up to be looked into and
        given back the mode it had: a look changes nothing, whatever is decided after it."""
        found = {}
        info = self.find(name)
        if info is None:
            return found
        found[name] = key(info)
        if stat.S_ISDIR(info.st_mode):
            try:
                child = self.open(name, info, repair)
            except PermissionError:
                return found
            try:
                for inner in child.names():
                    for path, what in child.inventory(inner, repair).items():
                        found[name + '/' + path] = what
            finally:
                # Closing gives the folder the mode it had, and says so when it could not.
                child.close()
        return found

    def _drop(self, name, folder, want=None):
        """Each single removal: the names from the data root down still lead here. A folder
        moved elsewhere while it is being emptied is not emptied where it went. A folder
        is removed only when it is empty. Anything else is moved to a name of the engine's
        own first, in one step that takes whatever is at the name, and removed only when
        what arrived is `want`; otherwise it is put back. An emptied folder goes the same
        way: an empty folder put at its name meanwhile is not the one that was emptied."""
        self.verify()
        if want is None:
            found = self.find(name)
            if found is None:
                return
            want = key(found)
        held = name if going(name) else '.' + uuid.uuid4().hex + '.removing'
        if held != name:
            _renameat(self, name, self, held, _EXCL)
        got = self.find(held)
        if got is None or key(got) != tuple(want):
            where = self.path(held)
            if held != name and got is not None:
                where = self._give_back(held, name)
            raise Changed(where, 'was exchanged for another item as it was being removed')
        try:
            if folder:
                os.rmdir(held, dir_fd=self.fd)
            else:
                os.unlink(held, dir_fd=self.fd)
        except OSError as error:
            # Not removed: it gets its own name back, so a removal that the system refused
            # leaves nothing under a name of the engine's.
            if held != name and self._give_back(held, name) != self.path(name):
                raise Changed(self.path(held), 'is ' + name + ' under a name the engine gave it to remove it: it could '
                              'not be removed (' + str(error) + ') and could not be given its own name back')
            raise

    def _give_back(self, held, name):
        """Give an item its own name back; returns the path it has after that."""
        try:
            _renameat(self, held, self, name, _EXCL)
            return self.path(name)
        except OSError:
            return self.path(held)

    def _wanted(self, name, info, expected, path, beside):
        """What the item at a name has to be, to be removed: its entry in the inventory, or
        for a name the engine gave a file it was removing when it was interrupted, that
        file's own entry."""
        if expected is None:
            return key(info)
        want = expected.get(path)
        if want == key(info):
            return want
        if going(name) and key(info) in beside():
            return key(info)
        raise Changed(self.path(name), 'appeared or was replaced after it was checked')

    def _clear(self, name, info, expected, path, refuse):
        """Remove the folder at a name here with everything in it. If that does not end
        with the folder gone, it gets back the mode it had."""
        child = self.open(name, info, repair=True)
        try:
            child._empty(expected, path, refuse)
            child.verify()
            self._drop(name, True, key(child.info))
            # The folder is gone: no mode is left to give back when it is closed.
            child.was = None
        finally:
            # Closing gives the folder its mode back, once: no second round of attempts.
            child.close()

    def _empty(self, expected, prefix, refuse):
        self.verify()
        found = self.names()
        if refuse is not None:
            refuse(self, found)

        def beside():
            return {what for path, what in expected.items() if path.rpartition('/')[0] == prefix}
        for name in found:
            info = self.find(name)
            if info is None:
                continue
            path = prefix + '/' + name
            want = self._wanted(name, info, expected, path, beside)
            if stat.S_ISDIR(info.st_mode):
                self._clear(name, info, expected, path, refuse)
            else:
                self._drop(name, False, want)

    def remove(self, name, expected=None, known=None, refuse=None):
        """Remove what is at a name here, with everything in it. A link is removed as a
        link. With `known` the name must be that very item. With `expected` (an inventory
        taken earlier) only what was in it is removed, and the first thing that was not
        stops the removal there, kept. `refuse(folder, names)` is called for every folder
        just before anything is removed from it and stops the removal by raising."""
        info = self.find(name)
        if info is None:
            return
        if known is not None and key(info) != _as_key(known):
            raise Changed(self.path(name))
        if expected is not None and expected.get(name) != key(info):
            # A name the engine gave one of the listed files while it was removing it, when
            # that removal was cut off, is that file still.
            if not (going(name) and key(info) in {what for path, what in expected.items() if '/' not in path}):
                raise Changed(self.path(name), 'appeared or was replaced after it was checked')
        if not stat.S_ISDIR(info.st_mode):
            self._drop(name, False, key(info))
            return
        self._clear(name, info, expected, name, refuse)

    def discard(self, name, known):
        """Remove one name only if it is the file it is known to be. Returns whether it was."""
        info = self.find(name)
        if info is None or stat.S_ISDIR(info.st_mode) or key(info) != _as_key(known):
            return False
        try:
            self._drop(name, False, _as_key(known))
        except Changed:
            return False
        return True


def _both(source, target):
    # Both ends are still where they were opened, inside the data root: nothing is taken
    # from, or put into, a folder that has left it.
    source.verify()
    if target is not source:
        target.verify()


def move(source, name, target, new):
    """Move within one volume; FileExistsError when anything is at the target. If either
    folder turns out to have been moved while that was done, the item is taken back."""
    _both(source, target)
    _renameat(source, _plain(name), target, _plain(new), _EXCL)
    try:
        _both(source, target)
    except Changed:
        try:
            _renameat(target, new, source, name, _EXCL)
        except OSError:
            pass
        raise


def swap(source, name, target, new):
    """Exchange two existing items of one volume in a single step."""
    _both(source, target)
    _renameat(source, _plain(name), target, _plain(new), _SWAP)
    try:
        _both(source, target)
    except Changed:
        try:
            _renameat(source, name, target, new, _SWAP)
        except OSError:
            pass
        raise


def link(source, name, target, new):
    """A second name for a file; FileExistsError when anything is at the target."""
    _both(source, target)
    os.link(_plain(name), _plain(new), src_dir_fd=source.fd, dst_dir_fd=target.fd, follow_symlinks=False)


def write(path, text):
    """Write a small file of the data root: into a new file beside it, then over it in one
    step. The folder is opened from the data root down and held; the new file is made
    through it and never through a link, and the names down to the folder are looked at
    again before the file takes its name. A folder exchanged for a link, or moved away, is
    never written into under its old path."""
    path = Path(path)
    name = _plain(path.name)
    folder = at(path.parent)
    if folder is None:
        raise FileNotFoundError('No such folder: ' + str(path.parent))
    with folder:
        temp = name + '.' + uuid.uuid4().hex + '.tmp'
        descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                             dir_fd=folder.fd)
        try:
            with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
                output.write(text)
            folder.verify()
            os.replace(temp, name, src_dir_fd=folder.fd, dst_dir_fd=folder.fd)
        except BaseException:
            try:
                os.unlink(temp, dir_fd=folder.fd)
            except OSError:
                pass
            raise


def root():
    """The data root, open. It must be a real folder at its path, not a link to one."""
    runtime.safe(runtime.ROOT)
    folder = Folder(os.open(runtime.ROOT, _OPEN), None, str(runtime.ROOT))
    folder.whole = True
    try:
        folder.verify()
        import processes
        if processes._held is not None and not os.path.samestat(os.fstat(processes._held[0]), folder.info):
            # The lock is on a folder; this is another one at its path.
            raise Changed(folder.path(), 'is not the data folder this command locked')
    except BaseException:
        folder.close()
        raise
    return folder


def at(path, create=False, repair=False):
    """The folder at a path under the data root, opened from the root down. Returns None
    when there is no such folder (and it is not to be made). A link or anything else that
    is not a folder on the way raises. With `repair`, a folder of this user on the way that
    is closed to its owner is opened up for the look; closing the folder that is handed out
    gives every such folder its mode back."""
    parts = Path(path).relative_to(runtime.ROOT).parts
    folder = root()
    folder.whole = False
    try:
        for part in parts:
            info = folder.find(part)
            if info is None:
                if not create:
                    folder.whole = True
                    folder.close()
                    return None
                folder = folder.make(part, exist_ok=True)
                continue
            if not stat.S_ISDIR(info.st_mode):
                raise Changed(folder.path(part), 'is not a folder')
            folder = folder.open(part, info, repair)
    except BaseException:
        folder.whole = True
        folder.close()
        raise
    folder.whole = True
    return folder
