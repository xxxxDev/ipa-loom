#!/usr/bin/env python3
'Download or copy an app, decrypt its IPA, and verify the result.'
import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import time
import uuid
import zipfile
from urllib.parse import urlparse
from runtime import safe, save, now, MARKER, progress_bar, CLEAR_EOL, filename_component, request_id
import shelf
import pinned
import stat

from installed_app import resolve_app, package_app, scan_bundle
from runtime import ROOT, CODE_ROOT, ensure, present, move_exclusive
from setup import model_files, remove_tree, read_config, held_helper, recorded_file, _arrived
from processes import execute as execute_child, assert_quiescent, assert_idle, tracked_call, locked
import receipt
LOCAL=ROOT/'.local'


def parse_target(value):
    if value.isdigit():
        return ('store',str(int(value)))
    url=urlparse(value)
    if url.scheme == 'itms-beta' or (url.scheme == 'https' and url.hostname == 'testflight.apple.com'):
        raise ValueError('TestFlight invitations are not IPA download URLs. Install the beta with TestFlight on this Mac, then pass its /Applications/Name.app path.')
    if url.scheme:
        if url.scheme!='https' or url.hostname!='apps.apple.com' or url.username or url.password:
            raise ValueError('Only https://apps.apple.com App Store links are accepted.')
        found=re.search(r'/id([0-9]+)(?:/)?$',url.path)
        if not found:
            raise ValueError('The App Store link has no numeric App ID.')
        return ('store',str(int(found.group(1))))
    if Path(value).suffix.lower() == '.app':
        return ('installed-app', str(resolve_app(value)))
    path=Path(value).expanduser().resolve()
    if path.suffix.lower()!='.ipa' or not path.is_file():
        raise ValueError('Provide an App Store link, numeric App ID, or existing .ipa, or installed iOS .app.')
    return ('file',str(path))


MAX_IPA_BYTES = 8 * 1024**3
MAX_EXPANDED_BYTES = 32 * 1024**3
MAX_MEMBERS = 100000
MAX_PLIST_BYTES = 8 * 1024**2
MAX_REPORT_BYTES = 16 * 1024**2


def app_identity(info):
    keys = ('CFBundleIdentifier', 'CFBundleShortVersionString', 'CFBundleVersion')
    if not isinstance(info, dict) or any(not isinstance(info.get(k), str) or not info[k].strip() for k in keys):
        raise ValueError('App identity/version fields must be nonempty strings.')
    return {k: info[k] for k in keys}


def read_plist(archive, name):
    if archive.getinfo(name).file_size > MAX_PLIST_BYTES:
        raise ValueError('IPA property list exceeds size limit.')
    value = plistlib.loads(archive.read(name))
    if not isinstance(value, dict):
        raise ValueError('IPA property list must be a dictionary.')
    return value


def sha256_file(path):
    h = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def fingerprint(path):
    """What a file is and holds, read through one descriptor and never through a link:
    {'device', 'inode', 'size', 'sha256'}."""
    with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW),'rb') as held:
        info=os.fstat(held.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('Not a regular file: '+str(path))
        digest=hashlib.sha256()
        for block in iter(lambda:held.read(1<<20),b''):
            digest.update(block)
        return {'device':info.st_dev,'inode':info.st_ino,'size':info.st_size,'sha256':digest.hexdigest()}


def ipa_info(path):
    """The identity of the app in an IPA. `path` may be an open file: it is then read
    through that descriptor and not opened again by name."""
    if hasattr(path,'fileno'):
        size=os.fstat(path.fileno()).st_size
        path.seek(0)
    else:
        size=path.stat().st_size
    if size > MAX_IPA_BYTES:
        raise ValueError('IPA exceeds file size limit.')
    with zipfile.ZipFile(path) as z:
        members=z.infolist()
        if len(members)>MAX_MEMBERS or sum(m.file_size for m in members)>MAX_EXPANDED_BYTES:
            raise ValueError('IPA exceeds archive limits.')
        if any(m.file_size < 0 or m.file_size > MAX_EXPANDED_BYTES for m in members):
            raise ValueError('Invalid IPA member size.')
        names=z.namelist()
        if len(names)!=len(set(names)) or z.testzip() is not None:
            raise ValueError('IPA ZIP integrity check failed.')
        mains=[n for n in names if n.startswith('Payload/') and n.count('/')==2 and n.endswith('.app/Info.plist')]
        if len(mains)!=1:
            raise ValueError('Expected exactly one primary app.')
        p=read_plist(z,mains[0])
        return app_identity(p)


def output_name(path,signature=None):
    if signature is None:
        signature=read_config(LOCAL).get('filename_suffix','loom')
    with zipfile.ZipFile(path) as z:
        name=None
        if 'iTunesMetadata.plist' in z.namelist():
            name=read_plist(z,'iTunesMetadata.plist').get('itemName')
        main=next(n for n in z.namelist() if n.startswith('Payload/') and n.count('/')==2 and n.endswith('.app/Info.plist'))
        info=read_plist(z,main)
        name=name or info.get('CFBundleDisplayName') or info.get('CFBundleName') or info['CFBundleIdentifier']
    return '_'.join(filename_component(v) for v in [name,info['CFBundleShortVersionString'],signature])+'.ipa'


def verify_result(source_info,output,report,seen=None):
    """Check a decrypted output against its report. With `seen` (a dict), what the checked
    file is and holds goes into it (`device`, `inode`, `size`, `sha256`): the file is
    opened once, not through a link, and hashed, identified and read as an archive through
    that one descriptor, and must still be the file at its name when the checks are over.
    Whoever delivers the file holds it against that again (see settle)."""
    if report.stat().st_size > MAX_REPORT_BYTES:
        raise ValueError('Decryption report exceeds size limit.')
    data=json.loads(report.read_text())
    if not isinstance(data,dict):
        raise ValueError('Decryption report must be an object.')
    if data.get('complete') is not True or data.get('plaintext_verified') is not True:
        raise ValueError('Decryption lacks complete plaintext verification; not a passed result.')
    count=data.get('encrypted_image_count')
    images=data.get('images')
    if type(count) is not int or count<=0 or not isinstance(images,list) or not images or count>len(images):
        raise ValueError('No verified encrypted images reported.')
    if any(not isinstance(i,dict) or type(i.get('cryptid_after')) is not int or i['cryptid_after']!=0 for i in images):
        raise ValueError('Encrypted image remains in report.')
    output_data=data.get('output')
    if not isinstance(output_data,dict) or not isinstance(output_data.get('sha256'),str):
        raise ValueError('Decryption report has no output hash.')
    with os.fdopen(os.open(output,os.O_RDONLY|os.O_NOFOLLOW),'rb') as held:
        info=os.fstat(held.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('Output is not a regular file.')
        if info.st_size > MAX_IPA_BYTES:
            raise ValueError('Output IPA exceeds file size limit.')
        digest=hashlib.sha256()
        for block in iter(lambda:held.read(1<<20),b''):
            digest.update(block)
        if digest.hexdigest()!=output_data['sha256']:
            raise ValueError('Output does not match the decryption report.')
        if ipa_info(held)!=source_info:
            raise ValueError('Output app identity/version differs from input.')
        held.seek(0)
        with zipfile.ZipFile(held) as z:
            if any('SC_Info' in n.split('/') for n in z.namelist()):
                raise ValueError('Account license files remain in output.')
        if not os.path.samestat(os.lstat(output),info):
            raise ValueError('Output was replaced while it was being verified.')
        if seen is not None:
            seen.update(device=info.st_dev,inode=info.st_ino,size=info.st_size,sha256=digest.hexdigest())
    return {'complete':True,'plaintext_verified':True,
            'encrypted_images':data['encrypted_image_count'],
            'decrypted_pages':data.get('decrypted_page_count'),
            'signature_verified':data.get('signature_verified',False)}


class Pipeline:
    def __init__(self):
        self.id=uuid.uuid4().hex
        self.work=safe(ROOT/'.runtime/runs'/self.id)
        self.record=safe(ROOT/'records'/(self.id+'.json'))
        self.data={'schema':1,'id':self.id,'status':'allocating','started':now(),'cleanup':'pending','steps':[]}
        if request_id():self.data['request']=request_id()
        save(self.record,self.data)
        try:
            for part in ['input','output','tmp','private-logs']:
                safe(self.work/part).mkdir(parents=True,mode=0o700)
        except BaseException as error:
            self.data.update(status='failed',failure_type=type(error).__name__)
            save(self.record,self.data)
            raise
        self.data['status']='running'
        save(self.record,self.data)
        self.env=os.environ.copy()
        # Do not inherit an unrelated secret descriptor from the caller.
        self.env.pop('DEV_IPA_PASSPHRASE_FD',None)
        self.env.update(XDG_STATE_HOME=str(safe(LOCAL/'state')),DEV_IPA_CACHE=str(safe(LOCAL/'cache')),
                        TMPDIR=str(self.work/'tmp'),UNFAIRPLAY_MODEL_DIR=str(safe(LOCAL/'models')))

    def execute(self,stage,command,secret=None,interactive=False,quiet=False,label=None):
        step={'stage':stage,'started':now()};self.data['steps'].append(step);save(self.record,self.data)
        human=label or stage.replace('-',' ')
        inplace=sys.stdout.isatty()
        live=inplace and not interactive
        ticks=[0]
        if interactive:
            print('  '+human,flush=True)
        elif live:
            print('\r  > '+human+'  '+progress_bar(0)+CLEAR_EOL,end='',flush=True)
        def progress():
            if live:
                ticks[0]+=1
                print('\r  > '+human+'  '+progress_bar(ticks[0])+CLEAR_EOL,end='',flush=True)
            elif not interactive:
                print('  '+human+' (working)',flush=True)
        env=self.env.copy();fds=();reader=writer=None
        if secret is not None:
            reader,writer=os.pipe()
            os.write(writer,secret);os.close(writer);writer=None
            env['DEV_IPA_PASSPHRASE_FD']=str(reader);fds=(reader,)
        code=130
        # When standard input is not a terminal there is nothing to answer a prompt with, so
        # the tool gets its own process group: an interrupt (the app's Cancel, or a run with
        # input redirected) can then confirm it stopped and clean up.
        try:
            with (self.work/'private-logs'/(stage+'.stdout')).open('x') as out,(self.work/'private-logs'/(stage+'.stderr')).open('x') as err:
                stdout=subprocess.DEVNULL if quiet else (None if interactive else out)
                stderr=subprocess.DEVNULL if quiet else (None if interactive else err)
                code=execute_child(command, record=self.data, persist=lambda: save(self.record,self.data),
                    terminal=interactive and sys.stdin.isatty(), env=env,cwd=self.work,stdin=None,stdout=stdout,stderr=stderr,pass_fds=fds,
                    progress=None if interactive else progress)
        finally:
            # Clean up and record the step first, so a failed terminal write never leaks a pipe.
            if reader is not None:os.close(reader)
            if writer is not None:os.close(writer)
            step.update(ended=now(),exit_code=code);save(self.record,self.data)
            if live:
                print(('\r  ✓ '+human+CLEAR_EOL) if code==0 else ('\r'+CLEAR_EOL),flush=True)
            elif interactive and code==0:
                print('  ✓ '+human,flush=True)
            elif code==0 and not interactive:
                print('  '+human+' done',flush=True)
        return code

    def withdraw(self):
        """A failed run keeps no output of its own making, and removes nothing else. From
        the output folder only the file under the run's own output name goes: as the very
        file that was verified when one was, else as what the tool left under that name.
        A kept encrypted original that is still the recorded file stays; so does anything
        found beside either. Returns what was left, as paths inside the run's folder."""
        left=[]
        work=pinned.at(self.work)
        if work is None:
            return left
        with work:
            for place in ('output','encrypted'):
                seen=work.find(place)
                if seen is None:
                    continue
                if not stat.S_ISDIR(seen.st_mode):
                    left.append(place)
                    continue
                folder=work.open(place,seen)
                try:
                    name,recorded=self.data.get('output_filename'),self.data.get('output_file')
                    if place=='output' and isinstance(name,str) and name and '/' not in name and name not in ('.','..'):
                        info=folder.find(name)
                        if info is not None and stat.S_ISREG(info.st_mode) and (
                                not isinstance(recorded,dict) or (recorded.get('device'),recorded.get('inode'))==(info.st_dev,info.st_ino)):
                            folder.discard(name,pinned.key(info))
                    rest=folder.names()
                finally:
                    folder.close()
                if rest:
                    left.extend(place+'/'+item for item in rest)
                else:
                    work.remove(place,known=seen,expected={place:pinned.key(seen)})
        return left

    def close(self,passed):
        assert_quiescent(self.data)
        # Only this newly-created run's disposable directories; never shared .local.
        for name in ('tmp','input'):
            path=safe(self.work/name)
            if present(path):
                remove_tree(path)
        left=[] if passed else self.withdraw()
        self.data.update(status='passed' if passed else 'failed',ended=now(),cleanup='transients-removed')
        if left:
            # Not the run's to remove, or kept on purpose: named, so they can be found.
            self.data['left_in_run']=left
        save(self.record,self.data)


def keep_original(run,ipa,source_checked):
    """Keep the App Store download beside the output: the very file that was checked
    (`source_checked`), moved between folders held open from the data root down with a move
    that cannot replace anything, and looked at where it arrived: there, alone, in a folder
    that is still at its place, holding what was checked. The record names it before it is
    moved, together with which file it is (the plan: a name alone would make any file found
    under it the run's, if the run is cut off here), and says what it is once it is there."""
    kept_name=output_name(ipa,'encrypted')
    run.data['planned']={'encrypted':kept_name}
    moving=left_file(kept_name,source_checked)
    if moving:
        run.data['planned']['encrypted_file']={'device':moving['device'],'inode':moving['inode']}
    save(run.record,run.data)
    with pinned.at(run.work) as held_work:
        source=held_work.open('input');kept=held_work.make('encrypted')
        try:
            before=source.find(ipa.name)
            if before is None or not stat.S_ISREG(before.st_mode) or (before.st_dev,before.st_ino)!=(source_checked['device'],source_checked['inode']):
                raise RuntimeError('the file under the name of the App Store download is not the one that was checked')
            pinned.move(source,ipa.name,kept,kept_name)
            if _arrived(kept,kept_name,pinned.key(before),source_checked['sha256'])!='file':
                raise RuntimeError('the encrypted original is not where it was saved')
        finally:
            source.close();kept.close()
    run.data['encrypted_filename']=kept_name
    run.data['encrypted_file']=recorded_file((source_checked['device'],source_checked['inode']),source_checked)
    run.data.pop('planned',None);save(run.record,run.data)


def not_kept(run,error,left=None):
    """The encrypted original could not be kept, or could not be confirmed as kept. What is
    in its folder is left there and named; an empty folder of the run's own making goes.
    `left` is the file the run itself put there (name, device, file number), when it put
    one: the record keeps that, so that a later cleanup removes that very file and nothing
    else. That something is in the folder never makes it the run's."""
    run.data['encrypted_error']=type(error).__name__
    run.data.pop('encrypted_leftover_file',None)
    if left is not None:
        run.data['encrypted_leftover_file']=left
    try:
        with pinned.at(run.work) as held_work:
            seen=held_work.find('encrypted')
            if seen is not None:
                if stat.S_ISDIR(seen.st_mode) and not held_work.inventory('encrypted').keys()-{'encrypted'}:
                    held_work.remove('encrypted',known=seen,expected={'encrypted':pinned.key(seen)})
                    run.data.pop('planned',None);run.data.pop('encrypted_leftover_file',None)
                else:
                    run.data['encrypted_leftover']='encrypted'
            else:
                run.data.pop('planned',None);run.data.pop('encrypted_leftover_file',None)
    except OSError:
        run.data['encrypted_leftover']='encrypted'
    save(run.record,run.data)


def left_file(name,what):
    """What a record writes down about the download a run put into its `encrypted` folder
    and can no longer call kept; None when there is nothing certain to write down."""
    if isinstance(name,str) and isinstance(what,dict) and type(what.get('device')) is int and type(what.get('inode')) is int:
        return {'name':name,'device':what['device'],'inode':what['inode']}
    return None


def original_lost(run):
    """Once more after the record is closed: the kept encrypted original is still the file
    the record wrote down, alone in its folder, at its place under the data root, and still
    holds what was checked (its bytes are hashed again: the same file emptied or written
    over is not the original that was kept). Returns
    None, or the error; the record then no longer names it as kept, and keeps which file
    the run had put there (see `not_kept`). Nothing is removed but an empty folder of the
    run's own making."""
    kept=run.data.get('encrypted_file') or {}
    wanted=(kept.get('device'),kept.get('inode'),stat.S_IFREG)
    state='absent'
    try:
        folder=pinned.at(run.work/'encrypted')
        if folder is not None:
            with folder:
                state=_arrived(folder,run.data['encrypted_filename'],wanted,kept.get('sha256'))
    except OSError:
        state='unknown'
    if state=='file':
        return None
    error=RuntimeError('the encrypted original is no longer where it was saved')
    left=left_file(run.data.get('encrypted_filename'),kept)
    run.data.pop('encrypted_filename',None);run.data.pop('encrypted_file',None)
    not_kept(run,error,left)
    return error


class Undelivered(RuntimeError):
    """The verified output is not, or cannot be shown to be, in the run's folder."""


def settle(run,content=True):
    """The delivery is settled against what was verified: the run's output folder, opened
    afresh from the data root down, holds exactly one file, under the output's name, and it
    is the very file the verification read, still holding what was verified (`content`:
    its bytes are hashed again). Anything else is not a delivery: a file that is gone, one
    put under its name, the same file written over, something beside it, a folder that
    cannot be looked at."""
    name,checked=run.data.get('output_filename'),run.data.get('output_file') or {}
    wanted=(checked.get('device'),checked.get('inode'),stat.S_IFREG)
    folder=pinned.at(run.work/'output')
    state='absent'
    if folder is not None:
        with folder:
            state=_arrived(folder,name,wanted,checked.get('sha256') if content else None)
    if state!='file':
        raise Undelivered('The decrypted app is no longer in the run folder.' if state=='absent' else
                          'What is in the run\'s output folder is not, or not only, the file that passed verification; '
                          'it was left where it is.')


def tool_config():
    # Read strictly: a tools.json that names something twice is not taken at its last word.
    config=read_config(LOCAL)
    tools={}
    for name in ['ipatool','unfairplay','keychain-bridge']:
        p=safe(LOCAL/'bin'/name)
        if hashlib.sha256(p.read_bytes()).hexdigest()!=config[name]:
            raise RuntimeError('Tool hash mismatch: '+name)
        tools[name]=str(p)
    return tools


def keychain_account():
    account=read_config(LOCAL).get('keychain_account','')
    if not isinstance(account,str) or not re.fullmatch(r'[0-9a-f]{32}',account):
        raise ValueError('Invalid Keychain scope.')
    return account


def keychain_secret(helper, record, persist):
    # The helper is checked through a descriptor and held; it is started from its held
    # folder, not through a path that could come to lead elsewhere.
    with held_helper(LOCAL) as tool:
        p=tracked_call([helper,'get',keychain_account()],record=record,persist=persist,tool=tool,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
    if p.returncode==0:
        if not 12<=len(p.stdout)<=4096:raise RuntimeError('Invalid stored passphrase.')
        return p.stdout
    if p.returncode!=44:
        raise RuntimeError('Keychain access failed or was cancelled; no login was retried.')
    raise RuntimeError('Generated unlock key is missing. Restore your own Keychain backup or reset and set up again; there is no user-chosen passphrase.')


def parse_arguments(arguments=None):
    parser=argparse.ArgumentParser(prog='ipa-loom.command', description=__doc__, allow_abbrev=False)
    parser.add_argument('target',nargs='?')
    parser.add_argument('--suffix',help='Optional filename suffix (not a signing identity).')
    parser.add_argument('--login',action='store_true',help='Explicitly refresh Apple authentication in your Terminal.')
    parser.add_argument('--keep-encrypted',action='store_true',help='Also keep the encrypted IPA downloaded from the App Store.')
    args=parser.parse_args(arguments)
    if args.suffix is not None:
        try:
            filename_component(args.suffix)
        except ValueError as error:
            parser.error(str(error))
    if args.login and not args.target and args.suffix is not None:
        parser.error('--suffix needs a target when used with --login.')
    if args.login and args.target and parse_target(args.target)[0] == 'installed-app':
        parser.error('Use --login separately; installed-app runs do not authenticate or download.')
    return args


def main():
    os.umask(0o077)
    args=parse_arguments()
    ensure()
    with locked(ROOT):
        # The receipt is read first and whole: one that only says "passed" beside signs of unfinished work stops the run.
        if receipt.unfinished():
            raise RuntimeError('Finish the interrupted cleanup before starting another run.')
        assert_idle(ROOT)
        tools=tool_config()
        if not args.target and not args.login:
            if not sys.stdin.isatty():raise ValueError('A target is required.')
            args.target=input('App Store URL, App ID, local IPA or installed iOS .app path: ').strip().strip('"\'')
        target=parse_target(args.target) if args.target else None
        if target and not model_files():
            raise RuntimeError('Reusable model is missing; restore the verified model before dumping.')
        run=Pipeline();passed=False
        installed=None;source_snapshot=None;problem=None
        try:
            run.data['input_kind']=target[0] if target else 'login'
            save(run.record,run.data)
            if args.login or (target and target[0]=='store'):
                secret=keychain_secret(tools['keychain-bridge'],run.data,lambda: save(run.record,run.data))
                if args.login:
                    if not sys.stdin.isatty():raise RuntimeError('Login requires your Terminal.')
                    code=run.execute('login',[tools['ipatool'],'auth','login'],secret,interactive=True,label='Signing in to the App Store')
                else:
                    code=run.execute('session-check',[tools['ipatool'],'--non-interactive','auth','info'],secret,quiet=True,label='Checking your App Store session')
                if code!=0:raise RuntimeError('Session unavailable or passphrase incorrect. The wrapper will stop; use --login if reauthentication is needed.')
                if target and target[0]=='store':
                    ipa=run.work/'input/source.ipa'
                    if run.execute('download',[tools['ipatool'],'download','--app-id',target[1],'--platform','iphone','--output',str(ipa)],secret,interactive=True,label='Downloading the app')!=0:
                        raise RuntimeError('IPA download failed; the wrapper will not retry or purchase. ipatool may have attempted token renewal.')
                del secret
            if target:
                if target[0]=='installed-app':
                    print('  Packaging the installed app',flush=True)
                    ipa=run.work/'input/source.ipa'
                    installed,source_snapshot=package_app(Path(target[1]),ipa)
                    run.data['source_copy_verified']=True
                    save(run.record,run.data)
                if target[0]=='file':
                    if Path(target[1]).stat().st_size > MAX_IPA_BYTES:
                        raise ValueError('Input IPA exceeds file size limit.')
                    ipa=run.work/'input/source.ipa';shutil.copyfile(target[1],ipa)
                info=ipa_info(ipa);run.data['app']=info;save(run.record,run.data)
                keeping=args.keep_encrypted and target[0]=='store'
                # What the download is, taken now: the file checked here is the one kept later.
                source_checked=fingerprint(ipa) if keeping else None
                output=run.work/'output'/output_name(ipa,args.suffix);run.data['output_filename']=output.name;report=run.work/'private-logs/decryption-report.json'
                if run.execute('decrypt',[tools['unfairplay'],'decrypt','--input',str(ipa),'--model',str(LOCAL/'models'),'--output',str(output),'--report',str(report),'--strip-account-data'],label='Decrypting the app')!=0:
                    raise RuntimeError('Decryption failed; private diagnostics were retained.')
                checked={}
                run.data['verification']=verify_result(info,output,report,checked)
                # What the verified file is, so that a file put under its name later is not taken for it.
                run.data['output_file']=checked;save(run.record,run.data)
                print('  ✓ Verifying the decryption',flush=True)
                if keeping:
                    # The download as Apple delivered it: still encrypted, with this account's license files.
                    # A failure here costs the encrypted original only: the decrypted app that
                    # passed verification is still delivered, and the command says which of the
                    # two was not.
                    try:
                        keep_original(run,ipa,source_checked)
                    except Exception as error:
                        problem=error
                        not_kept(run,error,left_file((run.data.get('planned') or {}).get('encrypted'),source_checked))
                # Before the run is called passed: the output is still the verified file, in its place.
                settle(run)
            passed=True
        except BaseException as e:
            run.data['failure_type']=type(e).__name__
            raise
        finally:
            try:
                if source_snapshot is not None:
                    run.data['installed_app_unchanged']=False
                    if scan_bundle(installed)!=source_snapshot:
                        raise RuntimeError('Installed app changed during this run; no output accepted. Retry after its update finishes.')
                    run.data['installed_app_unchanged']=True
            except BaseException as error:
                passed=False
                run.data['failure_type']=type(error).__name__
                raise
            finally:
                run.close(passed)
                print('  Record: '+str(run.record))
        if passed and target:
            try:
                # Once more now that the record says "passed", and the last thing before the
                # run is reported: the file is where the record says and still holds what was
                # verified. The same file written over while the record was being closed is
                # not a delivery.
                settle(run)
            except Undelivered as error:
                run.data.update(status='failed',failure_type='OutputMissing');save(run.record,run.data)
                raise RuntimeError(str(error)+' The run was recorded as failed; run the same command again.')
            if problem is None and run.data.get('encrypted_filename'):
                problem=original_lost(run)
            print('\n✓ Done')
            print('  Decrypted app:  '+str(output))
            if run.data.get('encrypted_filename'):
                print('  Encrypted app:  '+str(run.work/'encrypted'/run.data['encrypted_filename']))
            print('  plaintext_verified=true; not re-signed or installation-tested.')
            try:
                # Still under the data-root lock: also covers outputs from before this folder existed.
                shelf.link_all();listed=shelf.link(run.data)
                if listed:print('  In your Apps folder:  '+str(listed))
            except Exception as error:
                # The run has passed and its record is saved; this folder is only a listing.
                print('  The Apps folder was not updated: '+str(error))
            if problem is not None:
                left=run.data.get('encrypted_leftover')
                raise RuntimeError('The decrypted app was saved, but its encrypted original '
                                   +('could not be kept for certain ('+str(problem)+'): what is in '+str(run.work/left)+' was left there.' if left
                                     else 'could not be kept ('+str(problem)+').')
                                   +' Run the same command again to get one.')

if __name__=='__main__':
    try:main()
    except KeyboardInterrupt:print('Interrupted.',file=sys.stderr);sys.exit(130)
    except (OSError,ValueError,RuntimeError,KeyError,subprocess.CalledProcessError,zipfile.BadZipFile) as e:
        print('Stopped: '+str(e),file=sys.stderr);sys.exit(1)
