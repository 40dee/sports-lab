"""Read-only research history using the shared combo report functions."""

import pandas as pd

from core.combos import combo_pattern_rows, combo_research_summary, combo_results_rows


RESEARCH_SECTIONS = ('summary', 'frozen', 'suggestions', 'cohort')
RESEARCH_NAMESPACES = ('combo', 'combo_grade', 'combo_cohort', 'grade')


def build_combo_research(store, sections):
    # Keep each namespace fixed throughout this build. The API checks for
    # concurrent changes before deciding whether it can cache the response.
    class Snapshot:
        def __init__(self):
            self.data = {}

        def items(self, namespace):
            if namespace not in self.data:
                self.data[namespace] = dict(store.items(namespace))
                if namespace == 'combo':
                    self.data[namespace].pop('dashboard:goblin-suggestions', None)
            return self.data[namespace].items()

    snapshot = Snapshot()
    response = {}
    if {'summary', 'cohort', 'frozen'}.intersection(sections):
        cohort = combo_results_rows(snapshot)
    combos = dict(snapshot.items('combo')) if {'frozen', 'suggestions'}.intersection(sections) else {}
    grades = dict(snapshot.items('combo_grade')) if combos else {}

    def entry(combo_id):
        return {'combo_id': combo_id, 'combo': combos[combo_id], 'grade': grades.get(combo_id)}

    if 'summary' in sections:
        summary, chart = combo_research_summary(pd.DataFrame(cohort))
        response['summary'] = {
            'by_size_and_policy': summary,
            'chart': chart.to_dict('records') if chart is not None else [],
            'patterns': combo_pattern_rows(snapshot, cohort) if cohort else [],
        }
    if 'cohort' in sections:
        response['cohort'] = cohort
    if 'frozen' in sections:
        frozen = pd.DataFrame(cohort).sort_values('Day', ascending=False).head(100) if cohort else pd.DataFrame()
        response['frozen'] = [dict(entry(row['Combo ID']), cohort=row) for row in frozen.to_dict('records')]
    if 'suggestions' in sections:
        recent = sorted(combos, key=lambda key: (combos[key].get('created_at', ''), key),
                        reverse=True)[:100]
        response['suggestions'] = [entry(key) for key in recent]
    return response
