"""Cause a planned failure in the local Miniflux example, or reset it.

python examples/miniflux/break.py listen     app listens where nobody can reach it
python examples/miniflux/break.py image      a release that crashes at startup
python examples/miniflux/break.py database   the database is stopped
python examples/miniflux/break.py password   wrong database password (no allowed fix)
python examples/miniflux/break.py reset      back to the original settings
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from breaker import Breaker  # noqa: E402

APP = Breaker(
    "MINIFLUX",
    {
        "listen": "LISTEN_ADDR=127.0.0.1:8080",
        "password": "DATABASE_URL=postgres://miniflux:wrong-one@db/miniflux?sslmode=disable",
    },
    'ENTRYPOINT ["/usr/bin/miniflux", "-no-such-flag"]',
)

if __name__ == "__main__":
    APP.cause(sys.argv[1] if len(sys.argv) == 2 else "", Path(__file__).resolve().parent, "ov-miniflux")
    print("Done.")
