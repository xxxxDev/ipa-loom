"""The cleanup receipt (cleanup.json) and the mark a reset leaves in an installation, read
one way by every command.

A receipt is judged as a whole before anything is decided from it. One field that says
"finished" does not outweigh others that describe a cleanup still under way: a receipt that
fits no known shape stops the command, and is never a reason to begin afresh. A receipt is
also held against the installation folder: a folder that carries the mark of a reset the
receipt does not describe stops every command, whatever the receipt says by itself.

Every shape is exact: the keys a shape has are all required, each of its own type, a key
written twice is refused, and only the combinations a cleanup can really leave are known.

An unfinished reset's receipt also carries a seal over what it says (which installation,
how far the reset got, what is known of the Keychain item, what the moved folder held),
made with a key the receipt itself holds. A receipt in which one of those was changed,
added or taken out without the seal being made again fits no shape. The seal is not a
secret: someone who rewrites the receipt and makes every seal again with its key has
replaced the engine's record as a whole, which nothing kept in the same folder can tell
from the engine's own writing.
"""
import hashlib
import hmac
import json
import re

import runtime

# 4: the receipt is sealed, the list of what the installation held is part of it and is
# written before the folder is moved. (3 was only ever written by unreleased builds; a
# receipt of that format is refused like any other that fits no shape.)
FORMAT = 4
HEX32 = re.compile(r'[0-9a-f]{32}')
HEX64 = re.compile(r'[0-9a-f]{64}')
# Written inside an installation before a reset is recorded for it, and removed last: it
# says which reset a folder belongs to even when only part of the folder is left, and
# whether that reset had learned that the Keychain item was gone before it moved the folder.
MARK = '.reset-transaction'
CHECK = (' To give that cleanup up instead: make sure no IPA Loom command and no keychain-bridge process is still '
         'running, then move cleanup.json, and the file .local/' + MARK + ' if there is one, out of the data folder '
         '(keep them until you are sure). Nothing is removed by that; a Keychain item (service '
         'io.ipaloom.file-keyring.v1) stays until you delete it in Keychain Access.')
DAMAGED = ('The cleanup receipt (cleanup.json) is damaged or contradicts itself, so the cleanup it '
           'describes cannot be continued safely and no other command will act on it. Nothing was '
           'removed and nothing was asked of the Keychain. Check the data folder against what the receipt says.' + CHECK)
FINISHED_KEYS = {'action', 'status', 'ended'}
RUNS_KEYS = {'action', 'status', 'started'}
# What the versions before resumable resets wrote for an unfinished cleanup.
OLD_RUNS_KEYS = RUNS_KEYS | {'keychain_done', 'keychain_account'}
LEGACY_NEEDS = {'action', 'status', 'keychain_done', 'keychain_account'}
LEGACY_KEYS = LEGACY_NEEDS | {'started', 'process_state'}
RESET_NEEDS = {'action', 'status', 'format', 'transaction', 'key', 'phase', 'keychain', 'keychain_account',
               'installation', 'kept', 'started', 'seal'}
# `listed`: what the installation held when it was written down, just before it was moved
# aside (see entry.reset). `helper_under_lock`: which lock an open helper call was made
# under (see processes.tracked_call); only ever beside `process_state`.
RESET_KEYS = RESET_NEEDS | {'process_state', 'helper_under_lock', 'listed'}
KINDS = (0o040000, 0o100000, 0o120000, 0o010000, 0o140000, 0o020000, 0o060000)
# What a tracked helper call leaves in a record while it runs or when it was cut short.
# 'running' is only written for longer tools, which no cleanup starts.
CHILD_STATES = ('starting', 'running', 'uncertain')
HELPER_STATES = ('starting', 'uncertain')
MARK_KEYS = {'transaction', 'account', 'step', 'seal', 'adopts'}
STEPS = ('claimed', 'released')


def hex32(value):
    return isinstance(value, str) and bool(HEX32.fullmatch(value))


def path():
    # The data root is read where it is used, not kept from the time this module was loaded.
    return runtime.safe(runtime.ROOT / 'cleanup.json')


load = runtime.load_json


def read():
    """The receipt, or {} when there is none. One that cannot be read stops everything."""
    where = path()
    if not runtime.present(where):
        return {}
    try:
        data = load(where.read_text())
    except ValueError:
        data = None
    if not isinstance(data, dict) or not data:
        raise RuntimeError('Unreadable cleanup receipt (cleanup.json); nothing was removed. ' + DAMAGED)
    return data


def _listed_sound(listed):
    """A list of what an installation held: relative paths inside it, each with a file
    number and a kind. No path leads out of the folder or names the folder itself."""
    if not isinstance(listed, dict):
        return False
    for name, what in listed.items():
        parts = name.split('/') if isinstance(name, str) else ['']
        if any(part in ('', '.', '..') or '\x00' in part for part in parts) or parts[0] == MARK:
            return False
        if not (isinstance(what, list) and len(what) == 2 and all(type(n) is int for n in what) and what[1] in KINDS):
            return False
    return True


def state_seal(state):
    """The seal of an unfinished reset's receipt: over the reset, its account, the folder,
    how far it got, what is known of the Keychain item, the folders it keeps, and the list
    of what the installation held. See the note at the top about what a seal shows."""
    where, listed = state.get('installation'), state.get('listed')
    text = json.dumps([state.get('format'), state.get('transaction'), state.get('keychain_account'),
                       where.get('inode') if isinstance(where, dict) else None, state.get('phase'),
                       state.get('keychain'), sorted(state.get('kept') or []),
                       sorted(listed.items()) if isinstance(listed, dict) else None])
    return hmac.new(bytes.fromhex(state['key']), text.encode(), hashlib.sha256).hexdigest()


def write(state):
    """Save an unfinished reset's receipt, sealed as it now stands."""
    state['seal'] = state_seal(state)
    runtime.save(path(), state)


def _reset_sound(previous):
    keys, account = set(previous), previous.get('keychain_account')
    where, chain, phase = previous.get('installation'), previous.get('keychain'), previous.get('phase')
    kept, child = previous.get('kept'), previous.get('process_state')
    sound = (RESET_NEEDS <= keys <= RESET_KEYS and type(previous['format']) is int and previous['format'] == FORMAT
             and hex32(previous['transaction'])
             and isinstance(previous['key'], str) and bool(HEX64.fullmatch(previous['key']))
             and phase in ('authorize', 'files', 'rest') and chain in ('none', 'pending', 'requested', 'deleted')
             and (account is None or hex32(account))
             and isinstance(kept, list)
             and all(isinstance(name, str) and name.startswith('.reset-') and '/' not in name for name in kept)
             and (where is None or (isinstance(where, dict) and set(where) == {'device', 'inode'}
                                    and all(type(value) is int for value in where.values())))
             and ('process_state' not in previous or child in HELPER_STATES))
    if not sound:
        return False
    if 'helper_under_lock' in previous:
        lock = previous['helper_under_lock']
        if child is None or not (isinstance(lock, list) and len(lock) == 2 and all(type(n) is int for n in lock)):
            return False
    # The list is written before the Keychain item is asked to go, and is there until the
    # folder it describes is gone.
    if 'listed' in previous and not (phase in ('authorize', 'files') and _listed_sound(previous['listed'])):
        return False
    # What the receipt says is what its reset wrote: one thing changed, added or taken out
    # by hand does not carry the seal.
    if not (isinstance(previous['seal'], str) and HEX64.fullmatch(previous['seal'])
            and hmac.compare_digest(previous['seal'], state_seal(previous))):
        return False
    if where is None:
        # Nothing was installed when the reset began: only the rest is removed, no helper runs.
        return account is None and chain == 'none' and phase == 'rest' and child is None
    # Files go only once the Keychain item is recorded as deleted, and the helper is only
    # ever asked while the installation is still to be removed.
    if not (account is not None and chain != 'none' and (chain == 'deleted') == (phase != 'authorize')):
        return False
    # A helper is recorded as started only after the receipt says an answer is awaited
    # (requested), or for the look that is taken before the files are moved.
    return child is None or (phase, chain) in (('authorize', 'requested'), ('files', 'deleted'))


def kind(previous):
    """What a receipt says: 'none', 'finished', 'other' (an unfinished cleanup that is not a
    reset), or for an unfinished reset 'current' or 'legacy'. Raises for any other content."""
    if not previous:
        return 'none'
    keys, status, action = set(previous), previous.get('status'), previous.get('action')
    if action not in ('--reset', '--clean-runs') or status not in ('started', 'passed'):
        raise RuntimeError(DAMAGED)
    if 'process_state' in previous and previous['process_state'] not in CHILD_STATES:
        raise RuntimeError(DAMAGED)
    if status == 'passed':
        # A finished receipt carries nothing of the work: anything left over from an
        # unfinished one means the word "passed" was not written by a cleanup that finished.
        if keys != FINISHED_KEYS or not isinstance(previous['ended'], str):
            raise RuntimeError(DAMAGED)
        return 'finished'
    if 'started' in previous and not isinstance(previous['started'], str):
        raise RuntimeError(DAMAGED)
    if action == '--clean-runs':
        # Both shapes say when the cleanup began.
        old = RUNS_KEYS <= keys <= OLD_RUNS_KEYS and previous.get('keychain_done', False) is False \
            and previous.get('keychain_account') is None
        if not (keys == RUNS_KEYS or old):
            raise RuntimeError(DAMAGED)
        return 'other'
    if keys & {'format', 'transaction', 'key', 'phase', 'keychain', 'installation', 'kept', 'seal', 'listed'}:
        if not _reset_sound(previous):
            raise RuntimeError(DAMAGED)
        return 'current'
    # What the versions before resumable resets wrote. While their helper was being asked
    # the receipt had no `started`; every other shape they left has all of these keys.
    account = previous.get('keychain_account')
    if LEGACY_NEEDS <= keys <= LEGACY_KEYS and type(previous['keychain_done']) is bool \
            and (account is None or hex32(account)):
        return 'legacy'
    raise RuntimeError(DAMAGED)


def seal(state, step, adopts=None):
    """What a mark has to carry for its words to count: made with the key that only the
    receipt of the same reset holds, over the reset, its account, the folder and the step.
    A mark whose step was changed does not carry it. The seal names the recorded folder by
    its file number; it does not know where it sits, so a mark copied into another folder
    is told apart by that folder not being the recorded one, which every user of a mark
    checks beside it. (Someone who works the seal out from the receipt's key can still make one; that is
    replacing every piece of evidence at once, which nothing kept on the same disk can
    tell from the engine's own writing.)"""
    text = json.dumps([state['transaction'], state['keychain_account'], state['installation']['inode'], step, adopts])
    return hmac.new(bytes.fromhex(state['key']), text.encode(), hashlib.sha256).hexdigest()


def new_mark(state, step, adopts=None):
    mark = {'transaction': state['transaction'], 'account': state['keychain_account'], 'step': step,
            'seal': seal(state, step, adopts)}
    if adopts is not None:
        mark['adopts'] = adopts
    return mark


def own_mark(mark, state):
    """Whether a mark is this reset's, word for word as this reset wrote it."""
    return (mark is not None and state.get('installation') is not None
            and mark['transaction'] == state['transaction'] and mark['account'] == state['keychain_account']
            and hmac.compare_digest(mark['seal'], seal(state, mark['step'], mark.get('adopts'))))


def parse_mark(text, where):
    try:
        mark = load(text)
    except ValueError:
        mark = None
    if not (isinstance(mark, dict) and {'transaction', 'account', 'step', 'seal'} <= set(mark) <= MARK_KEYS
            and hex32(mark['transaction']) and hex32(mark['account']) and mark['step'] in STEPS
            and isinstance(mark['seal'], str) and HEX64.fullmatch(mark['seal'])
            and isinstance(mark.get('adopts', ''), str)):
        raise RuntimeError('Unreadable reset mark in ' + str(where) + '; that folder was kept and nothing was removed.')
    return mark


def read_mark(folder):
    """The mark a reset left in a folder, or None when it carries none. A mark that cannot
    be read or does not have a mark's shape raises: it is not the same as no mark."""
    where = runtime.safe(folder / MARK)
    try:
        if not runtime.present(where):
            return None
    except NotADirectoryError:
        return None
    return parse_mark(where.read_text(), folder.name)


def judged():
    """The receipt and what it says (see `kind`), once it has also been held against the
    installation: a folder at .local that carries a reset's mark belongs to an unfinished
    reset. When the receipt does not describe that reset (there is none, it says a cleanup
    finished, or it is for another reset or account), someone changed one of the two, and
    no command acts on either."""
    previous = read()
    what = kind(previous)
    local = runtime.ROOT / '.local'
    mark = read_mark(local)
    if mark is None:
        return previous, what
    if what == 'current' and mark['transaction'] == previous['transaction'] \
            and mark['account'] == previous['keychain_account']:
        return previous, what
    if what == 'legacy' and mark.get('adopts') == path().read_text() and mark['account'] == previous.get('keychain_account'):
        # Left by a first try at continuing that older reset, which stopped before its receipt was written.
        return previous, what
    raise RuntimeError('The installation at .local carries the mark of a reset (.local/' + MARK + ') that the cleanup '
                       'receipt does not describe: the receipt is '
                       + {'none': 'missing', 'finished': 'one of a finished cleanup', 'other': 'for another cleanup'}.get(
                           what, 'for another reset or account')
                       + '. One of the two was changed by hand, so nothing was removed and nothing was asked of the '
                       'Keychain. If cleanup.json was moved away or replaced, put the original back and run '
                       '--reset --apply again.' + CHECK)


def unfinished():
    """For a command that is not a cleanup: None when there is no receipt or a finished one,
    otherwise the action of the cleanup that has to be finished first. A receipt that cannot
    be read, fits no shape, or does not agree with the installation's mark raises."""
    previous, what = judged()
    return None if what in ('none', 'finished') else previous['action']
