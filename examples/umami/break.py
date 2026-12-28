"""Cause a planned failure in the local Umami example, or reset it.

python examples/umami/break.py port       app listens on the wrong port
python examples/umami/break.py image      a release that crashes at startup
python examples/umami/break.py database   the database is stopped, but the heartbeat still says ok
python examples/umami/break.py password   wrong database password (no allowed fix)
python examples/umami/break.py reset      back to the original settings
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from breaker import Breaker  # noqa: E402

APP = Breaker(
    "UMAMI",
    {
        "port": "PORT=4000",
        "password": "DATABASE_URL=postgresql://umami:wrong-one@db:5432/umami",
    },
    'CMD ["node", "no-such-file.js"]',
)

if __name__ == "__main__":
    APP.cause(sys.argv[1] if len(sys.argv) == 2 else "", Path(__file__).resolve().parent, "ov-umami")
    print("Done.")
