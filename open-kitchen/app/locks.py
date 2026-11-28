"""Process-wide database lock shared by every mutating request.

The application uses one SQLite connection. Savepoints are connection-scoped,
so all database work must be serialized with this lock. The pickup settlement
flow deliberately releases it while waiting for the cashier, which keeps
normal kitchen work (exclusion changes, quarantine handling, preparation)
possible while a payment result is unknown.
"""
from __future__ import annotations

import threading

db_lock = threading.RLock()
