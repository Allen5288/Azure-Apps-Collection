"""Make the case folder importable when pytest runs from anywhere.

The function code imports `shared.reminders` as a top-level package, so
the case folder itself has to be on sys.path. This keeps the tests
working whether pytest is run from the case folder or the repo root.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
