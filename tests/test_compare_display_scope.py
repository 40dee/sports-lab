import csv
from contextlib import nullcontext
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd

from model_comparison import MODELS, render


def test_compare_displays_and_exports_only_analytical_and_mc_v1():
    frame = pd.DataFrame([
        dict(ID=str(i), Model=model, Stat='Points' if i < 2 else 'Shadow-only stat',
             Date='2026-12-02' if i < 2 else '2026-12-03', Direction='MORE',
             Probability=.6, Raw=.6, Outcome='Win', Exclusion='')
        for i, model in enumerate(MODELS)
    ])
    st = SimpleNamespace(
        session_state={}, spinner=lambda _: nullcontext(), expander=lambda _: nullcontext(),
        markdown=Mock(), caption=Mock(), selectbox=Mock(return_value='All dates'),
        download_button=Mock(), checkbox=Mock(return_value=True), dataframe=Mock(),
    )
    store = SimpleNamespace(
        forecast_dates=lambda: ['2026-12-02'],
        items_by_keys=lambda *_: {},
    )
    wf = SimpleNamespace(store=store, research_rows=lambda **_: [])
    with patch('model_comparison.collect', return_value=(frame, 0, 0)):
        render(wf, st)

    visible = ' '.join(call.args[0] for component in (st.markdown, st.caption)
                       for call in component.call_args_list)
    assert all(model in visible for model in MODELS[:2])
    assert all(model not in visible for model in MODELS[2:])
    assert 'Shadow-only stat' not in visible
    assert st.selectbox.call_args.args[1] == ['All dates', '2026-12-02']
    exported = list(csv.DictReader(StringIO(st.download_button.call_args.args[1])))
    assert [row['Model'] for row in exported] == list(MODELS[:2])
    assert list(frame.Model) == list(MODELS)
