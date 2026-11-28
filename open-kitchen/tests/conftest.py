"""Pytest fixtures: each test gets a fresh isolated SQLite database."""
import os
import tempfile

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    tmp_dir = tempfile.mkdtemp(prefix="open-kitchen-test-")
    db_path = os.path.join(tmp_dir, "test.db")
    monkeypatch.setenv("OPEN_KITCHEN_DB", db_path)
    # Import after env var is set so DEFAULT_DB_PATH picks it up.
    from app import main
    from app.database import connect, init_db

    conn = connect(db_path)
    init_db(conn)
    main.app.state.db = conn
    with TestClient(main.app) as c:
        c.db = conn
        yield c
    conn.close()
