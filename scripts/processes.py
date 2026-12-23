"""Child lifecycle records: uncertain termination must never authorize deletion."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import time


HELPER_STATES = ('starting', 'uncertain')
MOVED = ('A Keychain helper was started under the lock of this data folder and its end was not recorded (%s), and the '
         'data folder is not the folder it was started under: it was moved, replaced or made again. Holding the lock '
         'on this folder therefore does not show that the helper has ended, and what it did is not known. Nothing was '
         'changed and nothing was asked of the Keychain. Make sure no keychain-bridge process is still running '
         '(Activity Monitor, or: pgrep -fl keychain-bridge); while one is, do not go on. Then either put the original '
         'data folder back in its place, or give that step up by hand: %s')


def lock_identity():
    """What tells the lock this process holds from any other: the file numbers of the data
    folder and of its lock file. None when no lock is held."""
    if _held is None:
        return None
    return [os.fstat(_held[0]).st_ino, os.fstat(_held[1]).st_ino]


def _marked(record):
    mark = record.get('helper_under_lock')
    return mark if isinstance(mark, list) and len(mark) == 2 and all(type(item) is int for item in mark) else None


def helper_ended(record, root=None):
    """Whether what a record leaves open is a short helper that is known to have ended.

    Only this shape counts: a call that `tracked_call` opened (starting or uncertain, never
    the `running` of a longer tool, and no recorded child), made under a lock whose
    identity the record wrote down. The helper inherited the lock on the data folder
    itself, so it has ended when the lock on that very folder (the same file number, which
    cannot be given to another folder while the helper still holds the first one open) is
    held by this process now, or (`root` given, for a look without the lock) is free now.
    The lock file may have been replaced meanwhile: the lock on the folder does not depend
    on it. A lock on another folder at the same path says nothing about a helper that
    inherited the first one."""
    mark = _marked(record)
    if record.get('process_state') not in HELPER_STATES or 'active_child' in record or mark is None:
        return False
    if _held is not None:
        return mark[0] == lock_identity()[0]
    if root is None or busy(root):
        return False
    try:
        return mark[0] == os.lstat(root).st_ino
    except OSError:
        return False


def assert_quiescent(record, name='this record', by_hand=None, root=None):
    if record.get('process_state'):
        if helper_ended(record, root):
            # A short helper that was handed the data-root lock, cut off before its end was
            # written down. This command holds that very lock now (or, for a look without
            # the lock, that very lock is free), so the helper has ended.
            return
        if (_held is not None or (root is not None and not busy(root))) and _marked(record) is not None \
                and record.get('process_state') in HELPER_STATES and 'active_child' not in record:
            raise RuntimeError(MOVED % (name, by_hand or (
                'move the journal that records it (' + name + ') out of the data folder and keep it; for setup.json '
                'move the folder .setup out with it. A Keychain item (service io.ipaloom.file-keyring.v1) stays until '
                'you delete it in Keychain Access.')))
        raise RuntimeError('Unresolved child lifecycle; preserve files and inspect processes before recovery.')
    pid = record.get('active_child')
    if type(pid) is int:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        raise RuntimeError('A recorded child may still be running; cleanup refused.')
    if 'active_child' in record:
        raise RuntimeError('Unresolved child lifecycle; preserve files and inspect processes before recovery.')


BUSY = ('Another IPA Loom command, or a tool one of them started, is still at work in this data '
        'folder. Nothing was changed; try again when it has ended.')
# The descriptors of the data-root lock while this process holds it.
_held = None


def _take(descriptor):
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise RuntimeError(BUSY)


@contextlib.contextmanager
def locked(root):
    """Hold the data-root lock for one command.

    The lock is on the data folder itself, opened as a folder and not through a link, so it
    cannot be taken out from under a command by moving, removing or replacing a file in the
    folder. The lock file (.lab.lock) is locked as well: that is the lock earlier versions
    take, and it keeps this version and those from working in the folder at once.

    Both are handed to every short helper started under the lock (see tracked_call), so the
    lock stays taken for as long as such a helper lives, even when the command that started
    it has died. Getting the lock therefore shows that no helper a command of this version
    started under it is still running. It says nothing about longer tools, which do not
    inherit it: those are accounted for by the records (see assert_idle).
    """
    global _held
    from runtime import safe
    opened = []
    try:
        anchor = os.open(safe(root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        opened.append(anchor)
        _take(anchor)
        # The folder that was locked is the one at the path now.
        if not os.path.samestat(os.fstat(anchor), os.lstat(root)):
            raise RuntimeError(BUSY)
        descriptor = os.open(safe(root / '.lab.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        opened.append(descriptor)
        _take(descriptor)
        _held = tuple(opened)
        yield
    finally:
        _held = None
        for descriptor in opened:
            os.close(descriptor)


def busy(root):
    """Whether the data-root lock is taken right now, without creating anything."""
    from runtime import safe
    for path, flags in ((safe(root), os.O_RDONLY | os.O_DIRECTORY), (safe(root / '.lab.lock'), os.O_RDWR)):
        try:
            descriptor = os.open(path, flags | os.O_NOFOLLOW)
        except FileNotFoundError:
            continue
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(descriptor)
    return False


def assert_idle(root, skip=()):
    """No journal may record a tool whose end is unknown. `skip` holds the full path of a
    journal the caller settles itself: the reset, for its own receipt."""
    from runtime import safe, present, names
    records = safe(root / 'records')
    # Listed with a call that fails loudly: records that cannot be listed are not no records.
    paths = [root / 'setup.json', root / 'cleanup.json',
             *(records / name for name in names(records) if name.endswith('.json'))]
    for path in paths:
        if path not in skip and present(safe(path)):
            try:
                record = json.loads(path.read_text())
            except ValueError:
                record = None
            if not isinstance(record, dict):
                # What it would have said about a running tool is unknown.
                raise RuntimeError('Unreadable journal: ' + path.name + '; nothing was changed.')
            assert_quiescent(record, path.name, root=root if _held is None else None)


def execute(command, *, record, persist, terminal=False, progress=None, **kwargs):
    """Retain the controlling terminal for prompts; isolate other process groups.

    A hard-killed wrapper leaves a durable uncertainty marker. We deliberately
    do not infer that a disappeared PID proves all descendants have exited.
    """
    child = None
    completed = False
    record['process_state'] = 'starting'
    persist()
    try:
        child = subprocess.Popen(command, start_new_session=not terminal, **kwargs)
        record.update(process_state='running', active_child=child.pid)
        persist()
        while True:
            try:
                code = child.wait(timeout=5)
                completed = True
                return code
            except subprocess.TimeoutExpired:
                if progress:
                    progress()
    finally:
        uncertain = False
        if child is not None:
            if completed:
                if not terminal:
                    # wait() reaped the leader. Never signal a possibly reused ID.
                    try:
                        os.killpg(child.pid, 0)
                    except ProcessLookupError:
                        pass
                    else:
                        uncertain = True
            elif child.returncode is not None:
                # wait() may reap during its KeyboardInterrupt grace period.
                # Never signal a recycled PID/group after that point.
                uncertain = True
            else:
                # No wait/poll has reaped this leader in this branch.
                if not terminal:
                    try:
                        os.killpg(child.pid, signal.SIGTERM)
                        time.sleep(0.05)
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    except PermissionError:
                        # macOS may reject SIGKILL for a group whose leader exited
                        # after SIGTERM but has not been reaped. Reap only our child;
                        # never send another signal once its PID could be reused.
                        if child.poll() is None:
                            raise
                        try:
                            os.killpg(child.pid, 0)
                        except ProcessLookupError:
                            pass
                        else:
                            uncertain = True
                else:
                    child.terminate()
                    uncertain = True
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
        if uncertain:
            record['process_state'] = 'uncertain'
        else:
            record.pop('process_state', None)
            record.pop('active_child', None)
        persist()
        if uncertain and completed:
            raise RuntimeError('Child process group remains after tool exit; files preserved.')


class Tool:
    """A helper that was checked and is held: the folder it is in is open (reached from the
    data root down, never through a link), the file itself is open, and `info` is what it
    was when its bytes were checked through that descriptor. It is started from the held
    folder, not through its path, and looked at once more in the new process immediately
    before it is started. macOS cannot start a program from a descriptor, so the name in
    the held folder is still resolved by the system when it starts the program: a file
    exchanged under that name in the moment between that last look and the start would be
    started. Moving or replacing any folder above it changes nothing."""

    def __init__(self, folder, name, descriptor, info):
        self.folder, self.name, self.descriptor, self.info = folder, name, descriptor, info

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if self.descriptor is not None:
            os.close(self.descriptor)
            self.descriptor = None
        self.folder.close()

    def check(self):
        """The folder is still where it was opened, the name in it is still the checked
        file, and that file was not written to since."""
        self.folder.verify()
        now, held = self.folder.find(self.name), os.fstat(self.descriptor)
        same = (now is not None and os.path.samestat(now, self.info)
                and (held.st_size, held.st_mtime_ns, held.st_ctime_ns, held.st_nlink)
                == (self.info.st_size, self.info.st_mtime_ns, self.info.st_ctime_ns, self.info.st_nlink))
        if not same:
            raise RuntimeError('The Keychain helper (' + self.folder.path(self.name) + ') is not the file that was '
                               'checked: it was moved, replaced or changed.')

    def enter(self):
        # In the new process, just before the helper replaces it.
        os.fchdir(self.folder.fd)
        self.check()


NOT_STARTED = ('The Keychain helper was not started: it, or a folder it is in, was moved, replaced or changed after it '
               'was checked. Nothing was asked of the Keychain and nothing was removed.')


def tracked_call(command, *, record, persist, settle=None, before=None, tool=None, **kwargs):
    """Track small synchronous bridge operations without persisting secret output.

    subprocess.run reaps the direct command on ordinary completion. Interrupted
    calls remain uncertain: cleanup cannot race a native authorization operation.

    `before()` is the caller's last look: it runs after the record says the helper is about
    to start and immediately before it is started, so nothing the caller checked earlier can
    have changed during a save in between. If it raises, the helper is not started and the
    record says so.

    `tool` is the helper as it was checked and is held (see Tool). It is started from its
    held folder and looked at again in the new process; when that look fails, nothing was
    started and the record says so.

    `settle(result)` writes what the answer means into the record. It runs before the one
    write that ends the call, so the record is never saved looking idle and undecided
    after the tool has answered. An answer that is not one (the helper was stopped by a
    signal) leaves the record uncertain: what the helper did is then not known.

    The helper inherits the data-root lock. If this process dies first, the lock stays
    taken until the helper has ended, so nothing can ask the same question again, or act
    on a guess about the answer, while the first request may still take effect. The record
    says which lock that is (`helper_under_lock`: the data folder and the lock file, by
    file number) for as long as the call is open: a later command that holds that very
    lock then knows the helper is over (see helper_ended).
    """
    record['process_state'] = 'starting'
    record.pop('helper_under_lock', None)
    if _held is not None:
        record['helper_under_lock'] = lock_identity()
    persist()

    def unstarted():
        record.pop('process_state', None)
        record.pop('helper_under_lock', None)
        persist()
    try:
        if before is not None:
            before()
        if tool is not None:
            tool.check()
    except BaseException:
        # Nothing was started.
        unstarted()
        raise
    if tool is not None:
        kwargs.update(executable='./' + tool.name, preexec_fn=tool.enter)
    if _held is not None:
        kwargs['pass_fds'] = (*kwargs.get('pass_fds', ()), *_held)
    check = kwargs.pop('check', False)
    try:
        result = subprocess.run(command, **kwargs)
    except subprocess.SubprocessError as error:
        if tool is not None and 'preexec_fn' in str(error):
            # The last look, in the new process, refused: the helper never ran.
            unstarted()
            raise RuntimeError(NOT_STARTED)
        record['process_state'] = 'uncertain'
        persist()
        raise
    except BaseException:
        record['process_state'] = 'uncertain'
        persist()
        raise
    if result.returncode < 0:
        # Stopped by a signal before it answered: what it did is not known.
        record['process_state'] = 'uncertain'
        if settle:
            settle(result)
        persist()
        if check:
            raise subprocess.CalledProcessError(result.returncode, command)
        return result
    record.pop('process_state', None)
    record.pop('helper_under_lock', None)
    if settle:
        settle(result)
    persist()
    if check and result.returncode:
        raise subprocess.CalledProcessError(result.returncode, command)
    return result
