import os
import uuid

import psycopg
import pytest

from opsverity.db import Database


@pytest.fixture
def db():
    base = os.environ.get("OPSVERITY_DATABASE_URL")
    if not base:
        pytest.skip("OPSVERITY_DATABASE_URL is not set")
    name = f"ov_test_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(base, autocommit=True) as c:
        c.execute(f"CREATE DATABASE {name}")
    d = Database(base.rsplit("/", 1)[0] + "/" + name)
    yield d
    d.close()
    with psycopg.connect(base, autocommit=True) as c:
        c.execute(f"DROP DATABASE {name} WITH (FORCE)")
