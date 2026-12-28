"""Import BEFORE the application, even when running a single test file."""

import os
import sys
import tempfile
from pathlib import Path

root = tempfile.TemporaryDirectory(prefix="astock-isolated-")
Path(root.name, ".isolated").touch()
os.environ["ASTOCK_TEST_ROOT"] = root.name
tempfile.tempdir = root.name


def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
        raise RuntimeError("offline regression suite")


sys.addaudithook(offline)
assert "backend.storage" not in sys.modules, "storage must be isolated before imports"
