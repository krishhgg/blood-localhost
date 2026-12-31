# Archives and install script

`.github/workflows/builds.yml` builds an archive for macOS arm64, Linux x86-64 and Linux arm64, and installs and uses each one inside its job. It stores nothing. `scripts/install.sh` installs the right one into `~/.local/bin`, without sudo.

## Sub-features

- `archive-contents`: each archive holds `bdev`, `LICENSE`, `THIRD-PARTY.md` and, in `blood-licenses`, the three license files of the Blood toolchain that built it. Packing fails if one is missing.
- `release-folder`: `install.sh` lies next to the archive and is listed in `SHA256SUMS`, so a user needs no clone of the repository.
- `linked-parts`: `scripts/ci/build-archive-binary.sh` builds with a linker map and lists every file that is linked in and does not come from Blood. It fails if `THIRD-PARTY.md` does not name one of them.
- `binary-needs`: the binary needs only `libSystem` and macOS 15, or only `libc.so.6` and glibc 2.34. `scripts/ci/check-binary-needs.sh` compares this with the limits in `install.sh`.
- `install-choice`: the script picks the archive by system and CPU, also in a shell under Rosetta, and by `--version` if the folder holds several versions.
- `install-refusal`: an Intel Mac, macOS 14, glibc before 2.34, musl, a 32-bit system on a 64-bit kernel, an old CPU and any other system get an error that lists what is supported. So do a wrong sum, a missing archive, a `--version` that is not `X.Y.Z`, sudo, and another program or a link in the place of `bdev`. Nothing changes then.
- `install-update`: a new version replaces the old one in one step, and only after it has started once.
- `install-report`: the output names the installed file, the archive, a missing `PATH` entry, how to remove `bdev` and where its state stays. The printed commands are quoted for the shell, so they also work for a folder with `$`, quotes or a backslash. After an update they use the full path if `bdev` in `PATH` is another file.
- `install-interrupted`: Ctrl-C, `TERM` and `HUP` leave no temporary folder and no half-installed file.
- `real-projects`: a Builds run by hand also installs the archive, runs new Vite and Next.js projects with npm and pnpm in two worktrees each, looks at them in a browser, changes a file, and removes `bdev`.

## How to get to it (user POV)

- `scripts/install.sh [--from DIR] [--version X.Y.Z] [--bin-dir DIR]`
- The Builds workflow, started by hand or by a tag such as `v0.1.0`. Its log shows the linked parts, the needs of the binary, the content of the archive and the first use.

## Driving it with archives in a local folder

Preconditions: Python 3. The second step also needs Blood and Clang.

1. Run `python3 scripts/verify-install-script.py`. It pretends to be each supported and refused system, with archives of its own. Every line starts with `ok:`, except the last one with the count. Add a shell to run the script with it, for example `dash`, `bash` or `zsh --emulate sh`.
2. Build, check and pack the real binary, here on Linux arm64:

   ```sh
   ./scripts/ci/build-archive-binary.sh out/binary
   ./scripts/ci/check-binary-needs.sh out/binary
   ./scripts/package.sh out/binary linux-arm64 ~/.blood/default dist
   (cp scripts/install.sh dist && cd dist && sha256sum *.tar.gz install.sh > SHA256SUMS)
   ```

3. Install and use it on the oldest supported system. The image has Python, but no Blood, Clang or Git:

   ```sh
   docker run --rm --init --network none --user 1000:1000 -v "$PWD:/work:ro" almalinux:9 \
     python3 /work/scripts/verify-installed.py /work/dist
   ```

   It installs `bdev`, asks for its version and contract, starts the daemon and a small server, opens the page, stops both and removes `bdev`.

4. Use it with real projects, as an ordinary user. This needs Git, Node 22 with npm, the npm registry, and Chrome or Chromium. `ACCEPT_CHROME` names the browser:

   ```sh
   ACCEPT_CHROME=/usr/bin/google-chrome python3 scripts/acceptance/accept.py dist
   ```

   It works in a new folder with a home folder of its own. The last line is `0 failed: []`, and the folder is then removed.

## Gotchas

- The command name is in one place, `NAME` in `scripts/install.sh`. The archive names and the checks follow it.
- Without `BLOOD_NO_RELR=1`, a Linux binary asks for `GLIBC_ABI_DT_RELR`, which only glibc 2.36 and newer have. It then does not start on Ubuntu 22.04 or RHEL 9, although every numbered symbol version is old enough.
- `verify-installed.py` stops on a system where Blood or Clang works, because it would prove nothing there. On a Mac it turns the compiler stubs of the Command Line Tools off for the run.
- There is no release yet, so the script without `--from` ends with a download error. `verify-install-script.py` checks the addresses it asks for with a pretended `curl`.
- `SHA256SUMS` comes from the same place as the archives. It finds damage, not a forged archive.
- The Mac binary is not notarized. On a hosted macOS 15 runner, an archive fetched with `curl` had no quarantine mark, and `bdev` started without a warning. With the mark of a browser, `install.sh` keeps the mark on the installed file and `spctl --assess` says `rejected`. The runner still started it, which does not show what a user's Mac does. Do not remove the mark in the script.
