"""Make the case folder importable when pytest runs from anywhere.

The function code imports `shared.intake` as a top-level package,
so the case folder itself has to be on sys.path. This keeps the
tests working whether pytest is run from the case folder or the
repo root.

Day 1 needs no Azure settings: the queue connection is the
function app's own storage account (AzureWebJobsStorage), which
the runtime provides, and nothing here touches Azure.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
