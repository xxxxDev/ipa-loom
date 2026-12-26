#!/usr/bin/env python3
"""IPA Loom's user entry point."""
import os
import secrets
import stat
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path

from runtime import ROOT, safe, ensure, inspect, present, names, load_json
from setup import LOCAL, STAGE, JOURNAL, clean_pending, ready, remove_tree, setup, validate_tools, model_files, held_helper
from setup import one_voice
from runtime import save, now
from processes import assert_idle, assert_quiescent, helper_ended, tracked_call, locked, busy, BUSY, MOVED
import receipt as receipts
from receipt import hex32, read_mark
import pinned
import shelf

RUN_NAMES = ['Apps', '.runtime', 'diagnostics']
RESET_NAMES = ['Apps', '.local', '.runtime', 'diagnostics', 'records', 'setup.json']
RESET_MARK = receipts.MARK
BY_HAND = receipts.CHECK.replace('that cleanup', 'this reset')
TOOL_ERRORS = (OSError, ValueError, KeyError, RuntimeError, TypeError, AttributeError)
UNCHECKED = ('Whether the Keychain item is still there could not be checked: the Keychain refused, or the '
             'check was cancelled or cut short. Nothing was removed; run --reset --apply again to check again.')
SEPARATE = (' The unfinished setup beside it (.setup) is a separate matter: once the reset is settled, one way or the '
            'other, run --recover.')
STAGED = ('An earlier setup did not finish, and this command does not roll it back. '
          'Run --recover first; nothing was removed.')
SERVICE = 'io.ipaloom.file-keyring.v1'


def not_the_one(asked):
    return ('What is at .local is not the installation this reset began with, or '
            + ('it changed while the Keychain was being asked. It was kept and nothing was removed.' if asked else
               'its mark or tools no longer agree with the receipt. It was kept, and nothing was asked of the Keychain.')
            + ' Check it before removing anything yourself.' + BY_HAND)


def waiting(previous, kind):
    """An unfinished reset that does not know what became of a Keychain request: one whose
    deletion has no recorded answer, or whose helper was cut short."""
    return kind == 'current' and (previous.get('keychain') == 'requested' or 'process_state' in previous)


def old_helper(previous, kind):
    """What to say of a reset that an earlier version left while its Keychain helper was
    running, or None. That version's helper did not keep the lock, so holding the lock now
    does not show that it has ended, and nothing recorded what it did. The same words in
    every command; nothing is asked again and nothing is removed."""
    if kind != 'legacy' or not previous.get('process_state'):
        return None
    account = previous.get('keychain_account')
    return ('A reset begun by an earlier version of IPA Loom was interrupted while its Keychain helper was running, and '
            'that version left no way to tell that the helper has ended or what it did. Nothing was changed and nothing '
            'was asked of the Keychain. Check two things yourself. First, that no keychain-bridge process is still '
            'running (Activity Monitor, or: pgrep -fl keychain-bridge); while one is, do not go on. Second, in Keychain '
            'Access, whether the item of service ' + SERVICE
            + (' with account ' + account if hex32(account) else '') + ' is still there: that is what the old reset did '
            'not record. Once no such process is running, move cleanup.json out of the data folder and keep it, then '
            'run --reset --apply: it begins a new reset of the installation that is there and asks for its item to be '
            'deleted, which does no harm when the item is already gone.')


def stage_of_another():
    """What to say when an unfinished setup stands beside an installation it is not for, or
    None. Recovery cannot roll such a setup back (it is not this installation's), and a
    reset does not remove a setup, so each would send the person to the other. Neither
    acts; the one way on is said, the same in every command."""
    if not (present(safe(STAGE)) and present(safe(LOCAL))):
        return None
    try:
        staged = load_json(safe(JOURNAL).read_text()).get('account')
    except (OSError, ValueError, AttributeError):
        staged = None
    installed = recorded_account(LOCAL)
    if hex32(staged) and staged == installed:
        return None
    return ('An unfinished setup (the folder .setup, recorded in setup.json'
            + (' for Keychain account ' + staged if hex32(staged) else ', which does not say for which installation')
            + ') stands beside an installation at .local that it is not for'
            + (' (its account is ' + installed + ')' if installed else '')
            + '. Recovery cannot roll that setup back, because it is not this installation\'s, and a reset does not '
            'remove a setup, so no command goes on by itself. Nothing was changed and nothing was asked of the '
            'Keychain. Check what .setup is. If nothing in it is wanted, move .setup and setup.json out of the data '
            'folder (keep them until you are sure), then run --reset --apply or --doctor again. If that setup had got '
            'as far as the Keychain, its item (service ' + SERVICE + (', account ' + staged if hex32(staged) else '')
            + ') stays until you delete it in Keychain Access.')


def folder_identity(path):
    """What tells this folder from another one put at the same path later."""
    info = os.lstat(safe(path))
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise RuntimeError('Unexpected item at ' + path.name + '; nothing was removed.')
    return {'device': info.st_dev, 'inode': info.st_ino}


def same_folder(path, state):
    """Whether the folder is the one the receipt recorded. The file number decides: a
    volume's device number can change when it is mounted again, the number of a folder on
    it does not."""
    return folder_identity(path)['inode'] == state['installation']['inode']


def recorded_account(local):
    """The Keychain scope an installation folder names, or None when it names none."""
    try:
        # Read strictly: a file that names the account twice names none.
        account = load_json(safe(local / 'tools.json').read_text()).get('keychain_account')
    except (ValueError, AttributeError):
        return None
    return account if hex32(account) else None


def whole_installation():
    """The Keychain scope of the installation at .local, once its tools have validated."""
    config = validate_tools()
    if not hex32(config.get('keychain_account', '')):
        raise ValueError('Invalid Keychain account.')
    return config


def trusted_account():
    return whole_installation()['keychain_account']


def other_moved_folders(own):
    return [name for name in names(ROOT) if name.startswith('.reset-') and name != own]


def misplaced(state, aside, strict=False):
    """Nothing that a reset must not remove may sit inside what it removes. The whole data
    folder is gone through, at every depth: the installation this reset is for must be at
    .local or at the reset's own name for it, and a reset's mark may be nowhere but there
    and in the folders other resets moved aside (which are kept). Found anywhere else, by
    what the folder is or by a mark, it is kept and the reset stops: nothing shows how it
    got there, and no other folder's absence proves that it was removed. A folder or mark
    that cannot be looked at stops the reset as well; it is never taken for an absence.
    (A folder closed to its own owner cannot be gone through here; what is in it is looked
    at when it is removed, see `forbidden`.) With `strict`, for the moment in which the
    installation is at neither of its two places and nothing shows that this reset removed
    it: a folder that cannot be looked into stops the reset too, since the installation
    may be in it."""
    where = state['installation']
    asides = set(other_moved_folders(aside.name))
    # This reset's own folder, emptied and cut off as it was being removed, is not an
    # installation put somewhere: the reset removes it when it goes on.
    done_with = set(emptied(state)) if state.get('phase') == 'files' else set()

    def closed(path):
        return RuntimeError('The installation this reset began with is at neither .local nor ' + aside.name + ', and '
                            + str(path) + ' cannot be looked into, so it cannot be ruled out that the installation was '
                            'moved in there. Nothing more was removed and the reset is not finished. Make that folder '
                            'readable, or move it out of the data folder, then run --reset --apply again.')

    def stop(error):
        if isinstance(error, PermissionError):
            if strict:
                raise closed(getattr(error, 'filename', None) or 'a folder in the data folder')
            return
        raise error
    for folder, folders, files in os.walk(ROOT, onerror=stop):
        here = Path(folder)
        if here == ROOT:
            folders[:] = [name for name in folders if name not in (LOCAL.name, aside.name, STAGE.name)
                          and name not in done_with]
        for name in folders:
            try:
                info = os.lstat(here / name)
            except PermissionError:
                if strict:
                    raise closed(here / name)
                continue
            if where is not None and stat.S_ISDIR(info.st_mode) and info.st_ino == where['inode']:
                raise RuntimeError('The installation this reset began with is at ' + str((here / name).relative_to(ROOT))
                                   + ', where this reset did not put it. It was kept and nothing was removed; check it '
                                   'before removing anything yourself. To go on with the reset, move it back to .local '
                                   'and run --reset --apply again.' + BY_HAND)
        if RESET_MARK in files or RESET_MARK in folders:
            mark = read_mark(here)
            if here.parent == ROOT and here.name in asides and mark['transaction'] != state['transaction']:
                continue
            raise RuntimeError('A folder that carries the mark of a reset is at ' + str(here.relative_to(ROOT))
                               + ', where this reset did not put it. It was kept and nothing was removed; check it '
                               'before removing anything yourself.' + BY_HAND)


def forbidden(scope_name, installation=None):
    """Looked at again at the moment of removal, folder by folder: what `misplaced` looks
    for. Returns the check `remove_tree` runs on each folder before it removes from it."""
    def check(folder, found):
        if RESET_MARK in found:
            raise RuntimeError('A folder that carries the mark of a reset is at ' + folder.path() + '. It was kept; '
                               'the removal stopped there.')
        if installation is not None and folder.info.st_ino == installation['inode']:
            raise RuntimeError('The installation this reset began with is at ' + folder.path() + '. It was kept; '
                               'the removal stopped there.')
    return check


def new_state(started=None):
    transaction = uuid.uuid4().hex
    return {'action': '--reset', 'status': 'started', 'format': receipts.FORMAT, 'transaction': transaction,
            'key': secrets.token_hex(32), 'phase': 'rest', 'keychain': 'none', 'keychain_account': None,
            'installation': None, 'kept': other_moved_folders('.reset-' + transaction), 'started': started or now(),
            'seal': ''}


def write_mark(folder, state, step, adopts=None):
    save(safe(folder / RESET_MARK), receipts.new_mark(state, step, adopts))


def claim(state, receipt, account, phase, keychain, adopts=None):
    """Bind a reset to the installation at .local: the folder is marked first, then the
    receipt is written, so a receipt always describes a folder that carries its mark."""
    state.update(phase=phase, keychain=keychain, keychain_account=account, installation=folder_identity(LOCAL))
    write_mark(LOCAL, state, 'claimed', adopts)
    receipts.write(state)


def new_installation():
    """The Keychain scope of the installation a new reset would be for. Its tools must
    validate before anything is recorded: they are what will delete its Keychain item."""
    try:
        return trusted_account()
    except TOOL_ERRORS as error:
        raise RuntimeError('The installation under .local is incomplete, was changed, or does not say one thing only ('
                           + str(error) + '), so its Keychain item cannot be identified; nothing was removed and '
                           'nothing was asked of the Keychain. Check that folder; to discard it, move it out of the '
                           'data folder yourself and run --reset --apply again.')


def begin_reset(receipt):
    """A new reset, bound to the installation at .local when there is one."""
    state = new_state()
    if not present(safe(LOCAL)):
        receipts.write(state)
        return state
    claim(state, receipt, new_installation(), 'authorize', 'pending')
    return state


def judge_legacy(previous):
    """Whether a reset an earlier version left unfinished can be continued, decided without
    changing anything; raises with the reason when it cannot. Its receipt names an account
    and whether that account's Keychain item was deleted, and nothing about the folder. It
    is continued only when the installation is gone, or is a whole, finished installation
    of that account that no reset has marked: tools that validate and a tools.json that
    says one thing only, set up to the end, with a model that is a plain file of this user
    that can be read and has something in it. Anything less cannot be told from a folder
    put there since, so it is kept for the person to check. Even then the folder is only as
    much the original as those facts show (a whole copy of the same installation cannot be
    told from it); what the old receipt says about the Keychain is asked of the helper
    again, not believed. Returns the text of the old receipt when there is an installation
    to claim, else None."""
    account, done = previous.get('keychain_account'), previous['keychain_done']
    if not present(safe(LOCAL)):
        if account is not None and not done:
            raise RuntimeError('The unfinished reset had not deleted its Keychain item, and the installation it was '
                               'for is no longer at .local. Nothing was removed. Put that folder back and run '
                               '--reset --apply again.' + BY_HAND)
        return None
    if account is None:
        raise RuntimeError('The unfinished reset began with no installation, and one is at .local now. It was kept; '
                           'check it before removing anything yourself.')

    def unmatched(why):
        return RuntimeError('What is under .local cannot be matched to the unfinished reset of an earlier version ('
                            + why + '), so it was kept, nothing was removed and nothing was asked of the Keychain. A '
                            'whole installation has valid tools, a tools.json that names each thing once, was set up '
                            'to the end, and has its model as a readable file under models; check that folder against '
                            'that, and check in Keychain Access whether the item of service ' + SERVICE
                            + ' with account ' + account + ' is still there.' + BY_HAND)
    # The one mark accepted is the one an earlier try at this same adoption left.
    proof = receipts.path().read_text()
    mark = read_mark(LOCAL)
    if mark is not None and not (mark['step'] == 'claimed' and mark['account'] == account and mark.get('adopts') == proof):
        raise RuntimeError('.local carries the mark of another reset than the unfinished one of an earlier version, '
                           'so it was kept and nothing was removed. Check that folder before removing anything yourself.')
    try:
        config = whole_installation()
        whole = config.get('initialized') is True and bool(model_files())
    except TOOL_ERRORS as error:
        raise unmatched(str(error) or type(error).__name__)
    if not whole:
        raise unmatched('it was not set up to the end, or has no model')
    if config['keychain_account'] != account:
        raise RuntimeError(not_the_one(False))
    return proof


def adopt_legacy(previous, receipt):
    """Continue a reset an earlier version left unfinished (see judge_legacy)."""
    account, done = previous.get('keychain_account'), previous['keychain_done']
    proof = judge_legacy(previous)
    state = new_state(previous.get('started'))
    if proof is None:
        receipts.write(state)
        return state
    claim(state, receipt, account, 'files' if done else 'authorize', 'deleted' if done else 'pending', adopts=proof)
    return state


def confirm_installation(state, asked=False):
    """.local must be the very installation this reset was recorded for: the same folder,
    carrying this reset's own mark with its seal, with tools that still validate and name
    that account. Returns its mark."""
    if not present(safe(LOCAL)):
        raise RuntimeError('The installation this reset began with is no longer at .local. Nothing was removed. '
                           'Put that folder back and run --reset --apply again.' + BY_HAND)
    mark = read_mark(LOCAL) if same_folder(LOCAL, state) else None
    if not receipts.own_mark(mark, state):
        raise RuntimeError(not_the_one(asked))
    try:
        account = trusted_account()
    except TOOL_ERRORS:
        raise RuntimeError(not_the_one(asked))
    if account != state['keychain_account']:
        raise RuntimeError(not_the_one(asked))
    return mark


def guard(state, aside, asked=False):
    """Held before every request to the Keychain helper (as the last thing before it is
    started, after every save) and again when it has answered, before the answer is acted
    on: the installation is still the one, and the place it will be moved to is still free.
    Returns the installation's mark."""
    if present(aside):
        raise RuntimeError(aside.name + ' already exists, so the installation cannot be moved aside. Nothing was removed'
                           + ('.' if asked else ', and nothing was asked of the Keychain.')
                           + ' Check what that is and move it away, then run --reset --apply again.')
    return confirm_installation(state, asked)


def ask(state, persist, aside, action, **kwargs):
    """One request to the installation's Keychain helper. While the installation is still
    to be authorized the receipt says first that an answer is awaited; if the last look
    then stops the request, the receipt goes back to what it said, since nothing was sent."""
    was = state['keychain']

    def last_look():
        try:
            guard(state, aside)
            tool.check()
        except BaseException:
            state['keychain'] = was
            raise
    # The helper is checked through a descriptor and held from here to the request: it is
    # started from its held folder, not through a path that could come to lead elsewhere.
    try:
        tool = held_helper(LOCAL)
    except TOOL_ERRORS:
        raise RuntimeError(not_the_one(False))
    with tool:
        if state['phase'] == 'authorize':
            state['keychain'] = 'requested'
        return tracked_call([str(LOCAL / 'bin/keychain-bridge'), action, state['keychain_account']], record=state,
                            persist=persist, before=last_look, tool=tool, **kwargs)


def look(state, persist, aside):
    """Ask the helper whether the installation's Keychain item is there: 0 yes, 44 no. The
    installation is held against the receipt again before the answer is returned."""
    seen = ask(state, persist, aside, 'get', stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
    guard(state, aside, asked=True)
    return seen


def delete_item(state, persist, aside):
    """Have the installation's Keychain item deleted."""
    def settle(result):
        if result.returncode == 0:
            state.update(keychain='deleted', phase='files')
        elif result.returncode > 0:
            # The helper answered: it did not delete the item. Nothing has been done that
            # the list would have to hold to; the next attempt writes it anew.
            state['keychain'] = 'pending'
            state.pop('listed', None)

    code = ask(state, persist, aside, 'delete', settle=settle).returncode
    if code > 0:
        raise RuntimeError('The Keychain item was not deleted: the helper answered ' + str(code) + ' (refused or '
                           'cancelled). Nothing was removed; run --reset --apply again.')
    if code < 0:
        raise RuntimeError('The Keychain helper was stopped (signal ' + str(-code) + ') before it answered, so it is not '
                           'known whether the Keychain item was deleted. Nothing else was removed. Run --reset --apply '
                           'again: it first asks whether the item is still there. Every other command waits for that.')


def write_down(state, top):
    """Write into the receipt what the installation at .local holds (path inside it -> file
    number and kind, at every depth), through the held-open data folder. This is done once,
    before the reset asks for anything to be deleted: the list is in the receipt, under its
    seal, before the Keychain item goes. Every later attempt removes from that list and not
    from what it finds, so something that came into the folder since, at any point after
    the first thing this reset had done, is never taken for the installation's. The reset's
    own mark is not in the list; it is rewritten before the move and is told by its seal."""
    found = top.inventory(LOCAL.name, repair=True)
    listed = {}
    for path, what in found.items():
        inside = path[len(LOCAL.name) + 1:]
        if not inside or inside == RESET_MARK:
            continue
        if what[0] != top.info.st_dev:
            raise RuntimeError('.local holds something of another volume (' + inside + '), so it was kept and nothing '
                               'was removed.')
        listed[inside] = [what[1], what[2]]
    state['listed'] = listed


def check_moved(moved, state):
    """The folder this reset moved aside and nothing else, looked at through the open
    folder that will then be removed: the recorded folder, carrying this reset's own mark
    with its seal, and a mark that says the Keychain item was known to be gone before the
    folder was moved. A folder someone moved here by hand does not say so, and a mark whose
    words were changed does not carry the seal. The receipt has to hold the list of what
    the installation held, which this reset writes before it moves the folder: without it
    nothing shows what in the folder is the installation's, and what is found there now is
    never written down in its place. Returns (the list, what the mark file is or None)."""
    name = moved.name
    if moved.info.st_ino != state['installation']['inode'] or moved.info.st_uid != os.getuid():
        raise RuntimeError(name + ' is not the folder this reset moved aside, so it was kept.')
    if 'listed' not in state:
        raise RuntimeError(name + ' is where this reset moves the installation, but the receipt does not hold the list '
                           'of what the installation held, which this reset writes before it moves the folder. So this '
                           'reset did not move it there, or the receipt was changed. The folder was kept and nothing '
                           'was removed; check it before removing anything yourself.' + BY_HAND)
    found, at = moved.find(RESET_MARK), RESET_MARK
    if found is None:
        # The mark goes last, and like every file it is given a name of the engine's own
        # for the moment of its removal. A removal cut off in that moment leaves the mark
        # under that name: it is the mark still when it holds this reset's seal.
        for other in moved.names():
            if pinned.going(other) and _sealed_mark(moved, other, state, name):
                found, at = moved.find(other), other
                break
    if found is None:
        # A folder without the mark can only be empty.
        if moved.names():
            raise RuntimeError(name + " does not carry this reset's mark, so it was kept.")
        return _listed(state, moved), None, RESET_MARK
    if not stat.S_ISREG(found.st_mode):
        raise RuntimeError('Unreadable reset mark in ' + name + '; that folder was kept.')
    text, read = moved.read(at)
    mark = receipts.parse_mark(text.decode(), name)
    if not receipts.own_mark(mark, state):
        raise RuntimeError(name + ' is marked for another reset, or its mark was changed, so it was kept. Check it '
                           'before removing anything yourself.' + BY_HAND)
    if mark['step'] != 'released':
        raise RuntimeError(name + ' was not moved there by this reset: its mark does not say that the Keychain '
                           'item was known to be deleted. It was kept. Move it back to .local and run --reset --apply '
                           'again, so the Keychain can be asked.' + BY_HAND)
    tools = moved.find('tools.json')
    if tools is not None:
        try:
            account = load_json(moved.read('tools.json')[0].decode()).get('keychain_account')
        except (ValueError, AttributeError):
            account = None
        if account != state['keychain_account']:
            raise RuntimeError(name + ' names another installation than the one this reset began with, so it was kept.')
    return _listed(state, moved), read, at


def _sealed_mark(moved, other, state, name):
    """Whether a file in the moved-aside folder is this reset's own mark, by its seal."""
    info = moved.find(other)
    if info is None or not stat.S_ISREG(info.st_mode):
        return False
    try:
        return receipts.own_mark(receipts.parse_mark(moved.read(other)[0].decode(), name), state)
    except (RuntimeError, OSError, ValueError):
        return False


def emptied(state):
    """The names in the data folder of this reset's own installation folder, emptied and
    cut off in the moment of its removal: the very folder the reset began with, under a
    name the engine gives an item while it removes it, with nothing in it."""
    where, found = state.get('installation'), []
    if where is None:
        return found
    for other in names(ROOT):
        if pinned.going(other):
            try:
                info = os.lstat(ROOT / other)
                if stat.S_ISDIR(info.st_mode) and info.st_ino == where['inode'] and not os.listdir(ROOT / other):
                    found.append(other)
            except OSError:
                continue
    return found


def finish_emptied(state):
    """Remove what `emptied` found, each as the very folder that was looked at; one that
    is no longer empty is kept and stops the reset."""
    found = emptied(state)
    if found:
        with pinned.root() as top:
            for other in found:
                info = top.find(other)
                if info is not None and stat.S_ISDIR(info.st_mode) and info.st_ino == state['installation']['inode']:
                    top.remove(other, known=info, expected={other: pinned.key(info)})


def _listed(state, moved):
    # File numbers are written down without the volume's number, which a remount changes;
    # everything in the folder is on the volume the folder is on.
    return {path: (moved.info.st_dev, *what) for path, what in state.get('listed', {}).items()}


def remove_installation(moved, listed, mark=None, at=RESET_MARK, state=None):
    """What the receipt's list says the installation held, and nothing else, then the
    reset's mark (as the very file that was read), so what is left of the folder after an
    interruption still says whose it is. It is removed through the open folder that was
    checked: if its name has come to lead elsewhere, nothing is removed, and something that
    came into it since is not in the list, stops the removal and is kept."""
    for name in moved.names():
        if name in (RESET_MARK, at):
            continue
        if name not in listed and cut_off_mark(moved, name, state):
            continue
        moved.remove(name, expected=listed)
    if mark is not None:
        moved.remove(at, known=mark)
    # Now empty: anything in it is not this reset's.
    moved.above.remove(moved.name, known=moved.info, expected={moved.name: pinned.key(moved.info)})


def cut_off_mark(moved, name, state):
    """A write of this reset's mark that was cut off leaves a new file beside the mark,
    which is not in the list. It is removed only when it is certainly nothing of a
    person's: a plain file under the name such a write uses that holds nothing at all, or
    holds this reset's own mark, seal and all. Anything else that is not in the list stops
    the removal and is kept."""
    if not (name.startswith(RESET_MARK + '.') and name.endswith('.tmp')):
        return False
    info = moved.find(name)
    if info is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return False
    if info.st_size != 0 and not (state is not None and _sealed_mark(moved, name, state, moved.name)):
        return False
    return moved.discard(name, pinned.key(info))


def unlisted(state, mark):
    """The Keychain item is known to be gone and the receipt holds no list of what the
    installation held. This version writes the list before it asks for the item to be
    deleted, so that is a receipt of another make or one that was changed. What is in
    .local now cannot be told from what came into it since, so none of it is removed. This
    is decided after the Keychain was asked: an item that is still there sends the reset
    back to deleting it, with a new list, since nothing had been done. (A reset an earlier
    version left unfinished never wrote a list: it is listed when it is taken over, see
    judge_legacy.)"""
    if 'listed' in state or mark.get('adopts') is not None:
        return
    raise RuntimeError('The Keychain item of this reset is gone, and its receipt does not hold the list of what the '
                       'installation held, which a reset writes before it deletes anything. What is in .local now '
                       'cannot be told from what was put there since, so it was kept and nothing was removed. Look at '
                       + str(LOCAL) + ': move out anything of yours, delete that folder yourself, then run '
                       '--reset --apply again.')


def helper_over(state, held=True):
    """A helper call the receipt left open has ended: this command holds the very lock the
    helper was handed (or, for a look without the lock, that lock is free). When the data
    folder or its lock file is not the one the helper was started under, that cannot be
    known, and the reset stops with the way out."""
    if not state.get('process_state'):
        return
    if held:
        assert_quiescent(state, 'cleanup.json', by_hand=BY_HAND.strip())
    elif not helper_ended(state, ROOT) and not busy(ROOT):
        raise RuntimeError(MOVED % ('cleanup.json', BY_HAND.strip()))


def foresee(previous, kind, held=True):
    """Everything `--reset --apply` decides before it writes or asks anything, decided
    without changing anything: the same for a preview, for the removal itself, and for the
    two commands (--doctor, --recover) that say what to do about an unfinished reset.
    Raises with what the removal would say. Nothing here is a promise about the Keychain's
    answer; it only says whether the reset can be gone on with at all."""
    names(ROOT)
    if kind == 'legacy':
        judge_legacy(previous)
        return
    if kind != 'current':
        if present(safe(LOCAL)):
            new_installation()
        return
    state = previous
    helper_over(state, held)
    aside = ROOT / ('.reset-' + state['transaction'])
    misplaced(state, aside)
    if state['phase'] == 'rest':
        return
    if present(safe(LOCAL)):
        # A receipt that says the item is gone and holds no list is settled by the
        # Keychain's answer, which only the removal itself asks for (see `unlisted`).
        guard(state, aside)
        return
    if state['phase'] == 'authorize':
        confirm_installation(state)
    moved = pinned.at(safe(aside))
    if moved is not None:
        with moved:
            check_moved(moved, state)
    elif state['phase'] == 'files':
        nowhere(state, aside)


def nowhere(state, aside):
    """The installation is at neither of its two places in the files phase. Its absence
    alone does not show that this reset removed its own folder: another moved-aside folder
    that this reset does not keep, or a folder that cannot be looked into, stops it."""
    unknown = [name for name in other_moved_folders(aside.name) if name not in state['kept']]
    if unknown:
        raise RuntimeError('The folder this reset moved aside (' + aside.name + ') is not there, but '
                           + ', '.join(unknown) + ' is, and nothing says whose that is. Nothing more was removed. '
                           'Look at what that folder holds: if it is not to be removed, move it out of the data folder; '
                           'then run --reset --apply again.')
    # Nothing written down says that this reset removed it: every folder has to be open to
    # a look before that is believed.
    misplaced(state, aside, strict=True)


def reset(previous, kind, receipt, only_look=False):
    """Remove the installation and its data. Resumable: the receipt says which installation
    the reset is for, that folder carries the reset's sealed mark and is moved to a name of
    the reset's own before any of it is deleted, and every later attempt holds what it finds
    against that record before it acts. A reset that a later run continues, with the
    installation still at .local, never takes the receipt's word for what became of the
    Keychain item: it asks first. Once the folder has been moved aside nothing more is
    asked: the folder is finished from the receipt's sealed list. With `only_look` it goes
    no further than that question and removes nothing. Returns whether the Keychain was
    asked."""
    # The data folder is listed at every step that decides what is whose. If it cannot be
    # listed now, that is found out before anything is changed.
    names(ROOT)
    resumed = kind in ('current', 'legacy')
    if kind == 'current':
        state = dict(previous)
        if state.get('process_state'):
            # Every helper a reset starts keeps the data-root lock for as long as it lives,
            # and the receipt says which lock that was. This command holds that very lock,
            # so the helper has ended; what it did is asked below, never assumed.
            helper_over(state)
            state.pop('process_state', None)
            state.pop('helper_under_lock', None)
            receipts.write(state)
    elif kind == 'legacy':
        state = adopt_legacy(previous, receipt)
    else:
        state = begin_reset(receipt)
    aside = ROOT / ('.reset-' + state['transaction'])
    asked = False

    def persist():
        receipts.write(state)

    misplaced(state, aside)
    if resumed and state['phase'] in ('authorize', 'files') and present(safe(LOCAL)):
        # Continued by a later run, with the installation still in place. Whatever the
        # receipt and the mark say of the Keychain item (deleted, refused, never answered),
        # it is asked while the tools are still here: an item that is there sends the reset
        # back to deleting it, one that is gone is not asked to be deleted again.
        mark = guard(state, aside)
        seen = look(state, persist, aside)
        asked = True
        if seen == 44:
            if state['phase'] == 'authorize':
                state.update(keychain='deleted', phase='files')
                persist()
        elif seen == 0:
            if mark['step'] != 'claimed':
                write_mark(LOCAL, state, 'claimed')
            state.pop('listed', None)
            state.update(phase='authorize', keychain='pending')
            persist()
        else:
            if state['phase'] == 'authorize':
                # The question was put and not answered; the next run asks again.
                state['keychain'] = 'requested'
                persist()
            raise RuntimeError(UNCHECKED)
    if only_look:
        return asked
    if state['phase'] == 'authorize':
        if 'listed' not in state:
            # Before the first thing this reset does that cannot be taken back: what the
            # installation holds is written into the receipt. From the moment the Keychain
            # item is asked to go, that list is what will be removed, however often the
            # reset is cut off and run again.
            guard(state, aside, asked=asked)
            with pinned.root() as top:
                write_down(state, top)
            persist()
        delete_item(state, persist, aside)
    if state['phase'] == 'files':
        if present(safe(LOCAL)):
            # Not moved aside yet. It has to be the marked installation still, and the way
            # clear. The folder is told that its item is gone; then it leaves this name,
            # moved through the held-open data folder with a move that cannot replace
            # anything. What it held was written into the receipt before the item went.
            mark = guard(state, aside, asked=True)
            unlisted(state, mark)
            with pinned.root() as top:
                if 'listed' not in state:
                    # Only a reset taken over from an earlier version, whose Keychain item
                    # that version had already deleted.
                    write_down(state, top)
                    persist()
                if mark['step'] != 'released':
                    write_mark(LOCAL, state, 'released')
                guard(state, aside, asked=True)
                try:
                    pinned.move(top, LOCAL.name, top, aside.name)
                except FileExistsError:
                    raise RuntimeError(aside.name + ' appeared, so the installation was not moved aside. Nothing was removed.')
        moved = pinned.at(safe(aside))
        if moved is not None:
            # Held open from the check to the last removal.
            with moved:
                remove_installation(moved, *check_moved(moved, state), state=state)
        else:
            finish_emptied(state)
            nowhere(state, aside)
        misplaced(state, aside)
        state.pop('listed', None)
        state['phase'] = 'rest'
        persist()
    if present(safe(LOCAL)) or present(aside):
        raise RuntimeError('An installation is present that this reset does not account for. It was kept; '
                           'check it before removing anything yourself.')
    misplaced(state, aside)
    remove_names([name for name in RESET_NAMES if name != '.local'], state['installation'])
    left = [name for name in [*RESET_NAMES, aside.name] if present(ROOT / name)]
    if left:
        raise RuntimeError('Not removed: ' + ', '.join(left) + '. Run --reset --apply again.')
    # The last look comes before the receipt says the reset is over.
    misplaced(state, aside)
    others, cut_off = other_moved_folders(aside.name), interrupted()
    save(receipt, {'action': '--reset', 'status': 'passed', 'ended': now()})
    for name in others:
        print('Kept: ' + name + ' (left by an earlier reset that no receipt describes; remove it yourself after checking it)')
    say_interrupted(cut_off)
    return asked


def interrupted():
    """A file that a removal was moving out of the way when it was cut off keeps the name it
    was given for that moment. In the data folder itself nothing says any more what it was,
    so it is kept and said. Looked for before a receipt says the cleanup is over."""
    return [name for name in names(ROOT) if pinned.going(name)]


def say_interrupted(found):
    for name in found:
        print('Kept: ' + name + ' (a file an interrupted removal was taking away; remove it yourself after checking it)')


def held_files():
    kept = shelf.held()
    if kept:
        raise RuntimeError('Something among the run folders is not a run\'s own to remove (taken out of the Apps '
                           'folder while a run was being deleted and not put back, put into a run\'s folder since, or '
                           'a folder that no record describes as a run): ' + ', '.join(kept) + '. This cleanup would '
                           'remove it with the runs. Move it where you want it first; nothing was removed.')


def check_scope(scope):
    """Everything a cleanup would remove can be looked at, and nothing that is not the
    cleanup's to remove sits inside it. The same for a preview as for the removal."""
    for name in scope:
        present(safe(ROOT / name))
    held_files()

    def stop(error):
        if not isinstance(error, PermissionError):
            raise error
    for name in scope:
        if name == LOCAL.name or not present(ROOT / name) or not stat.S_ISDIR(os.lstat(ROOT / name).st_mode):
            continue
        for folder, folders, files in os.walk(ROOT / name, onerror=stop):
            if RESET_MARK in files or RESET_MARK in folders:
                raise RuntimeError('A folder that carries the mark of a reset is at ' + str(Path(folder).relative_to(ROOT))
                                   + ', inside what this cleanup removes. It was kept and nothing was removed; check it '
                                   'before removing anything yourself.')


def remove_names(scope, installation=None):
    """Remove the named items of the data folder. Each is written down in full first (every
    folder and file in it, as what it is), what is held for a person is looked for in that
    very list, and then exactly what was written down is removed: something put in or
    exchanged afterwards is not in the list, stops the removal and is kept."""
    done = []
    for name in scope:
        path = safe(ROOT / name)
        try:
            if not present(path):
                continue
            top = pinned.root()
            with top:
                expected = top.inventory(name, repair=True)
                if name == '.runtime':
                    held_files()
                top.remove(name, expected=expected, refuse=forbidden(name, installation))
        except OSError as error:
            raise RuntimeError('The cleanup stopped part way: ' + name + ' could not be removed (' + str(error) + '). '
                               'Already removed: ' + (', '.join(done) or 'nothing') + '. What is left was kept; '
                               'run the same command again.')
        done.append(name)


def doctor():
    if not inspect():
        print('Setup required')
        return 1
    staged = None
    try:
        staged = present(safe(STAGE))
        previous, kind = receipts.judged()
        one_voice()
        told = old_helper(previous, kind) or stage_of_another()
        if told:
            # No command goes on from here by itself; the same words as each of them gives.
            if staged:
                print('Pending setup: blocked')
            print(told)
            return 1
        # A reset settles its own receipt (see reset); it is explained below, not reported
        # as a tool that may still be running.
        assert_idle(ROOT, skip=(receipts.path(),) if kind == 'current' else ())
    except (RuntimeError, ValueError) as error:
        if staged:
            # Recovery would refuse for this reason; say so instead of offering it.
            print('Pending setup: blocked')
        print(str(error))
        return 1
    unfinished = kind in ('other', 'current', 'legacy')
    held = unfinished and waiting(previous, kind)
    if kind in ('current', 'legacy'):
        # What --reset --apply would decide before it does anything. When it could not go
        # on by itself, that is said here, in its own words, instead of sending the person
        # to a command that would only say it again.
        try:
            foresee(previous, kind, held=False)
        except (RuntimeError, ValueError, OSError) as error:
            if staged:
                print('Pending setup: blocked')
            print('Incomplete cleanup: --reset --apply cannot go on by itself.')
            print(str(error) + (SEPARATE if staged else ''))
            return 1
    if staged and held:
        # One order works: the reset learns about its Keychain item, then the setup is
        # rolled back, then the reset goes on.
        print('Pending setup: blocked')
        print('An interrupted reset has to learn what became of its Keychain item first. Run --reset --apply '
              '(it asks the Keychain and removes nothing while a setup is pending), then --recover, then '
              '--reset --apply again.')
        return 1
    if staged:
        print('Pending setup: use --recover')
        if unfinished:
            print('Incomplete cleanup: after that, resume ' + previous['action'] + ' --apply')
        return 1
    if unfinished:
        print('Incomplete cleanup: resume the same cleanup command (' + previous['action'] + ' --apply)')
        if held:
            print('The reset was interrupted while the Keychain was being asked about its item, so what happened to '
                  'the item is not recorded. Run --reset --apply again: it first asks whether the item is still there '
                  'and does not repeat a deletion that already happened. Every other command waits for that.')
        if busy(ROOT):
            print(BUSY)
        return 1
    configured = ready()
    print('Ready' if configured else 'Setup required')
    print('Private data: ' + str(ROOT))
    return 0 if configured else 1


# What a command that needs the data folder makes when it is missing, a preview included:
# the folder itself (with the folders above it), its marker, its lock file and the empty
# folder for summaries.
OWN_ITEMS = (('.ipa-loom-data', 'its marker'), ('.lab.lock', 'its lock file'), ('records', 'the empty folder'))


def maintenance(action, apply=False):
    if action == '--doctor':
        return doctor()
    # Before anything is made: what the data folder already held (None: there was none). A
    # data folder that cannot be listed stops the command here, as it does at every later
    # look: a look that fails is an obstacle, never an absence.
    try:
        had = set(os.listdir(ROOT))
    except FileNotFoundError:
        had = None
    ensure()
    with locked(ROOT):
        # The receipt is read whole and held against the installation before anything else.
        receipt = receipts.path()
        previous, kind = receipts.judged()
        one_voice()
        # States no command leaves by itself are said the same way by every command.
        told = old_helper(previous, kind) or stage_of_another()
        if told:
            raise RuntimeError(told)
        if action == '--recover':
            if waiting(previous, kind):
                # When the reset cannot go on by itself, its own words say what to do;
                # sending the person to --reset --apply would only lead back here.
                foresee(previous, kind)
                raise RuntimeError('An interrupted reset is waiting to learn what became of its Keychain item. '
                                   'Run --reset --apply first; nothing was changed.')
            assert_idle(ROOT)
            clean_pending()
            print('Pending setup recovered')
            return 0
        # Everything that can stand in the way is looked at before anything is changed, the
        # same for a preview as for the removal. A look that fails is an obstacle, never an
        # absence. Neither command rolls back a setup.
        resumed = action == '--reset' and kind == 'current'
        assert_idle(ROOT, skip=(receipt,) if resumed else ())
        if kind in ('other', 'current', 'legacy') and previous.get('action') != action:
            raise RuntimeError('Resume the interrupted cleanup command (' + previous['action'] + ' --apply) before '
                               'another cleanup action.')
        # Cleanup does not remove the data-root marker or lock inode.
        scope = RUN_NAMES if action == '--clean-runs' else RESET_NAMES
        check_scope(scope)
        if action == '--reset':
            # Decided the same way for a preview and for the removal, before either says
            # what it will remove: whether this reset can be gone on with at all.
            try:
                foresee(previous, kind)
            except RuntimeError as error:
                raise RuntimeError(str(error) + (SEPARATE if present(safe(STAGE)) and resumed else ''))
        if present(safe(STAGE)):
            if resumed and waiting(previous, kind):
                if not apply:
                    raise RuntimeError('An interrupted reset is waiting to learn what became of its Keychain item, and an '
                                       'earlier setup did not finish. Run --reset --apply: it asks the Keychain and '
                                       'removes nothing. Then run --recover, then --reset --apply again.')
                # Said only of what was done: the answer is recorded when the question was put.
                if reset(previous, kind, receipt, only_look=True):
                    raise RuntimeError('The interrupted reset has asked the Keychain about its item and recorded the '
                                       'answer. An earlier setup did not finish, and a reset does not roll it back: run '
                                       '--recover, then --reset --apply again. Nothing was removed.')
                raise RuntimeError('The interrupted reset could not ask the Keychain about its item: the installation it '
                                   'is for is not at .local. Nothing was asked and nothing was removed. An earlier setup '
                                   'did not finish either: run --recover, then --reset --apply again.')
            raise RuntimeError(STAGED)
        installed = present(safe(LOCAL))
        # What the removal does about the Keychain, decided the way `reset` decides it. A
        # reset that is continued with the installation still at .local asks first whether
        # the item is there, and asks for a deletion only when it is. Once the installation
        # has left .local nothing more is asked. A reset that begins now deletes the item.
        continued = action == '--reset' and kind in ('current', 'legacy')
        asks_first = continued and installed and (kind == 'legacy' or previous['phase'] in ('authorize', 'files'))
        print('Removal scope: ' + ', '.join(scope))
        if action == '--reset' and installed and not continued:
            # What the removal will do, not what has been done: the item is deleted by
            # --apply, before any file, and only if the Keychain agrees.
            print("Also to be deleted, before any file: this installation's Keychain item")
        print('Root: ' + str(ROOT))
        if not apply:
            if asks_first:
                print("An interrupted reset is waiting: --apply first asks the Keychain whether this installation's "
                      'item is still there. The item is deleted, before any file, only if the Keychain answers that it '
                      'is; an item that is already gone is not asked to be deleted again.')
            elif continued and not installed:
                print('An interrupted reset is waiting. No installation is at .local, so --apply asks nothing of '
                      'the Keychain: it only finishes removing what is left.')
            made = [what + ' ' + name for name, what in OWN_ITEMS if had is None or name not in had]
            if made:
                # A preview removes nothing, but it is not without any trace in a folder
                # that lacked these.
                print(('The data folder did not exist. This preview made it (with any folder above it that was '
                       'missing) and, in it, ' if had is None else 'This preview made, in the data folder, what it '
                       'lacked: ') + ', '.join(made) + '. Nothing was removed.')
            print('Preview only. Add --apply to delete')
            return 0
        if action == '--reset':
            reset(previous, kind, receipt)
        else:
            # Keep a resumable deletion receipt outside the folders being removed.
            save(receipt, {'action': action, 'status': 'started', 'started': now()})
            remove_names(scope)
            left = [name for name in scope if present(ROOT / name)]
            if left:
                raise RuntimeError('Not removed: ' + ', '.join(left) + '. Run the same command again.')
            cut_off = interrupted()
            save(receipt, {'action': action, 'status': 'passed', 'ended': now()})
            say_interrupted(cut_off)
        print('Cleanup complete')
        return 0


def main():
    args = sys.argv[1:]
    action = args[0] if args else None
    if action in ('--doctor', '--recover', '--reset', '--clean-runs'):
        if len(args) > 2 or any(x != '--apply' for x in args[1:]) or ('--apply' in args and action in ('--doctor', '--recover')):
            raise ValueError('Unexpected maintenance arguments.')
        return maintenance(action, '--apply' in args)
    if action in ('--setup', '--check-build'):
        if len(args) > 1:
            raise ValueError('Use setup options alone.')
        setup(build_only=action == '--check-build')
        return 0
    if action in ('--help', '-h'):
        if len(args) != 1:
            raise ValueError('Use --help alone.')
        print((Path(__file__).with_name('usage.txt')).read_text(), end='')
        return 0
    import pipeline
    parsed = pipeline.parse_arguments(args)
    parsed_target = pipeline.parse_target(parsed.target) if parsed.target else None
    if parsed_target and parsed_target[0] == 'installed-app' and not ready():
        raise RuntimeError('Installed-app decryption needs an existing verified model. Run --setup with a matching Mac App Store app and IPA first.')
    if not present(safe(LOCAL)):
        # First setup builds the model from the chosen app and decrypts it as the first result.
        # When that app is the one asked for here, the first result is this request's output
        # and takes its options; the app is never decrypted twice.
        journal = setup(target=parsed.target, request={
            'target': parsed_target, 'suffix': parsed.suffix, 'keep_encrypted': parsed.keep_encrypted}) or {}
        if not parsed_target:
            return 0
        if parsed_target != ('store', journal.get('seed_store_id')):
            pipeline.main()
            return 0
        # Setup succeeded either way; what was asked for here is the output. The installation,
        # the decrypted app and its encrypted original are three separate answers.
        if not journal.get('first_output'):
            kept = journal.get('first_output_kept')
            print('Stopped: IPA Loom is set up and ready, but the decrypted app could not be saved, or could not be '
                  'confirmed as saved.' + (' What is in ' + kept + ' was left there; deleting that run removes it.' if kept else '')
                  + ' Run the same command again to decrypt it.', file=sys.stderr)
            return 1
        if journal.get('encrypted_error'):
            left = journal['first_output'].get('encrypted_leftover')
            print('Stopped: the decrypted app was saved, but its encrypted original '
                  + ('could not be kept for certain: what is in ' + left + ' was left there.' if left else 'could not be kept.')
                  + ' Run the same command again to get one.', file=sys.stderr)
            return 1
        return 0
    pipeline.main()
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print('Interrupted; cleanup attempted', file=sys.stderr)
        sys.exit(130)
    except EOFError:
        print('Cancelled at a prompt; cleanup attempted', file=sys.stderr)
        sys.exit(130)
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.CalledProcessError, zipfile.BadZipFile) as exc:
        print('Stopped: ' + str(exc), file=sys.stderr)
        sys.exit(1)
