# Contributing to Mazurka

## Setting up Mazurka for development

To set up Mazurka, you need the Python project management tool
[uv](https://docs.astral.sh/uv).

Your OS user needs access to /dev/bus/usb/BBB/DDD, e.g. through
an udev rule on Linux. See the `contrib/udev` directory for an example.

You’ll also need the `imv` image viewer installed so you can test the preview windows.

### Installing uv

To install uv, see its
[installation instructions](https://docs.astral.sh/uv/getting-started/installation/).

To verify uv is working, run:

```shell
uv
```

## Development scripts and tasks

To see a list of available tasks, run: `uv run poe tasks`

### Running Mazurka

To execute Mazurka, run:

```shell
uv run poe cli
```

While running a scan on Linux, `uvcvideo` is detached and `/dev/video*`
disappears. The node is restored when the program exits.

### Running the tests

To execute the tests, run:

```shell
uv run poe tests
```

To execute a single test, run e. g.:

```shell
uv run poe tests -vv tests/test_api.py::test_hello
```

To execute tests from VS Code, use the test runner built into the Python extension.
You don’t need _Run tasks_ for executing tests.

### Running the linter

To execute the linter, run:

```shell
uv run poe linter
```

### Running the code formatting style check

To check the code base for formatting style violations that are not
covered by the linter, run:

```shell
uv run poe formatcheck
```

### Running the static type check

To execute the static type check, run:

```shell
uv run poe typecheck
```

### Running the entire CI pipeline locally

If you have [act](https://github.com/nektos/act) installed and a
Docker daemon active, run:

```shell
act
```

### Generating project documentation

To generate project documentation (HTML and man page), run:

```shell
uv run poe doc
```

To open the generated HTML documentation in your browser, run:

```shell
uv run poe html
```

To open the generated manual page in your terminal, run:

```shell
uv run poe man
```

## Maintenance

### Refreshing dependencies

If you get errors after a Git pull, refresh your dependencies:

```shell
uv sync
```

### Checking Mazurka’s dependencies for compatible updates

To check Mazurka’s dependencies for compatible updates, run:

```shell
uv lock -U --dry-run
```

### Updating requirements file for Read the Docs

To update the `doc/requirements.txt` file for Read the Docs, run:

```shell
uv export --only-group doc --output-file doc/requirements.txt
```

### Rebuild `mazurka-book-scan-local` for Arch Linux packaging tests

From a clean Git working tree, run:

```bash
(
  set -ex
  git add -p -- contrib/archlinux/mazurka-book-scan-local/PKGBUILD
  rm -fv contrib/archlinux/mazurka-book-scan-local/*.tar.zst
  env -C contrib/archlinux/mazurka-book-scan-local makepkg -cfs
  git checkout -- contrib/archlinux/mazurka-book-scan-local/PKGBUILD
  namcap contrib/archlinux/mazurka-book-scan-local/PKGBUILD
  sudo pacman -U contrib/archlinux/mazurka-book-scan-local/*.tar.zst
)
```

## Vendor protocol

Thanks to the work done on
[SilverGreen93/czur-scan-helper](https://github.com/SilverGreen93/czur-scan-helper),
the vendor protocol for the CZUR Aura Pro (VID 04fc, PID 1101) is known.
The ET24 Pro uses the same vendor protocol:

- XU1 (unit 1, GUID 63610682-...) is a command mailbox framed 7a .. a7.
  CS 0x0A (selector 10) <- `7a 10 a9 00 a7` is the scan trigger.

- The foot pedal / hand button / base Scan button are hardware triggers
  wired to the scanner firmware. They produce no USB events, HIDs, nor
  XU register changes. Pressing one makes the firmware autonomously
  capture and emit STI-flagged still frames on the isochronous video
  pipe (EP 0x82).

- Therefore, to add pedal support, Mazurka streams video and watches for
  unsolicited STI frames (UVC payload header byte 1, bit 0x20).
