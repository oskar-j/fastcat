"""``python -m fastcat``, the same as the ``fastcat`` command."""

import sys

from fastcat.cli import main

if __name__ == '__main__':
    sys.exit(main())
