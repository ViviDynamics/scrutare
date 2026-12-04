"""A caller's request to stop a review that a newer push superseded (#112).

The App worker names a private file in `SCRUTARE_STOP_FILE` and, when a newer push arrives
while the review runs, writes it before interrupting the CLI. An interruption with the file
present is a stop for a newer head: the review exits superseded (3) and, under iterative,
gives back the round it reserved. Without the file an interruption is what it always was.
"""

from __future__ import annotations

import os

STOP_FILE_VARIABLE = "SCRUTARE_STOP_FILE"


def stop_requested() -> bool:
    """Whether the caller asked this review to stop because a newer push superseded it."""
    path = os.environ.get(STOP_FILE_VARIABLE)
    return path is not None and path != "" and os.path.isfile(path)
