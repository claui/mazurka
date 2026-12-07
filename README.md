# Mazurka

Book scanning pipeline for CZUR smart book scanners.

Tested on the ET24 Pro (04fc:6333) on Linux.

## Installation

### Prerequisites

Your OS user needs access to /dev/bus/usb/BBB/DDD, e.g. through
an udev rule on Linux. See the `contrib/udev` directory for an example.

Mazurka uses the `imv` image viewer for monitoring a live preview and
the last scanned page, so you may want to install that too.

### Installing from PyPI

To install Mazurka from PyPI, open a shell and run:

```shell
pip install mazurka-book-scan
```

If that doesn’t work, try:

```shell
python3 -m pip install mazurka-book-scan
```

### Installing from the AUR

Direct your favorite
[AUR helper](https://wiki.archlinux.org/title/AUR_helpers) to the
`mazurka-book-scan` package.

## Usage

```shell
mazurka [FLAGS] COMMAND
```

See
[`USAGE.md`](https://github.com/claui/mazurka/blob/main/USAGE.md)
or `man mazurka` for details.

You can also browse the
[API reference on Read the Docs](https://mazurka.readthedocs.io/en/stable/autoapi/mazurka/)
for details.

## Contributing to Mazurka

See [`CONTRIBUTING.md`](https://github.com/claui/mazurka/blob/main/CONTRIBUTING.md).

## Acknowledgements

Adapted from
[SilverGreen93/czur-scan-helper](https://github.com/SilverGreen93/czur-scan-helper),
which reverse-engineered the same Sunplus UVC bridge on the CZUR
Aura Pro (VID 04fc, PID 1101). The ET24 Pro shares the identical
vendor protocol.

## License

Copyright (c) 2026 Claudia Pellegrino

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
For a copy of the License, see [LICENSE](https://raw.githubusercontent.com/claui/mazurka/refs/heads/main/LICENSE).
