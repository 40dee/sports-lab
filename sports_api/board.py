"""Parameters and publication gate for the Plays and Combos views."""

from core.board_payload import CARD_FIELDS
from sports_api.meta import FILTERS, STAT_LABELS, status_keys, worker_status


COMBO_SECTIONS = ('suggestions', 'goblin', 'played', 'hit_rates', 'hit_rates_by_size')
COMBO_FIELDS = {
    'id', 'combo_id', 'day', 'size', 'created_at', 'policy', 'legs', 'kind', 'outcome',
    'rules_version', 'selection_revision', 'ranking_model', 'ranking_score',
    'ready', 'review_note', 'injuries', 'entry', 'grade', 'settlement', 'quote_mode',
}


def read_params(query, allowed, bad_param):
    result = {}
    for key, value in query.multi_items():
        if key not in allowed or key in result or not value:
            raise bad_param(key)
        result[key] = value
    return result


def values(params, name, allowed, bad_param):
    raw = params.get(name)
    if raw is None:
        return ()
    entries = raw.split(',')
    if any(entry not in allowed for entry in entries):
        raise bad_param(name)
    return tuple(sorted(set(entries)))


def plays_params(query, bad_param, positive_int):
    params = read_params(query, ('view', 'stat', 'line_type', 'dir', 'q', 'group_alt',
                                 'sharp', 'include', 'cols', 'limit', 'cursor'), bad_param)
    view = params.get('view', 'model')
    tier = params.get('line_type', 'Standard')
    direction = params.get('dir', 'All')
    group = params.get('group_alt', 'false')
    for name, value, allowed in (
        ('view', view, FILTERS['views']), ('line_type', tier, FILTERS['line_types']),
        ('dir', direction, ['All', *FILTERS['directions']]), ('group_alt', group, ('true', 'false')),
    ):
        if value not in allowed:
            raise bad_param(name)
    filters = {'view': view, 'line_type': tier, 'dir': direction, 'group_alt': group == 'true',
               'stat': values(params, 'stat', STAT_LABELS, bad_param),
               'sharp': values(params, 'sharp', FILTERS['sharp'], bad_param) or ('All',),
               'q': params.get('q', '').strip().lower()}
    if 'All' in filters['sharp']:
        filters['sharp'] = ('All',)
    include = values(params, 'include', ('result', 'sharp_info'), bad_param)
    columns = values(params, 'cols', CARD_FIELDS, bad_param)
    limit = positive_int(params.get('limit', '1000'), 'limit', 1000)
    cursor = params.get('cursor')
    return filters, include, columns, limit, cursor


def combo_params(query, bad_param):
    params = read_params(query, ('include', 'cols'), bad_param)
    sections = set(values(params, 'include', COMBO_SECTIONS, bad_param))
    if not sections or sections <= {'hit_rates', 'hit_rates_by_size'}:
        sections.update(COMBO_SECTIONS[:3])
    return tuple(name for name in COMBO_SECTIONS if name in sections), values(params, 'cols', COMBO_FIELDS, bad_param)


def load_status(store, day, digest):
    keys = status_keys(day)
    reader = getattr(store, 'records', None)
    records = reader(keys) if callable(reader) else {item: store.get(*item) for item in keys}
    return worker_status(records, day, digest)


class ReadSnapshot:
    """Memoized reads within a build, scoped to the request."""

    def __init__(self, store):
        self.store = store
        self.by_namespace = {}
        self.by_key = {}
        self.cards = None

    def __getattr__(self, name):
        return getattr(self.store, name)

    def get(self, namespace, key):
        if namespace in self.by_namespace:
            return self.by_namespace[namespace].get(key)
        record = (namespace, key)
        if record not in self.by_key:
            self.by_key[record] = self.store.get(namespace, key)
        return self.by_key[record]

    def prizepicks_board_cards(self):
        if self.cards is None:
            reader = getattr(self.store, 'prizepicks_board_cards', None)
            self.cards = (reader() if callable(reader)
                          else (self.get('board', 'board') or {}).get('v4_rows') or [])
        return self.cards

    def items(self, namespace):
        if namespace not in self.by_namespace:
            self.by_namespace[namespace] = dict(self.store.items(namespace))
        return list(self.by_namespace[namespace].items())
