import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for k in ("DOWNLOAD_SOURCES", "PLEX_URL", "ENGINE_URL"):
    os.environ.pop(k, None)
os.environ.update(DATA_DIR=tempfile.mkdtemp(), DOWNLOAD_DIR=tempfile.mkdtemp(), ND_URL="http://127.0.0.1:9", SESSION_SECRET="test")
