import pytest
import pandas as pd
from model_comparison import MODELS, entry, summarize

ROW={"ID":"f","Stat":"Points","Start (UTC)":"2026-12-03T01:00:00Z","Line":10,"Pick":"MORE"}
CREATED="2026-12-03T00:00:00Z"
CASES=[
 ("FINAL","WIN","Win","",11),
 ("FINAL","LOSS","Loss","",9),
 ("FINAL","TIE","Excluded","Tie",10),
 ("DNP","DNP","Excluded","DNP",None),
 ("FINAL","DNP","Excluded","DNP",None),
 ("EXCLUDED","EXCLUDED_INSUFFICIENT_EVIDENCE","Excluded","Insufficient evidence",None),
 ("EXCLUDED","PASS","Excluded","Other",None),
 ("PENDING","PENDING","Pending","",None),
 ("IDENTITY_REVIEW","PENDING_IDENTITY_REVIEW","Pending","",None),
]
@pytest.mark.parametrize("model",MODELS)
def test_terminal_reconciliation(model):
    records=[]
    for status,outcome,expected,reason,actual in CASES:
        grade=dict(status=status,outcome=outcome,actual=actual,graded_at="2026-12-03T04:00:00Z")
        record=entry(ROW,model,"MORE",.6,.6,CREATED,grade)
        assert (record["Outcome"],record["Exclusion"])==(expected,reason)
        records.append(record)
    records.append(entry(ROW,model,"MORE",.6,.6,CREATED,None))
    m=summarize(pd.DataFrame(records))
    assert (m["Wins"],m["Losses"],m["Pending"],m["Excluded"])==(1,1,3,5)
    assert (m["Tie"],m["DNP"],m["Insufficient evidence"],m["Other"])==(1,2,1,1)
    assert m["Settled"]==2 and m["Accuracy"]==.5
    assert m["Brier"]==pytest.approx(.26)
@pytest.mark.parametrize("model",MODELS)
def test_invalid_settlement(model):
    with pytest.raises(ValueError):
        entry(ROW,model,"MORE",.6,.6,CREATED,dict(status="FINAL",outcome="WIN",actual=10,graded_at="2026-12-03T04:00:00Z"))
