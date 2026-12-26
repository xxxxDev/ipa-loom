# IPA Loom for Mac

Install with `brew install --cask xxxxDev/tap/ipa-loom`, or download the disk image from the [latest release](https://github.com/xxxxDev/ipa-loom/releases/latest). The rest of this page is for building it yourself.

A native window over the same engine the terminal command runs. It starts the engine, reads the records the engine writes, and shows your decrypted apps. It holds no account, model or IPA of its own: everything stays in the private data folder (`~/Library/Application Support/IPA Loom`), shared with `ipa-loom.command`.

<p align="center">
  <img src="../docs/assets/screens/ipa-loom-app-setup-dark.svg" alt="First setup in the app: choose an installed app, then the tools, Apple sign-in, the administrator password and the model, until IPA Loom is ready; fictional account and apps, sample data, not a real run" width="820">
</p>
<p align="center">
  <img src="../docs/assets/screens/ipa-loom-app-library.png" alt="The Library page with two fictional apps, one card each: the newest decrypted version with its files, an earlier version listed under it, folder and delete buttons, and a newer App Store version offered to decrypt; sample data" width="820">
</p>

The pictures show sample data, drawn by the app itself with fictional apps; no account, model or real IPA was used.

The app is dark only and uses Liquid Glass on macOS 26 and later, with a plain material on macOS 14 and 15.

## Build

From the repository root, double-click `ipa-loom-app.command`, or run:

```sh
mac/build-app.sh
open "mac/build/IPA Loom.app"
```

Apple's Command Line Tools are enough; Xcode is not needed. The build copies the engine (`scripts`, `config`, `patches`, `native`, `licenses`) into the app, so the app keeps working if this folder moves. The signature is ad hoc by default: made on this Mac, for this Mac. A release build is signed with the project's own self-signed certificate when `mac/signing.env` (kept out of git) names one; the variables are listed at the top of `mac/build-app.sh`. It is not a Developer ID and the app is not notarized.

## What it does today

| Page | What it shows |
| --- | --- |
| Decrypt | Paste an App Store link or App ID, or drop an `.ipa` or an installed `.app`. Shows the run's steps and files, and can cancel it. The field takes an app, not an option: text that starts with `-` is refused. A run is shown as done only when, after the engine has exited, its record is a regular file reached without any link, still carries that run's label and passed complete verification, and its output is a regular file directly in that run's own output folder: a valid run ID, a plain file name, no link on the way, no more than two names (its own and the one in the `Apps` folder), and not the same file (device and inode) as anything in the run's `encrypted` or `input` folder, which have to be readable too. The file also has to be the one the record wrote down when the engine verified it: not empty, the same device and file number, the same size, and the same contents. The app reads the file once, when the run has ended and off the main thread, and compares its SHA-256 with the one in the record. A record that wrote down no file, left out the size or the SHA-256, or wrote them in a form that cannot be read, does not make a run done, even when the Library goes on to list that run by its rule for earlier records. Right after that reading the file is looked at once more and still has to be that file, of that size and unchanged since the reading began. The contents are not read again later: a file written over in place to the same size after that is not noticed by the app (one that was emptied, made longer or shorter, or replaced is left out of the Library). A record that says passed and also names a tool that may still be running, a failure, or an unfinished cleanup is not a success. When the engine saved and verified the decrypted app but could not keep its encrypted original, the page says exactly that, whether the engine ended with an error or without one: the app is in your Library, the original was not kept, with the engine's reason when it gave one. Such a run is not shown as done, and its decrypted file stays on the page. A run you had cancelled is the exception: when the engine ends with an error after a cancel, the page reports the cancel by the rule for cancelled runs below, also when the decrypted app had already been saved, and the Library lists it. The record is read again after the output check and has to be unchanged; what was seen while it ran does not count. A reason the engine printed for a stop is read to the end of its output, for up to two seconds after it exits; when a tool keeps the output open longer, the page says the output was cut short. A cancelled run is called cleaned up only when its record says so with no tool left unsettled, its run folder holds nothing but its private logs, and the engine printed no stop reason and no line saying files were kept or a tool may still be running. Those lines are noted as they arrive, so a long output after them does not hide them. It is called not started only when the records and runs folders could be looked at, show no run from it, and the engine printed no such line. Otherwise the page shows the engine's stop reason, or says the cleanup or the start could not be confirmed and names the folder, including one it could not look at. |
| Library | Every decrypted app still on disk, one card for each app: its newest version with its files and a button that shows each in Finder, then the earlier versions you still hold. A run is listed when its record is a regular file reached without any link, says passed and names an app, and its output passes the checks of place and kind that a run shown as done passes (so it is not a link, not empty and not the encrypted original); it is not asked for a recorded size or SHA-256, and its contents are not read. When the record wrote down which file its output is, the file has to be that one (device, file number, and size when given); a record of an earlier version that wrote none down is still listed. The Library does not read what a file holds each time it is shown: a file written over in place to the same size after its run ended is still listed. A record whose note about its file cannot be read, or that says passed beside a tool that may still be running, a failure or an unfinished cleanup, is left out and named. It does not need complete verification or a label, so earlier runs are listed too. When a record or an output cannot be read, the page says the Library may be incomplete and names it. Each version can be deleted, after a confirmation: that removes the run's decrypted IPA, the name in the `Apps` folder that the run's record shows the engine made, any kept encrypted original and the run's private logs, and leaves its entry in Activity. A name the record does not show (one that v2026.12.5 made and no later version recorded, or one of your own) is kept: the app then says where it is and offers to open the `Apps` folder, and the file stays there until you remove it. Can ask the App Store for an app's current version and decrypt it when the Library does not hold it yet. |
| Activity | Every run the engine has recorded. |
| Setup & Health | Whether the engine is ready, where your private data is, and whether a newer release is out. When an earlier setup did not finish, Clean Up rolls it back; if that cannot run, the reason stays on the page and Clean Up is not offered again until you check again. |

An App Store run started from the app also keeps the encrypted download (`--keep-encrypted`), so the Library shows both files. Earlier runs, local files and installed apps have no kept original.

Check App Store Version, on a Library card or for every app at once, asks Apple's public lookup (`itunes.apple.com`) which version it lists now. The request carries the app's bundle identifier and a country (this Mac's region, then the United States store if the app is not listed there), and no account, model or file. It runs only when you ask. The version shown is that store's; the store your account buys from may list a different one. When the store's version is newer than every copy in the Library, Decrypt starts the usual App Store run for it, with the same sign-in and the same limits: an app your account is not entitled to does not download.

First-time setup runs in the app, from Setup & Health: pick the installed app, then answer the Apple sign-in and the Mac administrator password in the app's own forms. The engine's sign-in and system tools still do the asking, on a private terminal the app stands in front of (`scripts/terminal_bridge.py`); the app passes on what you type and saves none of it. The same setup in Terminal stays available. Setup being ready and its first decrypted app being saved are reported in separate sentences: the first app counts as saved only when the setup journal, the run's record and the file agree on the request, the run and the file name, the file is the non-empty file the record wrote down (device, file number, size and SHA-256, all four written down, the contents read once as for a run just finished), and the record names no tool that may still be running, no failure and no unfinished cleanup. When that cannot be confirmed the result says so: it says that the Library lists a copy from this setup when it does, and otherwise only to check the Library before decrypting again. It does not say the file is missing. When the engine noted that the first app's encrypted original could not be kept, the result says that in a sentence of its own, beside readiness and the first app. The journal and the record are read only as regular files reached without a link. Exit 0 alone does not count as ready: the app runs the engine's own check (`--doctor`) again, waits for it at most 20 seconds, and reports ready only when it exits 0 and says exactly two things: a line `Ready`, then a line `Private data: ` followed by the data folder this app reads. The app works that path out the way the engine does (the same setting, the same home folder, the spelling put in order without following a link) and compares the two as text; an answer that names no folder or another one is not ready, and the app looks at nothing in a folder the answer names. Any other line beside them (a blocked setup, an unfinished cleanup), no output, a blank or unknown answer, a failure or a check that runs out of time is reported as not ready, with the check's own reason when it gave one. The same rule decides the readiness shown in Setup & Health. The model is reported as verified only when this setup's journal says so. The first app is reported as not saved only when this setup's journal says saving it failed and every record could be read with no copy from this setup in the Library; then you decrypt it from the Decrypt page. When the app cannot confirm either way, it says so and points at the Library. A cancelled setup is reported as leaving nothing only when the data folder could be looked at and holds neither staged files nor an installation.

## Updates

The app looks for a newer release once a day, and when you choose Check for Updates in the IPA Loom menu. It asks GitHub for the public list of this project's releases and sends nothing about you or your apps. The daily check can be switched off in Setup & Health.

Nothing is downloaded until you choose Install and Restart. The app then downloads the release's disk image and installs it only if every check passes: the image matches the SHA-256 GitHub records for it, and the app inside is signed with the same certificate as the one running and is the version offered. The new app and the old one change places in one step, so there is never a moment without an app, and IPA Loom then restarts. It will not install while a decryption or setup is running.

A copy that cannot do this safely does not try: a build signed ad hoc (which is what `mac/build-app.sh` makes without a certificate), one macOS runs from a temporary place, one in a folder it cannot write, one whose folder (or any folder above it) other accounts can change, or one on another disk than your home folder. This is checked before anything is downloaded and again just before the swap. It shows the release page and the Homebrew command instead.

An update replaces only the app. Your setup, model and Library stay in the private data folder.

## Release image

```sh
mac/build-app.sh && mac/make-dmg.sh
```

`make-dmg.sh` packs the built app into `mac/build/IPA-Loom-<version>-arm64.dmg` and prints its SHA-256. The image is not signed or notarized, so a downloaded copy needs Open Anyway in System Settings on first launch. A fork sets `IPA_LOOM_REPOSITORY=owner/name` when building so its app looks at its own releases.

## Layout

```
mac/
  Package.swift           Swift package, one executable target
  build-app.sh            builds and signs "IPA Loom.app" into mac/build/
  make-dmg.sh             packs the built app into a disk image for a release
  AppIcon.svg             icon source; Resources/AppIcon.icns is made from it
  Sources/IPALoom/
    IPALoomApp.swift      entry point, window and menus
    AppModel.swift        app state and the running session
    Engine.swift          starts the engine and reads its records
    Look.swift            colours, glass, backdrop and shared pieces
    RootView.swift        sidebar and page frame
    DecryptPage.swift     link field, drop area and the run view
    LibraryPage.swift     Library and Activity
    HealthPage.swift      Setup & Health
    StoreVersion.swift    asks the App Store for an app's current version
    Update.swift          looks for a newer release
    UpdateInstall.swift   downloads, checks and installs one
    Snapshot.swift        debug only: draws each page to a PNG file
```

## Check the layout without opening a window

A debug build can draw every page to PNG files with sample data. It does not start the engine or read your private data.

```sh
cd mac && swift build
IPA_LOOM_APP_SNAPSHOT=/tmp/ipa-loom-pages .build/debug/IPALoom
```

The pictures show the layout, not the glass, which the window server adds.
