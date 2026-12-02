import pytest
import requests
from grading_v3 import (direction_for, retry_policy, roster_candidate,
                        PermanentGradingError, IdentityReviewRequired)

@pytest.mark.parametrize("raw,expected", [("PASS","PASS"),(" more ","MORE"),("LESS","LESS")])
def test_direction(raw, expected):
    assert direction_for({"direction":raw}) == expected

@pytest.mark.parametrize("raw", [None,"","unknown"])
def test_invalid_direction(raw):
    with pytest.raises(PermanentGradingError) as err:
        direction_for({"direction":raw})
    assert retry_policy(err.value,1)[1] is None

def test_timeout_limit():
    assert [retry_policy(requests.exceptions.Timeout(),i)[1] for i in range(1,6)] == [5,15,30,60,None]

def test_http_retry_after():
    response = requests.Response()
    response.status_code = 429
    response.headers["Retry-After"] = "600"
    assert retry_policy(requests.exceptions.HTTPError(response=response),1)[1] == 10

def test_verified_roster():
    rows = [{"id":"2","team_id":"1","name":"José Smith"}]
    assert roster_candidate("Jose Smith","1",rows,rows) == "2"

def test_wrong_team():
    rows = [{"id":"2","team_id":"2","name":"Jose Smith"}]
    with pytest.raises(IdentityReviewRequired):
        roster_candidate("Jose Smith","1",rows,rows)

def test_ambiguous():
    rows = [{"id":str(i),"team_id":"1","name":"Jose Smith"} for i in (2,3)]
    with pytest.raises(IdentityReviewRequired):
        roster_candidate("Jose Smith","1",rows,rows)
