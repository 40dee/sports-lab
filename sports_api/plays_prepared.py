"""Keep the default Plays view ready in memory so a page load does not wait for a build.

Nothing is written to the database and nothing runs on a timer: a build starts when
the service starts and when a request finds the copy missing or getting old.
"""

import logging
from datetime import datetime, timezone
from threading import Lock, Thread
from time import monotonic

from core.forecast_rows import identity
from core.play_evidence import today_pregame
from core.slate import slate_day

LOG = logging.getLogger('uvicorn.error')
FRESH_SECONDS = 120
MAX_AGE_SECONDS = 600


class Preparing(Exception):
    pass


class NotBuilt(Exception):
    """The build could only offer an older fallback copy."""


def in_background(work):
    Thread(target=work, name='plays-prepare', daemon=True).start()


def without_started(payload, unverified, reference):
    """Drop games that have tipped off since the copy was built."""
    cards, dropped = [], 0
    for card in payload['cards']:
        if today_pregame(card['card'].get('Start (UTC)'), reference):
            cards.append(card)
        else:
            dropped += identity(card['card']) in unverified
    if len(cards) == len(payload['cards']):
        return payload
    board = dict(payload['board'])
    if board.get('needs_verification') is not None:
        board['needs_verification'] -= dropped
    return {'board': board, 'cards': cards}


class PreparedPlays:
    def __init__(self, build, *, spawn=in_background, clock=monotonic):
        """`build()` returns (payload, ready, stale, settling, unverified)."""
        self.build = build
        self.spawn = spawn
        self.clock = clock
        self.lock = Lock()
        self.copy = None
        self.error = None
        self.running = False

    def refresh(self):
        with self.lock:
            if self.running:
                return
            self.running = True
        self.spawn(self._build)

    def _build(self):
        started = self.clock()
        try:
            payload, ready, stale, settling, unverified = self.build()
            if stale:
                raise NotBuilt
            with self.lock:
                # Age counts from the start of the build, when the data was read.
                self.copy = (started, payload, ready, settling, unverified)
                self.error = None
            LOG.info('plays_prepared duration_s=%.1f cards=%d', self.clock() - started, len(payload['cards']))
        except Exception as error:
            LOG.warning('plays_prepare_failed %s', type(error).__name__, exc_info=True)
            with self.lock:
                self.error = error
        finally:
            with self.lock:
                self.running = False

    def get(self, reference=None):
        """Return (payload, ready, stale, settling), or raise while no usable copy exists."""
        reference = reference or datetime.now(timezone.utc)
        with self.lock:
            copy, error = self.copy, self.error
        if copy:
            built, payload, ready, settling, unverified = copy
            age = self.clock() - built
            if age <= MAX_AGE_SECONDS and payload['board']['day'] == slate_day(reference):
                if age > FRESH_SECONDS:
                    self.refresh()
                return (without_started(payload, unverified, reference), ready,
                        age > FRESH_SECONDS, settling)
        with self.lock:
            self.error = None
        self.refresh()
        if error is None or isinstance(error, NotBuilt):
            raise Preparing
        raise error
