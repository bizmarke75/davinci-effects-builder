"""Module entrypoint for `python -m dveb`."""

import sys

from dveb.cli import main

if __name__ == "__main__":
    sys.exit(main())
