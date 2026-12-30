"""Own one benchmark check's temporary files for the lifetime of its stdin pipe."""

import json
import sys
import tempfile

if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="scrutare-check-") as directory:
        print(json.dumps(directory), flush=True)
        sys.stdin.buffer.read(1)
