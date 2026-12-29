# SPDX-License-Identifier: MIT
# Copyright (c) 2012-2026 Thiago de Freitas (https://github.com/thiagodefreitas)
"""``python -m ntpstats.cli``, as before the CLI became a package."""

import sys

from . import main

sys.exit(main())
