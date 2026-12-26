"""Transactional first-run setup. Never writes inside the source checkout."""
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import uuid

from runtime import ROOT, CODE_ROOT, safe, ensure, present, names
from runtime import save, now, progress_bar, CLEAR_EOL, request_id, load_json
from processes import execute, assert_quiescent, assert_idle, tracked_call, locked, Tool
import receipt as receipts
import pinned
import shelf

LOCAL = ROOT / '.local'
STAGE = ROOT / '.setup'
JOURNAL = ROOT / 'setup.json'
TOOLS = ('ipatool', 'unfairplay', 'keychain-bridge')
HELPER = 'keychain-bridge'
SERVICE = 'io.ipaloom.file-keyring.v1'


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def remove_tree(path, expected=None, known=None):
    """Remove a folder of this data root with everything in it.

    The folder above it is opened from the data root down, never through a link, and held
    open; everything below is reached and removed through held-open folders (see pinned).
    A folder whose mode keeps its owner out is given its owner's access, once, when it is a
    folder of this user inside the tree being removed and nowhere else. A link found in the
    tree is removed as a link and never followed. If any name on the way stops leading to
    the folder that was opened, the removal stops there.

    With `known` the folder must be that very one; with `expected` (an inventory taken
    earlier) only what was in it is removed.
    """
    path = safe(Path(path))
    above = pinned.at(path.parent)
    if above is None:
        return
    with above:
        above.remove(path.name, expected=expected, known=known)


def read_config(local=None):
    """An installation's tools.json, read strictly: an object in which nothing is named
    twice. A file that names its Keychain account or a tool twice says two things, and is
    not taken at its last word."""
    local = LOCAL if local is None else local
    try:
        data = load_json(safe(local / 'tools.json').read_text())
    except ValueError as error:
        raise ValueError('tools.json cannot be taken at its word: ' + str(error))
    if not isinstance(data, dict):
        raise ValueError('tools.json is not an object')
    return data


def one_voice():
    """An installation whose tools.json names something twice says two things: which one a
    person read and which one a command would use cannot both be right. No command that
    removes or changes anything works beside such an installation, also one that would not
    itself use what is written twice."""
    path = safe(LOCAL / 'tools.json')
    try:
        if not present(path):
            return
        load_json(path.read_text())
    except OSError:
        return      # what cannot be read is each command's own check
    except ValueError as error:
        if 'written twice' in str(error):
            raise RuntimeError('The installation under .local does not say one thing only (tools.json: a key is '
                               'written twice), so no command acts beside it: nothing was changed and nothing was '
                               'asked of the Keychain. Check tools.json; to give the installation up, move the folder '
                               '.local out of the data folder and set up again (its Keychain item, service '
                               'io.ipaloom.file-keyring.v1, stays until you delete it in Keychain Access).')


def validate_tools(local=None):
    local = LOCAL if local is None else local
    data = read_config(local)
    for name in TOOLS:
        if digest(safe(local / 'bin' / name)) != data[name]:
            raise RuntimeError('Tool checksum mismatch: ' + name)
    return data


def held_helper(local=None):
    """The Keychain helper of an installation, checked and held (see processes.Tool): its
    folder is opened from the data root down, the file is opened through that folder and
    never through a link, and its checksum is taken through that descriptor. It has to be
    a plain file of this user with one name."""
    local = LOCAL if local is None else local
    config = validate_tools(local)
    folder = pinned.at(safe(local / 'bin'))
    if folder is None:
        raise RuntimeError('The Keychain helper is missing.')
    descriptor = None
    try:
        descriptor = os.open(HELPER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder.fd)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise RuntimeError('The Keychain helper is not a plain file of this user.')
        h = hashlib.sha256()
        with os.fdopen(os.dup(descriptor), 'rb') as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b''):
                h.update(chunk)
        if h.hexdigest() != config[HELPER]:
            raise RuntimeError('Tool checksum mismatch: ' + HELPER)
        return Tool(folder, HELPER, descriptor, os.fstat(descriptor))
    except BaseException:
        if descriptor is not None:
            os.close(descriptor)
        folder.close()
        raise


def model_files(local=None):
    """The recovered model of an installation: the `*.bin` files directly in its models
    folder that are plain files of this user, under one name, with something in them that
    can be read. A folder, a link, an empty file or a file with a second name is not a
    model. A models folder that cannot be listed raises, and so does a model that cannot be
    looked at or opened: what could not be read is not taken for a model, and not for the
    lack of one either."""
    folder = safe((LOCAL if local is None else local) / 'models')
    found = []
    for name in names(folder):
        if name.endswith('.bin'):
            info = os.lstat(folder / name)
            if stat.S_ISREG(info.st_mode) and info.st_size > 0 and info.st_uid == os.getuid() and info.st_nlink == 1:
                try:
                    descriptor = os.open(folder / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    try:
                        readable = os.path.samestat(os.fstat(descriptor), info) and len(os.read(descriptor, 1)) == 1
                    finally:
                        os.close(descriptor)
                except OSError as error:
                    raise RuntimeError('The model ' + name + ' cannot be read (' + (error.strerror or str(error)) + ').')
                if not readable:
                    raise RuntimeError('The model ' + name + ' changed while it was being looked at.')
                found.append(name)
    return found


def ready():
    if not present(safe(LOCAL)):
        return False
    validate_tools()
    return bool(model_files())


def unpack(archive, destination):
    # Extract only directories and regular files, after checking the whole archive.
    with tarfile.open(archive) as tar:
        members = tar.getmembers()
        if len(members) > 100000 or any(m.size < 0 for m in members) or sum(m.size for m in members) > 2 * 1024**3:
            raise ValueError('Archive exceeds extraction limits.')
        seen = set()
        for m in members:
            rel = Path(m.name)
            if rel.is_absolute() or '..' in rel.parts or not (m.isdir() or m.isfile()) or m.name in seen:
                raise ValueError('Unsafe archive member.')
            seen.add(m.name)
        destination.mkdir(parents=True, mode=0o700)
        for m in members:
            path = destination / m.name
            if m.isdir():
                path.mkdir(parents=True, mode=0o700, exist_ok=True)
            else:
                path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                with path.open('xb') as output, tar.extractfile(m) as source:
                    shutil.copyfileobj(source, output)
                path.chmod(0o700 if m.mode & 0o111 else 0o600)


TOTAL_PHASES = 5


class StepFailed(RuntimeError):
    """A tool of one setup step ended with an exit code that is not 0. The step is kept, so
    that what is said afterwards can depend on which step it was."""

    def __init__(self, stage, code):
        super().__init__(stage + ' failed (exit ' + str(code) + ').')
        self.stage = stage


# Said after the sign-in tool failed and the unfinished setup was rolled back. The tool talks
# to the terminal itself: setup sees its exit code and nothing of what it printed (and does
# not read it, since a password and a code are typed there), so this cannot say why it
# failed, nor whether the tool said anything at all. It names the one failure that waiting
# cures, as a condition, and says what is known when the tool printed nothing.
SIGN_IN_AGAIN = (' If the sign-in tool printed a reason in the lines before this one, and that reason says that Apple '
                 'answered HTTP 503 while this Mac was being registered for the sign-in (for example "anisette '
                 'provisioning returned HTTP 503"), Apple\'s service was unavailable for the moment: wait a few minutes, '
                 'then start setup again with the same command. For any other reason it printed, put that right first. '
                 'When it printed nothing, the step and the exit code named here are all that is known of the failure. '
                 'In every case the unfinished setup was rolled back and nothing was installed, so setup starts again '
                 'from the beginning. Nothing is tried again by itself.')


def phase(n, title, needs=None):
    """Announce a numbered setup phase; needs marks that this phase asks you for input."""
    print('\n[' + str(n) + '/' + str(TOTAL_PHASES) + '] ' + title, flush=True)
    if needs:
        print('  needs: ' + needs, flush=True)


def run(stage, command, env, record, *, secret=None, interactive=False, cwd=None, label=None, quiet=False):
    step = {'stage': stage, 'started': now()}
    record.setdefault('steps', []).append(step)
    save(JOURNAL, record)
    human = label or stage.replace('-', ' ')
    env = env.copy()
    reader = None
    code = 130
    inplace = sys.stdout.isatty()
    live = inplace and not interactive and not quiet
    ticks = [0]
    if interactive:
        # The tool uses the terminal for its prompts or output; name the step first.
        print('  ' + human, flush=True)
    elif live:
        print('\r  > ' + human + '  ' + progress_bar(0) + CLEAR_EOL, end='', flush=True)

    def progress():
        if live:
            ticks[0] += 1
            # One line, updated in place: a moving bar instead of a growing second count.
            print('\r  > ' + human + '  ' + progress_bar(ticks[0]) + CLEAR_EOL, end='', flush=True)
        elif not interactive and not quiet:
            # No terminal (captured to a file): one line per tick, never a growing line.
            print('  ' + human + ' (working)', flush=True)
    try:
        if secret is not None:
            if not 12 <= len(secret) <= 4096:
                raise ValueError('Invalid secret length.')
            reader, writer = os.pipe()
            try:
                os.write(writer, secret)
            finally:
                os.close(writer)
            env['DEV_IPA_PASSPHRASE_FD'] = str(reader)
        logs = safe(STAGE / 'logs')
        logs.mkdir(mode=0o700, exist_ok=True)
        with (logs / (stage + '.stdout')).open('wb') as out, (logs / (stage + '.stderr')).open('wb') as err:
            code = execute(command, record=record, persist=lambda: save(JOURNAL, record),
                           terminal=interactive or command[0] == '/usr/bin/sudo',
                           cwd=cwd or STAGE, env=env,
                           stdout=None if interactive else out,
                           stderr=None if interactive else err,
                           pass_fds=() if reader is None else (reader,),
                           progress=None if interactive else progress)
        if code:
            raise StepFailed(stage, code)
    finally:
        # Clean up and record the step first, so a failed terminal write never leaks the pipe.
        if reader is not None:
            os.close(reader)
        step.update(ended=now(), exit_code=code)
        save(JOURNAL, record)
        if live:
            # Close the in-place line: a leading check mark on success, cleared otherwise.
            print(('\r  ✓ ' + human + CLEAR_EOL) if code == 0 else ('\r' + CLEAR_EOL), flush=True)
        elif interactive and code == 0:
            # The tool's own output has finished; close the step with a check mark.
            print('  ✓ ' + human, flush=True)
        elif code == 0 and not interactive and not quiet:
            # No terminal (captured to a file): a readable closing line.
            print('  ' + human + ' done', flush=True)


STAGE_BY_HAND = ('move the folder .setup and the file setup.json out of the data folder and keep them until you are sure. '
                 'A Keychain item that setup had made (service ' + SERVICE + ') stays until you delete it in Keychain Access.')


def list_stage(stage):
    """What the staging folder that was checked and is held open holds, written down
    through the held-open data folder: every folder and file as the item it is."""
    listed = stage.above.inventory(STAGE.name, repair=True)
    if listed.get(STAGE.name) != pinned.key(stage.info):
        raise pinned.Changed(STAGE, 'is not the staging folder that was checked')
    return listed


def remove_stage(stage, listed=None):
    """Remove the staging folder that was checked and is held open, as exactly the items
    that were written down (`listed`, taken when the stage was checked and before the
    Keychain was asked anything; without it, taken now). A folder put at its name since is
    another folder and is kept, and so is anything that came into it, or was exchanged in
    it, after it was written down: an owner mark, tools or a helper put there meanwhile
    are not the ones that were checked."""
    if listed is None:
        listed = list_stage(stage)
    stage.above.remove(STAGE.name, expected=listed, known=stage.info)


def note_stage(record, stage, listed):
    """Write into the journal what the staging folder held when it was checked, before the
    Keychain is asked anything: which folder it is, and every item in it (path -> file
    number and kind). A later run removes from this list and never from what it finds."""
    record['stage'] = {'inode': stage.info.st_ino,
                       'listed': {path: [what[1], what[2]] for path, what in listed.items()}}
    save(JOURNAL, record)


def noted_stage(record, stage):
    """The list `note_stage` wrote, for the staging folder that is held open now. An
    earlier attempt of this rollback has asked the Keychain, and its item is gone or may
    be, so what that attempt wrote down is all that may be removed. A journal that holds
    no such list, or a folder at .setup that is not the one the list was made of, leaves
    nothing to tell the setup's own files from what was put there since: it is kept, with
    what to do."""
    noted = record.get('stage')
    listed = noted.get('listed') if isinstance(noted, dict) else None
    sound = isinstance(listed, dict) and type(noted.get('inode')) is int and all(
        isinstance(path, str) and isinstance(what, list) and len(what) == 2 and all(type(n) is int for n in what)
        for path, what in listed.items())
    if not sound or noted['inode'] != stage.info.st_ino:
        raise RuntimeError('An earlier attempt to roll this unfinished setup back has asked the Keychain about its '
                           'item, and '
                           + ('the folder at .setup is not the one this setup had when it asked the Keychain'
                              if sound else 'its journal does not hold the list of what .setup held then')
                           + ', so what is in .setup now cannot be told from what was put there since. It was kept and '
                           'nothing was removed. Look at ' + str(STAGE) + ': move out anything of yours, delete that '
                           'folder yourself, then run --recover again. (If the item is still in the Keychain then, '
                           'service ' + SERVICE + ', delete it in Keychain Access.)')
    return {path: (stage.info.st_dev, what[0], what[1]) for path, what in listed.items()}


def roll_back_item(record, account, stage):
    """Take back the Keychain item of an unfinished setup, without ever asking for a
    deletion on a guess. The helper is first asked whether the item is there, every time:
    whatever an earlier attempt did or was cut off doing, only the Keychain's own answer
    counts. 44 (not there) is written down and nothing is deleted. 0 (there) is followed by
    one deletion, after the stage, its owner mark, its tools and the helper were held
    against what was asked. Any other answer, a refusal or a helper stopped by a signal,
    leaves the stage in place for the next run, which asks again. A refusal is said as one:
    the item was not deleted. A helper stopped by a signal did not answer, so what became
    of the item is said to be unknown, never that it was or was not deleted. Once the item
    is known to be gone the journal says so, and no later attempt asks anything."""
    local = STAGE / 'local'
    command = str(local / 'bin' / HELPER)

    def persist():
        save(JOURNAL, record)

    with held_helper(local) as tool:
        def same_stage():
            # The stage, its owner mark, its tools and the helper are the ones this rollback
            # checked: looked at before each request and again when it has answered.
            stage.verify()
            if stage.read('.owner')[0].decode() != account:
                raise RuntimeError('Setup marker mismatch.')
            if validate_tools(local).get('keychain_account') != account:
                raise RuntimeError('Pending Keychain scope mismatch.')
            tool.check()

        def changed(error):
            return RuntimeError('The unfinished setup changed while the Keychain was being asked about its item ('
                                + str(error) + '). Nothing was removed and no deletion was asked for; check .setup, '
                                'then run --recover again.')
        def request(action, said, **kwargs):
            # A request that was not made says so, with what had already happened.
            try:
                return tracked_call([command, action, account], record=record, persist=persist, before=same_stage,
                                    tool=tool, **kwargs)
            except (OSError, ValueError, KeyError, RuntimeError) as error:
                if record.get('process_state'):
                    raise RuntimeError(str(error) + ' What the helper did is not known; run --recover again: it first '
                                       'asks whether the item is still there.')
                raise RuntimeError(str(error) + ' ' + said + ' Nothing was removed; check .setup, then run --recover '
                                   'again.')
        looked = request('get', 'This was found before the Keychain was asked anything: no request was sent.',
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            same_stage()
        except (OSError, ValueError, KeyError, RuntimeError) as error:
            raise changed(error)
        if looked.returncode == 44:
            record['keychain_item'] = 'gone'
            persist()
            return
        if looked.returncode != 0:
            raise RuntimeError('The Keychain could not be asked whether the item of the unfinished setup is '
                               'still there. Nothing was removed; run --recover again.')

        def settle(result):
            if result.returncode == 0:
                record['keychain_item'] = 'gone'
        result = request('delete', 'The Keychain had answered that the item of the unfinished setup is there; no '
                         'deletion was asked for, so the item is still there.', settle=settle)
        if result.returncode > 0:
            # The helper answered: it deleted nothing. Nothing has been done that the list
            # would have to hold to; the next attempt writes it anew.
            record.pop('stage', None)
            persist()
            raise RuntimeError('The Keychain item of the unfinished setup was not deleted: the helper answered '
                               + str(result.returncode) + ' (refused or cancelled). Nothing was removed; run --recover '
                               'again: it first asks whether the item is still there.')
        if result.returncode < 0:
            # Stopped before it answered: whether the deletion took effect is not known, and
            # nothing here says that it did or did not. The list written before the request
            # stays, so the next attempt asks first and removes from that list.
            raise RuntimeError('The Keychain helper was stopped (signal ' + str(-result.returncode) + ') before it '
                               'answered, so what became of the Keychain item of the unfinished setup is not known: it '
                               'may or may not have been deleted. No file of the unfinished setup was removed. Run '
                               '--recover again: it first asks whether the item is still there, and asks for a deletion '
                               'only if it is.')


def clean_pending():
    """Called with the global lock; preserve a committed installation after a crash."""
    if not present(safe(STAGE)):
        # A rollback that removed the stage and could not write its last line is finished
        # here: the journal says the item is gone, and nothing is left to roll back.
        try:
            record = load_json(safe(JOURNAL).read_text()) if present(safe(JOURNAL)) else None
        except (OSError, ValueError):
            record = None
        if isinstance(record, dict) and record.get('keychain_item') == 'gone' and not record.get('process_state') \
                and 'active_child' not in record and record.get('status') in ('running', 'failed') \
                and not present(safe(LOCAL)):
            record.update(status='rolled-back', ended=now())
            save(JOURNAL, record)
        return
    try:
        record = load_json(safe(JOURNAL).read_text())
    except ValueError:
        record = None
    if not isinstance(record, dict):
        raise RuntimeError('Unrecognized setup transaction; refusing cleanup.')
    # A helper of an earlier attempt that was cut off is over by now when this command
    # holds the very lock it was handed; when the data folder or its lock file is another
    # one, that is not known, and nothing is done.
    assert_quiescent(record, 'setup.json', by_hand=STAGE_BY_HAND)
    account = record.get('account', '')
    if not isinstance(account, str) or not re.fullmatch(r'[0-9a-f]{32}', account):
        raise RuntimeError('Unrecognized setup transaction; refusing cleanup.')
    # The staging folder is held open from here to its removal: what is checked, asked
    # about and removed is this folder, whatever its path comes to mean in between.
    stage = pinned.at(STAGE)
    if stage is None:
        return
    with stage:
        if stage.info.st_uid != os.getuid():
            raise RuntimeError('Unrecognized setup transaction; refusing cleanup.')

        def own_marker(name):
            # A marker file of this journal: a plain file of this user holding a prefix of its nonce.
            try:
                text, info = stage.read(name, 64)
            except OSError:
                return False
            return info.st_uid == os.getuid() and account.startswith(text.decode('ascii', 'replace'))
        entries = stage.names()
        # An earlier attempt of this rollback got as far as the Keychain item being gone.
        # From then on the stage is told by the list that attempt wrote into the journal,
        # and by nothing found in the folder now: its owner mark and tools may be gone
        # already, or be under the name a file has for the moment of its removal.
        resumed = bool(record.get('keychain_intent')) and record.get('keychain_item') == 'gone' \
            and not present(safe(LOCAL))
        # A crash during marker creation has no tools or secrets yet. Recognize only
        # our two owned marker filenames with a prefix of this journal's nonce.
        allocation_only = not record.get('keychain_intent') and all(
            name in ('.owner', '.owner.tmp') and own_marker(name) for name in entries)
        if allocation_only:
            remove_stage(stage)
            record.update(status='rolled-back', ended=now())
            save(JOURNAL, record)
            return
        committed = False
        if resumed:
            listed = noted_stage(record, stage)
        elif record.get('keychain_intent') and 'stage' in record and not present(safe(LOCAL)):
            # An earlier attempt wrote its list and then asked the Keychain; what became of
            # the item is not written down (the helper was cut off, or could not be asked).
            # The item is asked about again below, and the stage is still told by that
            # first list: what came into it since is not the setup's.
            listed = noted_stage(record, stage)
            roll_back_item(record, account, stage)
        else:
            try:
                owner = stage.read('.owner', 64)[0].decode('ascii', 'replace')
            except OSError:
                owner = None
            if owner != account:
                raise RuntimeError('Setup marker mismatch.')
            if present(safe(LOCAL)):
                config = validate_tools()
                if config.get('keychain_account') != account:
                    raise RuntimeError('Existing installation differs from pending setup.')
                committed = config.get('initialized') is True
                if not committed:
                    raise RuntimeError('Incomplete committed installation; refusing removal.')
            if record.get('ownership_pending') and not committed:
                restore_model_ownership(record, dict(os.environ, TMPDIR=str(STAGE / 'tmp')), STAGE / 'local')
            # What the stage holds is written down now, while it is the stage that was just
            # checked and before the Keychain is asked anything: it is removed as these items.
            listed = list_stage(stage)
            if record.get('keychain_intent') and not committed:
                # Into the journal too, before the first request: a later run that finds the
                # item gone removes from this list, not from what it finds then.
                note_stage(record, stage, listed)
                roll_back_item(record, account, stage)
        if not committed and record.get('status') == 'failed' and stage.find('logs') is not None:
            # A build check keeps its logs under its own name: it never replaces what the last
            # failed setup left for diagnosis.
            stage.verify()
            diagnostics = safe(ROOT / 'diagnostics' / ('last-build-check' if record.get('build_check') else 'last-setup'))
            remove_tree(diagnostics)
            diagnostics.parent.mkdir(mode=0o700, exist_ok=True)
            shutil.copytree(STAGE / 'logs', diagnostics, symlinks=True)
        try:
            remove_stage(stage, listed)
        except OSError as error:
            if record.get('keychain_intent') and not committed:
                raise RuntimeError(str(error) + ' The staging folder was not removed, or not all of it. What already '
                                   'happened: the Keychain item of this unfinished setup is gone (it was deleted, or '
                                   'the Keychain answered that it was not there). Only what .setup held when the '
                                   'Keychain was first asked is removed; anything put there since is kept. Move that '
                                   'out of .setup, then run --recover again; it asks nothing more of the Keychain.')
            raise
    record.update(status='passed' if committed else ('build-verified' if record.get('status') == 'build-verified' else 'rolled-back'), ended=now())
    save(JOURNAL, record)


def preflight():
    if platform.system() != 'Darwin' or platform.machine() != 'arm64':
        raise RuntimeError('IPA Loom currently requires an Apple Silicon Mac.')
    if sys.version_info < (3, 9):
        raise RuntimeError('Python 3.9 or later is required.')
    subprocess.run(['/usr/bin/xcrun', '--find', 'swiftc'], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(['/usr/bin/xcrun', '--find', 'clang'], check=True, stdout=subprocess.DEVNULL)


def ipatool_version_label(pins):
    version = pins['ipatool']['version']
    if not re.fullmatch(r'v?[0-9]+\.[0-9]+\.[0-9]+', version):
        raise ValueError('Invalid pinned ipatool version.')
    return version.lstrip('v') + '-ipa-loom'


def build(record, env, pins=None):
    pins = pins or json.loads((CODE_ROOT / 'config/dependencies.json').read_text())
    patch = CODE_ROOT / 'patches/ipatool/0001-local-runtime.patch'
    if digest(patch) != pins['patch_sha256']:
        raise RuntimeError('Patch checksum mismatch.')
    local = STAGE / 'local'
    (local / 'bin').mkdir(parents=True, mode=0o700)
    for name in ('state', 'cache', 'models'):
        (local / name).mkdir(mode=0o700)
    phase(1, 'Preparing tools', needs=None)
    labels = {'go': 'the Go toolchain', 'ipatool': 'ipatool source', 'unfairplay': 'UnfairPlay'}
    for name in ('go', 'ipatool', 'unfairplay'):
        archive = STAGE / (name + '.tar.gz')
        pin = pins[name]
        if not pin['url'].startswith('https://'):
            raise ValueError('HTTPS download required.')
        run('download-' + name, ['/usr/bin/curl', '-q', '--no-progress-meter', '--fail', '--location',
            '--proto', '=https', '--proto-redir', '=https', '--connect-timeout', '20', '--max-time', '1800',
            '--output', str(archive), pin['url']], env, record, label='Downloading ' + labels[name])
        if digest(archive) != pin['sha256']:
            raise RuntimeError('Download checksum mismatch: ' + name)
        unpack(archive, STAGE / name)
    sources = [p for p in (STAGE / 'ipatool').iterdir() if p.is_dir()]
    if len(sources) != 1:
        raise RuntimeError('Unexpected source archive layout.')
    source = sources[0]
    run('patch-check', ['/usr/bin/git', 'apply', '--check', str(patch)], env, record, cwd=source, quiet=True)
    run('patch', ['/usr/bin/git', 'apply', str(patch)], env, record, cwd=source, quiet=True)
    telemetry = STAGE / 'telemetry'
    telemetry.mkdir(mode=0o700)
    (telemetry / 'mode').write_text('off\n')
    env.update(TEST_TELEMETRY_DIR=str(telemetry), GOMODCACHE=str(STAGE / 'gopath/pkg/mod'),
               GOENV='off', GOTOOLCHAIN='local', GOPATH=str(STAGE / 'gopath'),
               GOCACHE=str(STAGE / 'go-build'), CLANG_MODULE_CACHE_PATH=str(STAGE / 'clang'),
               GOPROXY='https://proxy.golang.org,direct', GOSUMDB='sum.golang.org')
    run('check-telemetry', [str(STAGE / 'go/go/bin/go'), 'env', 'GOTELEMETRYDIR', 'GOTELEMETRY'], env, record, quiet=True)
    if (STAGE / 'logs/check-telemetry.stdout').read_text().splitlines() != [str(telemetry), 'off']:
        raise RuntimeError('Go telemetry isolation is unsupported; build stopped.')
    run('build-ipatool', [str(STAGE / 'go/go/bin/go'), 'build', '-trimpath',
        '-ldflags', '-X github.com/majd/ipatool/v2/cmd.version=' + ipatool_version_label(pins),
        '-o', str(local / 'bin/ipatool'), '.'], env, record, cwd=source, label='Building ipatool')
    binaries = list((STAGE / 'unfairplay').glob('*/unfairplay'))
    if len(binaries) != 1:
        raise RuntimeError('Unexpected UnfairPlay archive layout.')
    shutil.copy2(binaries[0], local / 'bin/unfairplay')
    run('build-keychain', ['/usr/bin/xcrun', 'swiftc', '-module-cache-path', str(STAGE / 'swift-cache'),
        str(CODE_ROOT / 'native/keychain.swift'), '-o', str(local / 'bin/keychain-bridge')], env, record,
        label='Building the keychain helper')
    for name in TOOLS:
        (local / 'bin' / name).chmod(0o700)
    for name in ('ipatool', 'unfairplay'):
        run('check-' + name, [str(local / 'bin' / name), '--version'], env, record, quiet=True)
    interfaces = [('ipatool', 'download', ['--app-id', '--platform', '--output']),
                  ('ipatool', 'auth', ['login']),
                  ('unfairplay', 'setup', ['--app', '--ipa', '--model-dir']),
                  ('unfairplay', 'decrypt', ['--input', '--model', '--output', '--report', '--strip-account-data'])]
    for tool, command, required in interfaces:
        stage = 'interface-' + tool + '-' + command
        run(stage, [str(local / 'bin' / tool), command, '--help'], env, record, quiet=True)
        help_text = (STAGE / 'logs' / (stage + '.stdout')).read_text()
        if any(flag not in help_text for flag in required):
            raise RuntimeError('Upstream command interface changed: ' + tool + ' ' + command)
    config = {name: digest(local / 'bin' / name) for name in TOOLS}
    config.update(keychain_account=record['account'], initialized=False)
    save(local / 'tools.json', config)
    return local, config


def installed_info(app):
    plist = app / 'Info.plist'
    wrapped = list((app / 'Wrapper').glob('*.app/Info.plist'))
    if wrapped:
        if len(wrapped) != 1:
            raise ValueError('Ambiguous installed app wrapper.')
        plist = wrapped[0]
    elif not plist.exists():
        plist = app / 'Contents/Info.plist'
    if plist.stat().st_size > 8 * 1024**2:
        raise ValueError('Installed app metadata exceeds size limit.')
    info = plistlib.loads(plist.read_bytes())
    from pipeline import app_identity
    return app_identity(info)


def restore_model_ownership(record, env, local):
    models = safe(local / 'models')
    if not models.is_dir():
        raise RuntimeError('Expected model directory is unavailable; staging preserved.')
    # Interactive: if the sudo timestamp lapsed during a long recovery this reprompts
    # cleanly. chown is quick, so it needs no progress line to collide with the prompt.
    run('model-ownership', ['/usr/bin/sudo', '/usr/sbin/chown', '-R', '-P',
        str(os.getuid()) + ':' + str(os.getgid()), str(models)], env, record, interactive=True,
        label='Finalizing permissions')
    record.pop('ownership_pending', None)
    save(JOURNAL, record)


def recorded_file(what, checked=None):
    """What a record writes down about a file it delivered: the file itself (device, file
    number) and, when it was read, its size and SHA-256."""
    found = {'device': what[0], 'inode': what[1]}
    for item in ('size', 'sha256'):
        if checked and checked.get(item) is not None:
            found[item] = checked[item]
    return found


class FirstResultNotSaved(RuntimeError):
    """The first result's decrypted file is not there, or could not be looked at. `kept` is
    the run folder when something was left in it for the person, else None."""
    def __init__(self, message, kept=None):
        super().__init__(message)
        self.kept = kept


def _file(folder, name):
    """The key of the regular file at a name in a held-open folder, or None."""
    info = folder.find(name)
    return pinned.key(info) if info is not None and stat.S_ISREG(info.st_mode) else None


def _digest_at(folder, name, wanted):
    """The SHA-256 of the file at a name in a held-open folder, read through that folder and
    one descriptor; None when it is not the file `wanted`."""
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder.fd)
    with os.fdopen(descriptor, 'rb') as source:
        if pinned.key(os.fstat(source.fileno())) != wanted:
            return None
        h = hashlib.sha256()
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            h.update(chunk)
        return h.hexdigest()


def _arrived(folder, name, wanted, sha=None):
    """What a held-open folder that should hold exactly one file holds: 'file' (the very
    file that was to be moved there, under its name, and nothing else), 'absent' (nothing
    at all, or the folder was never made) or 'unknown' for anything else: another item
    under that name, something beside it, a folder that is no longer where it was made
    (moved away, or another one put at its path), or a look that failed. Only the first two
    are facts to act on. A name is never enough: a file put there by someone, or the other
    of the two files under this name, is not the file that was moved. With `sha`, the file
    must also still hold what was checked: the same file written over is not it."""
    if folder is None:
        return 'absent'
    try:
        folder.verify()
        found = folder.names()
        if not found:
            return 'absent'
        info = folder.find(name)
        there = found == [name] and info is not None and wanted is not None and pinned.key(info) == wanted
        if there and sha is not None:
            there = _digest_at(folder, name, wanted) == sha
    except OSError:
        return 'unknown'
    return 'file' if there else 'unknown'


def deliver_first_result(info, verification, verified_ipa, suffix=None, encrypted=None, checked=None, original=None):
    """Keep the chosen app's decrypted IPA (already produced to verify the model) as the first result.

    `suffix` names the output as a routine run would. `encrypted` is the App Store download
    setup made, kept beside the output when it was asked for. Returns what was saved and, when
    only the encrypted original could not be kept, the error that stopped it.

    The two files are told apart by what they are, not by their names: each is looked at
    where setup left it before anything is moved, each is moved with a move that cannot
    replace anything, into a folder made for it and held open, and what the record ends up
    saying is whether that very file is in its place just before the record is written:
    there, certainly not there, or not possible to say. The record names both files before
    either is moved, so at no point is there a file in the run's folder that its record does
    not name. A file that did arrive is kept even when the move reported an error. When the
    delivery has to be taken back, only what it put there itself is removed; anything else
    found in the run's folder is left where it is and named in the record.

    `checked` is what the verification read (device, inode, size, sha256) and `original`
    the same for the download as setup checked it. The file that is delivered has to be
    that very file, in its place under the data root, still holding what was checked: a
    file written over after it was verified, another file under its name, or a folder that
    was moved away after the file went into it is not a delivery.
    """
    from pipeline import output_name, fingerprint
    if encrypted is not None and original is None:
        # Taken before anything is moved: the file that is kept is this one and no other.
        original = fingerprint(encrypted)
    run_id = uuid.uuid4().hex
    record_path = safe(ROOT / 'records' / (run_id + '.json'))
    work_path = safe(ROOT / '.runtime/runs' / run_id)
    name = kept_name = problem = interrupt = None
    proof = original_key = out = kept = work = None
    made, opened = {}, []      # what this delivery put in the run's folder; folders held open
    data = {'schema': 1, 'id': run_id, 'status': 'running', 'source': 'first-setup',
            'started': now(), 'cleanup': 'pending', 'steps': [], 'app': info}
    if request_id():
        data['request'] = request_id()
    save(record_path, data)

    def hold(folder):
        if folder is None:
            raise RuntimeError('a folder of this setup is no longer there')
        opened.append(folder)
        return folder

    def plan():
        # What is to be in the run's folder. For the download also which file it is, known
        # before anything is moved: a name alone would make any file found under it the
        # run's, if setup is cut off between the move and the record.
        found = {'output': name, 'encrypted': kept_name}
        if kept_name is not None and original and type(original.get('device')) is int \
                and type(original.get('inode')) is int:
            found['encrypted_file'] = {'device': original['device'], 'inode': original['inode']}
        return found

    def withdraw(error):
        # A failed run keeps no output. Only what this delivery made is removed, each as the
        # very item it made. Anything else in the run's folder stops that and stays; the
        # record then goes on naming what was planned there. Returns the folder if it is left.
        left = None
        try:
            runs = pinned.at(work_path.parent)
            if runs is not None:
                with runs:
                    try:
                        runs.remove(run_id, expected={(run_id + '/' + path) if path else run_id: what
                                                      for path, what in made.items()})
                    except OSError:
                        left = str(work_path)
            if left is None:
                data.pop('planned', None)
                data['cleanup'] = 'transients-removed'
        finally:
            data.update(status='failed', ended=now(), failure_type=type(error).__name__)
            save(record_path, data)
        return left

    try:
        try:
            name = output_name(verified_ipa, suffix)
            if encrypted is not None:
                try:
                    kept_name = output_name(encrypted, 'encrypted')
                except Exception as error:
                    # Only the encrypted original goes without; the decrypted result is still saved.
                    problem = error
            staged = hold(pinned.at(Path(verified_ipa).parent))
            proof = _file(staged, Path(verified_ipa).name)
            if proof is None or (checked and proof[:2] != (checked.get('device'), checked.get('inode'))):
                # `checked` is what the verification read. Another file under its name,
                # the encrypted download among them, is not what was verified.
                proof = None
                raise RuntimeError('the file that was verified is not where setup made it')
            if encrypted is not None and _file(hold(pinned.at(Path(encrypted).parent)), Path(encrypted).name) == proof:
                proof = None
                raise RuntimeError('the decrypted file and the App Store download are one and the same file')
            data['planned'] = plan()
            save(record_path, data)
            work = hold(hold(pinned.at(work_path.parent, create=True)).make(run_id))
            made[''] = pinned.key(work.info)
            out = hold(work.make('output'))
            made['output'] = pinned.key(out.info)
            made['output/' + name] = proof
            pinned.move(staged, Path(verified_ipa).name, out, name)
        except BaseException as error:
            reached = _arrived(out, name, proof) if name else 'absent'
            if reached == 'absent':
                left = withdraw(error)
                if left and isinstance(error, Exception):
                    raise FirstResultNotSaved(str(error), left) from error
                raise
            if reached == 'unknown':
                # Something is there that could not be made out. Nothing is removed.
                data.update(status='failed', ended=now(), failure_type='OutputUnconfirmed')
                save(record_path, data)
                if isinstance(error, Exception):
                    raise FirstResultNotSaved(str(error), str(work_path)) from error
                raise
            # The move reported an error, and the verified file is where it was to go. It
            # is kept; an interruption is passed on once the record says so.
            if not isinstance(error, Exception):
                interrupt = error
        saved = {'run': run_id, 'file': name}
        if kept_name is not None and interrupt is None:
            # The download as Apple delivered it: still encrypted, with this account's license
            # files. It is never listed under Apps.
            try:
                source = hold(pinned.at(Path(encrypted).parent))
                original_file = _file(source, Path(encrypted).name)
                if original_file is None or original_file == proof:
                    raise RuntimeError('the App Store download is not where setup made it')
                if original and original_file[:2] != (original.get('device'), original.get('inode')):
                    raise RuntimeError('the file under the name of the App Store download is not the one setup checked')
                original_key = original_file
                kept = hold(work.make('encrypted'))
                made['encrypted'] = pinned.key(kept.info)
                made['encrypted/' + kept_name] = original_key
                pinned.move(source, Path(encrypted).name, kept, kept_name)
            except BaseException as error:
                problem = error
            # Whatever the move reported, the folder is looked at. The very file that did
            # arrive is kept and named even when the move said it failed; another file
            # under its name is not it.
            found = _arrived(kept, kept_name, original_key, (original or {}).get('sha256'))
            if found == 'file':
                data['encrypted_filename'] = saved['encrypted'] = kept_name
                data['encrypted_file'] = recorded_file(original_key, original)
                if isinstance(problem, Exception):
                    problem = None
            else:
                if kept is not None:
                    try:
                        if found == 'absent':
                            work.remove('encrypted', known=kept.info, expected={'encrypted': pinned.key(kept.info)})
                    except OSError:
                        found = 'unknown'
                if found == 'unknown':
                    # Something is there that is not the download, or could not be made out.
                    # The record keeps which file setup moved there, when it moved one: a
                    # later cleanup removes that very file and nothing else.
                    data['encrypted_leftover'] = 'encrypted'
                    if original_key is not None:
                        data['encrypted_leftover_file'] = {'name': kept_name, 'device': original_key[0],
                                                           'inode': original_key[1]}
                if problem is None:
                    problem = RuntimeError('the encrypted original is not where it was saved')
        if problem is not None:
            data['encrypted_error'] = type(problem).__name__
        # The decrypted file is looked at once more, as late as it can be: the names from
        # the data root down still lead to the folder it was moved into, and the file in it
        # is the one that was verified.
        try:
            out.verify()
            delivered = _arrived(out, name, proof, (checked or {}).get('sha256'))
        except OSError:
            delivered = 'unknown'
        if delivered == 'file':
            data.pop('planned', None)
            data.update(status='passed', ended=now(), cleanup='transients-removed', output_filename=name,
                        output_file=recorded_file(proof, checked), verification=verification)
        else:
            # Not there, or not possible to say. Nothing is removed: the record is closed as
            # failed and keeps naming what may be in the folder, so deleting that run removes it.
            data.update(status='failed', ended=now(),
                        failure_type='OutputMissing' if delivered == 'absent' else 'OutputUnconfirmed')
        try:
            save(record_path, data)
        except BaseException as error:
            # Without its record a delivered file would be nobody's. Take the delivery back.
            data.update(planned=plan(), cleanup='pending')
            for item in ('output_filename', 'output_file', 'verification', 'encrypted_filename', 'encrypted_file',
                         'encrypted_error', 'encrypted_leftover', 'encrypted_leftover_file'):
                data.pop(item, None)
            withdraw(error)
            raise
        # Once more now that the record is written: what it says is there is there, and
        # holds what was checked (hashed again). A file lost, exchanged, written over or
        # moved away with its folder while the record was being written is not reported
        # as delivered; nothing is removed, and the record is put right.
        late = False
        if delivered == 'file':
            delivered = _arrived(out, name, proof, (checked or {}).get('sha256'))
            if delivered != 'file':
                late = True
                for item in ('output_filename', 'output_file', 'verification'):
                    data.pop(item, None)
                data.update(status='failed', cleanup='pending', planned=plan(),
                            failure_type='OutputMissing' if delivered == 'absent' else 'OutputUnconfirmed')
        if data.get('encrypted_filename') and _arrived(kept, kept_name, original_key,
                                                       (original or {}).get('sha256')) != 'file':
            late = True
            # 'unknown' also when the very file is there and no longer holds what was
            # checked (emptied, written over): it is left where it is and named.
            if _arrived(kept, kept_name, original_key, (original or {}).get('sha256')) == 'unknown':
                data['encrypted_leftover'] = 'encrypted'
                data['encrypted_leftover_file'] = {'name': kept_name, 'device': original_key[0],
                                                   'inode': original_key[1]}
            for item in ('encrypted_filename', 'encrypted_file'):
                data.pop(item, None)
            saved.pop('encrypted', None)
            problem = RuntimeError('the encrypted original is no longer where it was saved')
            data['encrypted_error'] = type(problem).__name__
        if late:
            save(record_path, data)
        if interrupt is not None:
            raise interrupt
        if problem is not None and not isinstance(problem, Exception):
            raise problem
        if delivered != 'file':
            raise FirstResultNotSaved('the decrypted file is not in the run folder' if delivered == 'absent'
                                      else 'the run folder could not be looked at, or what is in it is not the file '
                                      'that was verified', str(work_path) if present(work_path) else None)
        if data.get('encrypted_leftover'):
            saved['encrypted_leftover'] = str(work_path / 'encrypted')
        return saved, problem
    finally:
        for folder in opened:
            folder.close()


def recover_model(record, env, local, app, ipa):
    # Take the sudo password on its own clean prompt first, before anything runs as
    # root, so a refused password stops setup with one clear error and no progress
    # line ever overwrites the prompt.
    try:
        run('authorize-sudo', ['/usr/bin/sudo', '-v'], env, record, interactive=True,
            label='Your Mac administrator password')
    except RuntimeError:
        raise RuntimeError('The administrator password was not accepted; setup stopped before anything ran as administrator.')
    record['ownership_pending'] = True
    save(JOURNAL, record)
    try:
        run('recover-model', ['/usr/bin/sudo', '/usr/bin/env', 'TMPDIR=' + env['TMPDIR'],
            str(local / 'bin/unfairplay'), 'setup', '--app', str(app), '--ipa', str(ipa),
            '--model-dir', str(local / 'models')], env, record, label='Recovering the decryption model')
    finally:
        assert_quiescent(record)
        restore_model_ownership(record, env, local)
    if any(p.is_symlink() for p in (local / 'models').rglob('*')):
        raise RuntimeError('Unexpected model symlink.')


def app_store_identity(app_path):
    """Mac App Store identity {item_id, version, name} of an installed app, or None.

    None covers a native Mac app (no Wrapper), a TestFlight build (no Store version), a
    damaged plist, or an unreadable file.
    """
    meta = app_path / 'Wrapper' / 'iTunesMetadata.plist'
    if not meta.is_file():
        return None
    try:
        data = plistlib.loads(meta.read_bytes())
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    item_id = data.get('itemId')
    version = data.get('bundleShortVersionString')
    if not isinstance(item_id, int) or isinstance(item_id, bool) or item_id <= 0:
        return None
    if not isinstance(version, str) or not version:
        return None
    raw = data.get('itemName')
    name = raw if isinstance(raw, str) else app_path.stem
    name = ''.join(ch for ch in name if ord(ch) >= 32 and ord(ch) != 127).strip() or app_path.stem
    return {'item_id': item_id, 'version': version, 'name': name}


def discover_app_store_apps(base=None):
    """Installed Mac App Store iPhone/iPad apps (wrapped iOS bundles that carry a Store version)."""
    base = Path('/Applications') if base is None else Path(base)
    found = []
    try:
        candidates = sorted(base.glob('*.app'))
    except OSError:
        return found
    for path in candidates:
        identity = app_store_identity(path)
        if identity is not None:
            found.append({'path': path, 'name': identity['name'],
                          'version': identity['version'], 'item_id': identity['item_id']})
    return found


def store_link_for(app_path):
    """App Store link for an installed App Store app, or None for a Mac app or TestFlight beta."""
    identity = app_store_identity(app_path)
    return 'https://apps.apple.com/app/id%d' % identity['item_id'] if identity else None


def choose_app():
    """Pick and validate an installed Mac App Store app from a list, or type a path. Returns (path, store_link_or_None, identity)."""
    apps = discover_app_store_apps()
    if apps:
        print('  Installed iPhone/iPad apps from the Mac App Store on this Mac:')
        for index, app in enumerate(apps, 1):
            print('    %d) %s  %s' % (index, app['name'], app['version']))
        print('  Pick the number of the app to build the decryption model from.')
        print('  The model then decrypts the other apps you choose; make sure this one is at its current App Store version.')
    else:
        print('  No installed iPhone/iPad App Store app was found.')
        print('  Install one from the Mac App Store ("iPhone & iPad Apps" tab) and open it once, then enter its path.')
    while True:
        prompt = '  App number, or an installed .app path' if apps else '  Installed .app path (for example /Applications/Name.app)'
        choice = input(prompt + ': ').strip().strip('"\'')
        if not choice:
            continue
        if apps and choice.isdigit() and 1 <= int(choice) <= len(apps):
            picked = apps[int(choice) - 1]
            candidate, link = picked['path'], 'https://apps.apple.com/app/id%d' % picked['item_id']
        else:
            try:
                candidate = Path(choice).expanduser().resolve()
                if candidate.suffix != '.app' or not candidate.is_dir():
                    print('  Not an installed .app. Enter a number from the list, or a path like /Applications/Name.app.')
                    continue
            except (OSError, RuntimeError) as error:
                print('  That path cannot be used (%s). Enter a number from the list, or another .app path.' % error)
                continue
            link = store_link_for(candidate)
            if link is None:
                print('  The setup app must be an App Store iPhone/iPad app, not a Mac app or a TestFlight beta. '
                      'Pick from the list, or enter such an app.')
                continue
        try:
            identity = installed_info(candidate)
        except Exception as error:
            print('  That app could not be read (%s). Enter a number from the list, or another .app path.' % error)
            continue
        return candidate, link, identity


def resolve_setup_source(value, installed):
    """Parse a Store link or local IPA for the chosen app, reading a local IPA now to reject a
    wrong or corrupt one at the prompt. Raises ValueError (its message is shown) to ask again."""
    from pipeline import parse_target, ipa_info
    kind, identifier = parse_target(value)
    if kind == 'installed-app':
        raise ValueError("That is an installed app, not a Store link or IPA. Enter the App Store link or the app's IPA.")
    if kind == 'file':
        try:
            info = ipa_info(Path(identifier))
        except Exception as error:
            raise ValueError('That IPA could not be read (%s). Enter a valid .ipa or the App Store link.' % error)
        if info != installed:
            raise ValueError('That IPA is a different app or version than the one you picked. '
                             'Enter the matching IPA or the App Store link.')
    return kind, identifier


def initialize(record, env, local, config, target=None, request=None):
    from pipeline import parse_target, ipa_info, verify_result, fingerprint
    if not sys.stdin.isatty():
        raise RuntimeError('First setup requires your own Terminal for Apple login and sudo.')
    phase(2, 'Choose an app', needs='pick an installed app by its number')
    app, store_link, installed = choose_app()
    record['seed_store_id'] = parse_target(store_link)[1]
    # Options given with a target apply to the first result only when that target is this app.
    wanted = request or {}
    same = wanted.get('target') == ('store', record['seed_store_id'])
    suffix = wanted.get('suffix') if same else None
    keep_encrypted = bool(same and wanted.get('keep_encrypted'))
    default = store_link or target
    while True:
        hint = (' [' + default + '] (Return to use it)') if default else ''
        raw = input('  Matching App Store link or IPA for this app' + hint + ': ').strip().strip('"\'')
        value = raw or default
        if not value:
            print('  Enter the App Store link or an IPA path for the same app.')
            continue
        try:
            kind, identifier = resolve_setup_source(value, installed)
        except (ValueError, OSError) as error:
            print('  ' + str(error))
            continue
        break
    env.update(XDG_STATE_HOME=str(local / 'state'), DEV_IPA_CACHE=str(local / 'cache'),
               UNFAIRPLAY_MODEL_DIR=str(local / 'models'))
    # Generate an unlock key; the user only enters Apple credentials/2FA and sudo.
    secret = secrets.token_urlsafe(48).encode()
    phase(3, 'Sign in to Apple', needs='your Apple ID and password; a 2-factor code only if Apple asks')
    print('  Your Apple password is encrypted on this Mac; its unlock key goes into your Keychain.')
    run('apple-login', [str(local / 'bin/ipatool'), 'auth', 'login'], env, record, secret=secret,
        interactive=True, label='Signing in to the App Store')
    phase(4, 'Download the app and build the model',
          needs='your Mac administrator password, then it runs a few minutes on its own')
    ipa = STAGE / 'source.ipa'
    if kind == 'file':
        from pipeline import MAX_IPA_BYTES
        if Path(identifier).stat().st_size > MAX_IPA_BYTES:
            raise ValueError('Input IPA exceeds file size limit.')
        shutil.copyfile(identifier, ipa)
    else:
        run('download-ipa', [str(local / 'bin/ipatool'), 'download', '--app-id', identifier,
            '--platform', 'iphone', '--output', str(ipa)], env, record, secret=secret,
            interactive=True, label='Downloading the app')
    info = ipa_info(ipa)
    # What the download is, taken now: the file that is checked here is the one that may be
    # kept as the encrypted original later, and no other under its name.
    source_checked = fingerprint(ipa)
    if installed != info:
        if installed['CFBundleIdentifier'] != info['CFBundleIdentifier']:
            raise RuntimeError('The link or IPA is for a different app than the one you picked; the model was not recovered.')
        raise RuntimeError('The installed app (%s (%s)) and the downloaded IPA (%s (%s)) are different versions. '
                           'Update the app in the Mac App Store to its current version, then run --setup again.'
                           % (installed['CFBundleShortVersionString'], installed['CFBundleVersion'],
                              info['CFBundleShortVersionString'], info['CFBundleVersion']))
    recover_model(record, env, local, app, ipa)
    if not model_files(local):
        raise RuntimeError('No model was recovered.')
    phase(5, 'Verify and finish', needs=None)
    output = STAGE / 'verified.ipa'
    report = STAGE / 'logs/decryption-report.json'
    run('verify-model', [str(local / 'bin/unfairplay'), 'decrypt', '--input', str(ipa),
        '--model', str(local / 'models'), '--output', str(output), '--report', str(report),
        '--strip-account-data'], env, record, label='Verifying the decryption')
    checked = {}
    record['verification'] = verify_result(info, output, report, checked)
    record['keychain_intent'] = True
    save(JOURNAL, record)
    with held_helper(local) as tool:
        tracked_call([str(local / 'bin/keychain-bridge'), 'add', record['account']], tool=tool,
                     record=record, persist=lambda: save(JOURNAL, record), input=secret, check=True, stdout=subprocess.DEVNULL)
    del secret
    config['initialized'] = True
    save(local / 'tools.json', config)
    # Same-volume promotion in one step that cannot replace anything, between the held-open
    # staging folder and the held-open data folder; there is never an overwrite of an old install.
    safe(LOCAL)
    staged = pinned.at(STAGE)
    if staged is None:
        raise RuntimeError('The staging folder is gone; nothing was installed.')
    with staged:
        try:
            pinned.move(staged, local.name, staged.above, LOCAL.name)
        except FileExistsError:
            raise RuntimeError('Installation appeared during setup; refusing replacement.')
    record['status'] = 'passed'
    save(JOURNAL, record)
    # Setup already decrypted the chosen app to verify the model; keep it as the first result.
    # The installation is ready from here on, whatever happens to this first file.
    try:
        saved, problem = deliver_first_result(info, record['verification'], output, suffix=suffix, checked=checked,
                                              encrypted=ipa if keep_encrypted and kind == 'store' else None,
                                              original=source_checked)
        record['first_output'] = saved
        if problem is not None:
            record['encrypted_error'] = type(problem).__name__
            if saved.get('encrypted_leftover'):
                print('  (Whether the encrypted original was kept could not be confirmed: %s. The decrypted app is '
                      'saved. What is in %s was left there; deleting that run removes the download setup put '
                      'there and stops at anything else.)'
                      % (problem, saved['encrypted_leftover']), flush=True)
            else:
                print('  (Could not keep the encrypted original: %s. The decrypted app is saved.)' % problem, flush=True)
        elif keep_encrypted and kind != 'store':
            print('  (No encrypted original was kept: setup used your own IPA, not an App Store download. '
                  'Your file was not changed.)', flush=True)
    except Exception as error:
        record['first_output_error'] = type(error).__name__
        left = getattr(error, 'kept', None)
        if left:
            record['first_output_kept'] = left
        print('  (Could not save the decrypted app: %s. The model is ready; run a normal decrypt to get it.%s)'
              % (error, ' What is in ' + left + ' was left there; deleting that run removes it.' if left else ''), flush=True)
    save(JOURNAL, record)


def setup(target=None, build_only=False, pins=None, request=None):
    if not build_only and not present(safe(LOCAL)) and not sys.stdin.isatty():
        raise RuntimeError('First setup requires your own Terminal; no downloads were started.')
    ensure()
    with locked(ROOT):
        # The receipt is read first and whole: one that only says "passed" beside signs of
        # unfinished work stops setup like any other damaged receipt.
        pending = receipts.unfinished()
        if pending == '--reset':
            raise RuntimeError('Finish the interrupted --reset --apply before creating a new installation.')
        if pending:
            raise RuntimeError('Finish the interrupted cleanup (run the same cleanup command again) before setup.')
        assert_idle(ROOT)
        # A look that fails is raised by present(): it is never read as "nothing there".
        staged, installed = present(safe(STAGE)), present(safe(LOCAL))
        if build_only:
            # A build check tests the sources and pins of this checkout. It has its own way
            # through: it never rolls back someone's setup, never touches an installation,
            # and reports success only when it has built. The one stage it removes is the
            # one it makes below.
            if staged:
                raise RuntimeError('The build check did not run: an earlier setup did not finish. Run --recover first.')
            if installed:
                raise RuntimeError('The build check did not run: this data folder already holds an installation, '
                                   'which a check never replaces. To check a build beside it, set '
                                   'IPA_LOOM_DATA_HOME to a new, empty folder for the check.')
        else:
            if staged:
                clean_pending()
            if present(safe(LOCAL)):
                if ready():
                    print('IPA Loom is already configured')
                    return
                raise RuntimeError('Existing incomplete runtime is preserved. Use --reset after reviewing it.')
        preflight()
        account = uuid.uuid4().hex
        record = {'schema': 1, 'account': account, 'status': 'running', 'started': now(), 'steps': []}
        if request_id():
            record['request'] = request_id()
        if build_only:
            record['build_check'] = True
        save(JOURNAL, record)
        # The staging folder and its owner mark are made through the held-open data folder,
        # never through a path that could have come to lead elsewhere.
        safe(STAGE)
        with pinned.root() as top:
            stage = top.make(STAGE.name)
            try:
                marker = os.open('.owner.tmp', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=stage.fd)
                with os.fdopen(marker, 'w') as output:
                    output.write(account)
                    output.flush()
                    os.fsync(output.fileno())
                stage.verify()
                os.rename('.owner.tmp', '.owner', src_dir_fd=stage.fd, dst_dir_fd=stage.fd)
                os.mkdir('tmp', 0o700, dir_fd=stage.fd)
            finally:
                stage.close()
        env = os.environ.copy()
        for name in ('DEV_IPA_PASSPHRASE_FD', 'GOFLAGS', 'GOROOT', 'GOCACHEPROG', 'GONOSUMDB', 'GONOPROXY', 'GOPRIVATE'):
            env.pop(name, None)
        env['TMPDIR'] = str(STAGE / 'tmp')
        failure = None
        try:
            local, config = build(record, env, pins)
            if build_only:
                record['status'] = 'build-verified'
                save(JOURNAL, record)
            else:
                initialize(record, env, local, config, target, request)
        except BaseException as exc:
            failure = exc
            record.update(status='failed', failure_type=type(exc).__name__)
            save(JOURNAL, record)
            raise
        finally:
            # Recovery also covers an interruption after the atomic promotion.
            if record.get('ownership_pending') or record.get('process_state'):
                print('Recovery required: staging preserved', file=sys.stderr)
            else:
                clean_pending()
                if isinstance(failure, StepFailed) and failure.stage == 'apple-login' \
                        and not present(safe(STAGE)) and not present(safe(LOCAL)):
                    # Only now, with the rollback done and nothing left to recover: running
                    # the same command again is then all there is to do. Nothing is sent
                    # again here; the person decides when to try.
                    failure.args = (str(failure) + SIGN_IN_AGAIN,)
        if build_only:
            print('\n✓ Setup check complete')
        else:
            print('\n✓ IPA Loom is ready')
            first = record.get('first_output')
            if first:
                print('  Your chosen app, decrypted:  '
                      + str(ROOT / '.runtime/runs' / first['run'] / 'output' / first['file']))
                if first.get('encrypted'):
                    print('  Its encrypted original:  '
                          + str(ROOT / '.runtime/runs' / first['run'] / 'encrypted' / first['encrypted']))
                try:
                    shelf.link_all()
                    print('  Your Apps folder:  ' + str(shelf.apps()))
                except Exception as error:
                    print('  The Apps folder was not updated: ' + str(error))
            print('  Decrypt another app:  ./ipa-loom.command <App Store link, IPA path, or installed .app>')
    return record
