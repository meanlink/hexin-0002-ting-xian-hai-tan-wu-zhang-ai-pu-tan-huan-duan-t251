"""Segment topology, trial evidence and signed orders as typed relational rows."""

from datetime import datetime, timezone
from secrets import token_hex

from fastapi import HTTPException

EPOCH_KEY = 'evidence_epoch'


def utc_now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def new_code(prefix):
    return f'{prefix}-{token_hex(7).upper()}'


def locked_row(db, table, code):
    if table not in {'mat_orders', 'roll_trials'}:
        raise ValueError(table)
    row = db.one(f'SELECT * FROM {table} WHERE code = %s FOR UPDATE', (code,))
    if row is None:
        raise HTTPException(404, '找不到这条记录。')
    return row


def segment_map(db, lock=False):
    suffix = ' FOR UPDATE' if lock else ''
    rows = db.all(f'SELECT * FROM mat_segments ORDER BY code{suffix}')
    return {row['code']: row for row in rows}


def lock_evidence(db):
    """Serialise evidence changes (signing, retraction, recomputation).

    Everything that reads or rewrites trial evidence takes this single row
    first, so a withdrawal and a signing submitted together are decided by
    whichever transaction commits first, and a calculation can never finish
    against a sample set that a concurrent withdrawal has already replaced.
    """
    row = db.one('SELECT meta_value FROM sandmat_meta WHERE meta_key = %s FOR UPDATE',
                 (EPOCH_KEY,))
    if row is None:
        db.execute("INSERT INTO sandmat_meta (meta_key, meta_value) VALUES (%s, '0')", (EPOCH_KEY,))
        return 0
    return int(row['meta_value'])


def read_epoch(db):
    row = db.one('SELECT meta_value FROM sandmat_meta WHERE meta_key = %s', (EPOCH_KEY,))
    return int(row['meta_value']) if row else 0


def bump_epoch(db):
    epoch = read_epoch(db) + 1
    db.execute('UPDATE sandmat_meta SET meta_value = %s WHERE meta_key = %s',
               (str(epoch), EPOCH_KEY))
    return epoch
