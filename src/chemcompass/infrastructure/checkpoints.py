"""LangGraph persistence: one SQLite file, one thread per job."""
from __future__ import annotations

import sqlite3
from pathlib import Path


def open_checkpointer(path: str | Path):
    """Return a SqliteSaver bound to ``path``.

    ``check_same_thread=False`` because the graph may be resumed from another
    transport thread (CLI now, HTTP later); the saver serialises its own writes.
    """
    from langgraph.checkpoint.sqlite import SqliteSaver

    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    saver = SqliteSaver(conn)
    saver.setup()
    return saver
