#!/usr/bin/env python3
"""Preview or remove the working files of one closed run, keeping its summary."""
import argparse
import json
import os
import stat
import sys

from runtime import ROOT, safe, save, now, load_run, directory, ensure, present
from processes import assert_quiescent, assert_idle, locked
import receipt
import pinned
import shelf
from setup import one_voice


def relist(report, data):
    """Give an earlier run of the same app and version the name under Apps that this run
    held. The record says which name is still owed, so the same command can finish it later.
    Only that one name is dealt with: nothing else under Apps can hold this up."""
    try:
        if isinstance(data.get('relist'), dict):
            shelf.restore(data['relist'])
        else:
            # Written by an earlier build, which did not say which name: every name is looked at.
            shelf.link_all(strict=True)
    except Exception as error:
        raise ValueError('The run was removed. An earlier run of the same app and version did not get its name in the '
                         'Apps folder back: ' + str(error) + '. Run the same command again to finish that.')
    data.pop('relist', None)
    save(report, data)


FOREIGN = ('a file that is not this run\'s is in its folder and would be removed with it: %s. Nothing was '
           'removed; move it away, then run the same command again.')


def strangers(args, data, target, runs, inventory=None, own=None):
    """What is in the run's folder and is not the run's to remove (see shelf.strangers)."""
    if inventory is None:
        inventory, own = runs.inventory(args.id, repair=True), shelf.own(data)
    inside = {path[len(args.id) + 1:]: what for path, what in inventory.items() if path != args.id}
    return [str(target / path) for path in shelf.strangers(inside, own, data)]


def say_left(found):
    """Say every name under Apps the removed run's file still has (shelf.traced). One that
    was written to since is said as that: it is the same file on disk, and what it holds
    now is not known to be what the run made."""
    for path, same in found:
        if same:
            print('Still in the Apps folder, and still this removed run\'s file: ' + path + '. It was not made by this '
                  'removal and was kept; it is yours to keep or remove.', file=sys.stderr)
        else:
            print('Still in the Apps folder: ' + path + '. By its file number it is the file this removed run made, '
                  'but its size or its time of last change is no longer what the run left: it may be that file, '
                  'changed since, and what it holds now was not checked. It was not made by this removal and was '
                  'kept; it is yours to keep or remove.', file=sys.stderr)


def main():
    try:
        remove()
    except RuntimeError as error:
        # One kind of refusal for the caller, whichever check made it.
        raise ValueError(str(error))


def remove():
    os.umask(0o077)
    # The whole flag or nothing: a shortened --apply must not authorize a deletion.
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('id')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    ensure()
    directory(ROOT / 'records')
    with locked(ROOT):
        report, data = load_run(args.id)
        assert_quiescent(data, report.name)
        # The same block as every other removal: while any tool's end is unknown, or a
        # cleanup is unfinished, nothing is deleted.
        if receipt.unfinished():
            raise ValueError('finish the interrupted cleanup before deleting a run')
        try:
            one_voice()
        except RuntimeError as error:
            raise ValueError(str(error))
        assert_idle(ROOT)
        target = safe(ROOT / '.runtime' / 'runs' / args.id)
        # The folder that holds the runs is held open from here to the end: what is looked
        # at below and what is removed are then the same folders, whatever a path comes to
        # mean in between.
        runs = pinned.at(target.parent)
        try:
            finish(args, report, data, target, runs)
        finally:
            if runs is not None:
                runs.close()


def finish(args, report, data, target, runs):
    seen = runs.find(args.id) if runs is not None else None
    there = seen is not None
    if there and not stat.S_ISDIR(seen.st_mode):
        raise ValueError('run target is not a directory')
    print(json.dumps(dict(target=str(target), apply=args.apply, preserve=str(report))))
    if not args.apply:
        # The preview refuses what the removal would refuse, and names it.
        if there and data.get('cleanup') != 'done':
            foreign = [path for path in strangers(args, data, target, runs)
                       if not path.startswith(str(target / 'unlisting') + '/')]
            if foreign:
                raise ValueError(FOREIGN % ', '.join(foreign))
        return
    decided = data.get('listing') if data.get('listing') in shelf.DECISIONS else None
    if data.get('cleanup') == 'done' and there:
        # The run was removed and its record says so. A folder at its place now was put
        # there since: nothing in it was made by this run, and a finished deletion gives no
        # right to delete what came later under the same name.
        raise ValueError('this run was already removed, and its record says so. What is at ' + str(target) + ' now was '
                         'put there since and is not this run\'s; it was kept. Move it away if it should not be there.')
    if data.get('cleanup') == 'done' and not there:
        # Already removed. What was decided about its name under Apps stands. A record
        # without a usable decision (one an earlier version closed, or one that could not
        # be decided) has its name looked at again: a leftover no run accounts for raises,
        # and what cannot be told stays undecided and is said again.
        if decided is None:
            data['listing'], notes = shelf.unlink(data)
            save(report, data)
            for note in notes:
                print(note, file=sys.stderr)
        # Names the removed run's file still had are looked for each time, by what the file
        # is and not by where it was last seen: one that was renamed, moved deeper into
        # Apps or written to (made longer or shorter) is still found and still said. The
        # note goes only when no such file is left anywhere under Apps.
        if 'leftovers' in data or data.get('cleanup_files'):
            found = shelf.traced(data)
            left = [path for path, _ in found]
            if left != data.get('leftovers'):
                if left:
                    data['leftovers'] = left
                else:
                    data.pop('leftovers', None)
                    data.pop('cleanup_files', None)
                save(report, data)
            say_left(found)
        if data.get('relist'):
            relist(report, data)
        return
    if data['status'] in ('allocating', 'running'):
        # The lock is held and no tool of this run is alive, so the run was cut short
        # and nothing will finish it. Close it; its folder goes like any other run's.
        data.update(status='failed', failure_type='Interrupted', ended=now())
    if there:
        # Before anything is taken out of Apps or written down as begun: something in the
        # run's folder that is not the run's stops the deletion with nothing changed.
        # (What an earlier attempt left in the holding folder is settled below, where a
        # file that is not the run's is put back.)
        foreign = [path for path in strangers(args, data, target, runs)
                   if not path.startswith(str(target / 'unlisting') + '/')]
        if foreign:
            raise ValueError(FOREIGN % ', '.join(foreign))
    # Which name under Apps this removal frees for an earlier run, while the record can
    # still say so.
    owed = data.get('relist') or shelf.owed(data)
    # Audit intent survives interruption or partial deletion. What the run's output file is
    # is written down first: once it is gone, this finds and reports names it still has.
    # It never makes a file the run's own.
    # It is written down once, by the first attempt that finds the run's file: a later
    # attempt is held to it, and a file put under the output's name since is not taken for
    # the run's (see shelf.own).
    data.update(cleanup='started', cleanup_started=now())
    if there:
        # Which folder is being removed, so that it is still known when a removal is cut
        # off in the moment the emptied folder has a name of the engine's own.
        data['cleanup_folder'] = seen.st_ino
    if not data.get('cleanup_files'):
        data['cleanup_files'] = shelf.files(data)
    save(report, data)
    # The Apps folder names the same file. That name goes first, while the run's own
    # file is still there to tell it from another run's or a person's. If it cannot be
    # checked or taken away, nothing else is removed and the record stays at "started",
    # so the same command can be run again.
    data['listing'], notes = shelf.unlink(data, decided, persist=lambda: save(report, data))
    save(report, data)
    for note in notes:
        print(note, file=sys.stderr)
    if there:
        # Everything in the run's folder is written down, judged, and then removed as
        # exactly that: a file put in afterwards, or exchanged for one of these, is not in
        # the list, stops the removal and is kept.
        own = shelf.own(data)
        inventory = runs.inventory(args.id, repair=True)
        foreign = strangers(args, data, target, runs, inventory, own)
        if foreign:
            raise ValueError(FOREIGN % ', '.join(foreign))
        # The holding folder goes first, while the output file is still there to show that
        # what it holds are second names of that file.
        work = runs.open(args.id, seen, repair=True)
        try:
            work.remove('unlisting', expected={path[len(args.id) + 1:]: what for path, what in inventory.items()})
        finally:
            work.close()
        runs.remove(args.id, expected=inventory, known=seen)
    if runs is not None and runs.find(args.id) is not None:
        raise ValueError('the run folder is still there')
    if runs is not None and type(data.get('cleanup_folder')) is int:
        # An earlier attempt was cut off after it had emptied the run's folder and given it
        # the name it is removed under. It is that very folder, empty: it goes now. One
        # that holds something again is kept, and the removal stops and names it.
        for name in runs.names():
            info = runs.find(name)
            if pinned.going(name) and info is not None and stat.S_ISDIR(info.st_mode) \
                    and info.st_ino == data['cleanup_folder']:
                runs.remove(name, known=info, expected={name: pinned.key(info)})
    data.pop('cleanup_folder', None)
    # Names the file got while the folder was going, or that a person gave it: found by
    # what the file was, reported now and on every later run, and kept.
    found = shelf.traced(data)
    left = [path for path, _ in found]
    data.pop('unlisting', None)
    if left:
        data.update(leftovers=left, listing='kept')
    else:
        data.pop('cleanup_files', None)
    data.update(cleanup='done', cleaned=now())
    if owed:
        data['relist'] = owed
    save(report, data)
    say_left(found)
    if owed:
        # An earlier run of the same app and version gets the name back.
        relist(report, data)

if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, KeyError, json.JSONDecodeError) as exc:
        print('error: ' + str(exc), file=sys.stderr)
        sys.exit(1)
