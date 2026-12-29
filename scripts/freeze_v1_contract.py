"""Regenerate the v1.3 schemas and goldens from the shared data builders."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

from core.board_payload import build_plays
from core.combo_payload import build_combos
from sports_api.combo_research import build_combo_research
from sports_api.main import json_safe
from sports_api.results import build_results


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'tests' / 'fixtures' / 'phase2'
SCHEMAS = ROOT / 'sports_api' / 'schemas'
REFERENCE = datetime(2026, 12, 19, 23, tzinfo=timezone.utc)
PARAMS = {'stat': (), 'dir': 'All', 'line_type': 'Standard', 'view': 'model',
          'group_alt': False, 'q': '', 'sharp': ('All',)}


class FrozenStore:
    def __init__(self):
        self.records = json.loads((FIXTURES / 'records.json').read_text())

    def get(self, namespace, key):
        return self.records.get(namespace, {}).get(key)

    def items(self, namespace):
        return list(self.records.get(namespace, {}).items())

    def versions(self, *namespaces):
        return tuple((namespace, key, json.dumps(value, sort_keys=True))
                     for namespace in namespaces for key, value in sorted(self.items(namespace)))


def build_goldens():
    store = FrozenStore()
    plays = build_plays(store, REFERENCE, PARAMS)
    combos = build_combos(store, REFERENCE, ('suggestions', 'goblin', 'played', 'hit_rates_by_size'))
    return json_safe({
        'plays.board': plays['board'],
        'plays.card': plays['cards'],
        'combos.suggestions': combos['suggestions'],
        'combos.goblin': combos['goblin'],
        'combos.played': combos['played'],
        'combos.leg': [leg for key in ('suggestions', 'goblin', 'played')
                       for combo in combos[key] for leg in combo['legs']],
        'combos.research': build_combo_research(store, ('summary', 'frozen', 'suggestions')),
        'results.row': build_results(store, 'log', {})['rows'],
        'results.chart': build_results(store, 'chart', {'fmt': 'col'}),
        'results.summary': build_results(store, 'summary', {}),
    })


def describe(values):
    groups = {}
    for value in values:
        groups.setdefault(type(value), []).append(value)
    if len(groups) > 1:
        return {'anyOf': [describe(group) for group in groups.values()]}
    kind, group = next(iter(groups.items()))
    if kind is dict:
        fields = sorted({key for item in group for key in item})
        return {
            'type': 'object',
            'properties': {key: describe([item[key] for item in group if key in item]) for key in fields},
            'required': [key for key in fields if all(key in item for item in group)],
        }
    if kind is list:
        items = [item for row in group for item in row]
        return {'type': 'array', 'items': describe(items) if items else {}}
    return {'type': {str: 'string', float: 'number', int: 'number', bool: 'boolean',
                     type(None): 'null'}[kind]}


def schema_for(name, value):
    shape = describe(value if isinstance(value, list) else [value])
    # Saved historical records may omit optional evidence or carry explicit nulls.
    def relax(node):
        for field, child in node.get('properties', {}).items():
            if field in ('card', 'result', 'sharp_info', 'coverage', 'entry', 'grade', 'settlement',
                         'Market', 'Analytical forecast', 'Forecast model', 'Available sides'):
                node['properties'][field] = {'type': ['array', 'object', 'string', 'null']}
            elif field in ('forecast_id', 'portrait', 'projection', 'probability', 'brier',
                           'hit_rate', 'All-hit rate', 'Actual', 'Projection',
                           'Estimated hit probability', 'Raw hit probability', 'Grade status',
                           'created_at', 'needs_verification'):
                if child != {'type': 'null'}:
                    node['properties'][field] = {'anyOf': [child, {'type': 'null'}]}
                else:
                    node['properties'][field] = {'type': ['string', 'number', 'null']}
            else:
                relax(child)
        if 'items' in node:
            relax(node['items'])
        for child in node.get('anyOf', []):
            relax(child)

    relax(shape)
    if name == 'plays.card':
        shape['required'].remove('result')  # Optional list section.
    if name == 'combos.research':
        shape['properties']['cohort'] = {'type': 'array', 'items': {'type': 'object'}}
        shape.pop('required')  # Sections are independently selectable.
    if name == 'results.chart':
        shape['properties']['cols'] = {'const': value['cols']}
        shape['properties']['rows'] = {'type': 'array', 'maxItems': 18, 'items': {
            'type': 'array', 'minItems': 5, 'maxItems': 5,
            'prefixItems': [{'type': 'string'}, {'enum': ['Line', 'Projection', 'Actual']},
                            {'type': 'number'}, {'type': 'string'}, {'enum': ['MORE', 'LESS']}],
        }}
    return {'$schema': 'https://json-schema.org/draft/2020-12/schema', 'title': name, **shape}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    goldens = build_goldens()
    artifacts = [(FIXTURES / 'goldens.json', goldens)]
    stable_combo_schemas = {'combos.suggestions', 'combos.goblin', 'combos.leg'}
    for name, value in goldens.items():
        path = SCHEMAS / f'{name}.schema.json'
        if name in stable_combo_schemas and path.exists():
            # An empty slate changes the examples without narrowing the v1.3 contract.
            from jsonschema import Draft202012Validator

            validator = Draft202012Validator(json.loads(path.read_text()))
            for record in value:
                validator.validate(record)
        else:
            artifacts.append((path, schema_for(name, value)))
    for path, payload in artifacts:
        contents = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + '\n'
        if args.check:
            if path.read_text() != contents:
                raise SystemExit(f'Frozen output drifted: {path.relative_to(ROOT)}')
        else:
            path.write_text(contents)


if __name__ == '__main__':
    main()
