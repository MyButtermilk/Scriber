"""Bounded transcript previews and the shared history search projection."""

import re
import sqlite3
from itertools import islice

_FTS_TOKEN_RE = re.compile(r"\w+(?:-\w+)*", re.UNICODE)
_PREVIEW_WORDS = 16


def extend_preview(words: list[str], text: str) -> tuple[str, bool]:
    """Append only visible words and inspect one more for the ellipsis."""
    matches = re.finditer(r"\S+", text or "")
    words.extend(match[0] for match in islice(matches, _PREVIEW_WORDS - len(words)))
    more = next(matches, None) is not None
    return " ".join(words) + ("..." if more else ""), more


def transcript_preview(text: str) -> str:
    return extend_preview([], text)[0]


def transcript_fts_query(query: str, *, max_terms: int = 8) -> str:
    text = str(query or "").lower()
    # Python's \w includes "_", but FTS5 treats it as a separator. Keep
    # punctuation-only queries like "_%" on the literal substring path.
    if not any(char.isalnum() for char in text):
        return ""
    # Quoting makes hyphens literal. The pattern cannot contain quotes.
    matches = _FTS_TOKEN_RE.finditer(text)
    tokens = (match[0] for match in islice(matches, max_terms))
    return " AND ".join(f'"{token}"*' if len(token) >= 2 else f'"{token}"' for token in tokens)


def sync_fts_row(conn: sqlite3.Connection, transcript_id: str) -> None:
    # The parent write already owns the transaction's writer lock. Compare the
    # actual indexed projection, so progress-only writes do not tokenize the
    # entire transcript again. Missing/stale rows still take the repair path.
    if conn.execute(
        """
        SELECT 1 FROM transcripts t
        JOIN transcripts_fts f ON f.rowid = t.rowid
        WHERE t.id = ? AND f.id IS t.id AND f.title IS t.title
          AND f.content IS t.content AND f.channel IS t.channel
          AND f.summary IS scriber_summary_text(t.summary, t.summary_format)
        """,
        (transcript_id,),
    ).fetchone():
        return
    # init_database repairs legacy rowid drift before any controller writes.
    # FTS5's id column is UNINDEXED: deleting by that value reads every stored
    # document. The shared rowid permits one indexed parent lookup and one FTS row.
    conn.execute(
        "DELETE FROM transcripts_fts WHERE rowid = (SELECT rowid FROM transcripts WHERE id = ?)",
        (transcript_id,),
    )
    conn.execute(
        """
        INSERT INTO transcripts_fts(rowid, id, title, content, summary, channel)
        SELECT rowid, id, title, content,
               scriber_summary_text(summary, summary_format), channel
        FROM transcripts
        WHERE id = ?
        """,
        (transcript_id,),
    )
