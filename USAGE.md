<!-- markdownlint-configure-file { "MD025": { "level": 2 } } -->

# Synopsis

```shell
mazurka [FLAGS] COMMAND
```

# Description

Book scanning pipeline for CZUR smart book scanners.

Tested on the ET24 Pro (04fc:6333) on Linux. Captures are driven by the
foot pedal (or the camera button on the unit's base): the scanner firmware
emits a full-resolution still frame on each press, which Mazurka saves as
a numbered page pair.

# Commands

`COMMAND` is one of the following:

`identity`
: Print the connected scanner's model, firmware, and serial.

`stream`
: Stream a preview and save every pedal-captured still to the output
: directory. Runs until Ctrl-C (or `--secs`).

`trigger`
: Stream and send a software scan trigger after a delay, testing the
: capture path without needing the pedal.

# Flags

The following flags are supported:

## `-o`, `--outdir=OUTDIR`

The directory to write captures into. Created if it does not exist.

The default value is: `captures`

## `--left-page=LEFT_PAGE`

The left page number of the first spread (right = left + 1). The counter
advances by two per captured document frame.

The default value is: `0`

## `--secs=SECS`

Stop after this many seconds. `0` means run until Ctrl-C (for `stream`)
or until the trigger policy finishes (for `trigger`).

The default value is: `0` for `stream`, `12` for `trigger`.

## `--delay=DELAY`

For `trigger` only: seconds after streaming starts to send the software
scan trigger.

The default value is: `3`

## `--live`

Also open an imv window mirroring the live preview, in addition to the
last-scanned page.

## `--no-preview`

Do not open any imv preview windows.

# Environment

Mazurka supports the following environment variable:

`MAZURKA_DEBUG`
: If set to a non-zero value, causes Mazurka to enable debug-level
: logging.
: Also prints stack traces for errors where it normally would not.
