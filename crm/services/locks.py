"""
Advisory locks, so two senders can never run at the same time.

The daily cap is the whole reason `run_outreach` exists: `drain_hopper` and
`run_sequences` each apply it on their own, so running them back to back would
spend it twice. But a cap enforced inside one process says nothing about two
processes, and every path that sends is a `SELECT ... LIMIT cap` followed by a
slow loop of API calls. Two runs that overlap both read the same head of the
queue and both email it.

That is not hypothetical. It happened on 2026-08-25: two overlapping drains made
79 send attempts where 40 were intended, and 29 contacts received two emails —
14 the identical letter twice, 15 both sides of the A/B test, which also puts
them in both arms and quietly corrupts the comparison. The unique constraint on
(variant, contact) caught the exact-duplicate half, but only *after*
`_send_variant_outreach` had already handed the message to Resend, so the
constraint protected the table and not the recipient.

A cron that overruns its interval, a manual run alongside the scheduled one, or
someone pressing "Start Sequence" mid-cron all produce the same overlap. Hence a
lock around sending itself rather than around any one entry point.

Postgres session-level advisory locks are used because they need no table, no
migration and no cleanup: the lock belongs to the connection and the database
drops it when the process dies, so a crashed run cannot wedge the queue shut the
way a lock row would. They are also re-entrant within a connection, which is what
lets `run_outreach` hold the lock for a whole run while the `hopper.drain` and
`sequences.run` it calls take the same lock again inside it.

On any other backend this is a no-op that reports success. The only non-Postgres
database here is the SQLite used by the test suite, which is single-process; the
alternative is every test that sends having to care about locking.
"""
import contextlib
import hashlib
import logging

from django.db import connection

logger = logging.getLogger(__name__)

# One name for every path that sends outreach. Sharing it is the point: the cron,
# a manual command and the Start Sequence button must exclude each other, not just
# other copies of themselves.
OUTREACH = 'crm.outreach.send'


def _key(name):
    """
    A stable 64-bit signed integer for `name`, which is what Postgres wants.

    Hashed rather than hand-assigned so a new lock name cannot silently collide
    with an existing one.
    """
    return int.from_bytes(
        hashlib.blake2b(name.encode(), digest_size=8).digest(), 'big', signed=True,
    )


@contextlib.contextmanager
def exclusive(name):
    """
    Hold an advisory lock for the duration of the block.

    Yields True when the lock is held and the caller should proceed, False when
    another process holds it and the caller should do nothing. Never blocks — a
    second sender should skip its turn, not queue up behind the first and then
    send a duplicate batch late.

    @param name: str Lock name; use the module constants.
    @returns: contextmanager[bool]
    """
    if connection.vendor != 'postgresql':
        yield True
        return

    key = _key(name)
    with connection.cursor() as cur:
        cur.execute('SELECT pg_try_advisory_lock(%s)', [key])
        acquired = bool(cur.fetchone()[0])

    if not acquired:
        logger.warning('Lock %s is already held; skipping this run', name)
        yield False
        return

    try:
        yield True
    finally:
        try:
            with connection.cursor() as cur:
                cur.execute('SELECT pg_advisory_unlock(%s)', [key])
        except Exception:
            # Losing the connection releases the lock anyway, so this is worth a
            # log and nothing more — raising here would mask the real error from
            # whatever the caller was doing.
            logger.exception('Failed to release lock %s', name)
