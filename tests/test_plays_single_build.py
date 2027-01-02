"""Only one Plays build may run at a time: two at once ran the API out of memory."""
from threading import Event, Thread
from time import sleep

import pytest

from sports_api.single_build import MAX_KEPT, SingleBuild


def test_waiting_requests_share_one_build_and_later_ones_rebuild():
    builds, started, release, results = [], Event(), Event(), []
    single = SingleBuild()

    def build():
        builds.append(1)
        started.set()
        release.wait(5)
        return len(builds)

    threads = [Thread(target=lambda: results.append(single.run('a', build))) for _ in range(3)]
    threads[0].start()
    assert started.wait(5)
    for thread in threads[1:]:
        thread.start()
    sleep(.2)
    release.set()
    for thread in threads:
        thread.join(5)
    assert builds == [1]
    assert sorted(results) == [(1, False), (1, True), (1, True)]
    assert single.run('a', build) == (2, False)


def test_different_views_never_build_together():
    running, peak = [], []
    single = SingleBuild()

    def build():
        running.append(1)
        peak.append(len(running))
        sleep(.05)
        running.pop()

    threads = [Thread(target=single.run, args=(key, build)) for key in range(MAX_KEPT + 3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert max(peak) == 1
    assert len(single.finished) == MAX_KEPT


def test_a_failed_build_is_not_shared():
    single = SingleBuild()
    with pytest.raises(RuntimeError):
        single.run('a', lambda: (_ for _ in ()).throw(RuntimeError()))
    assert single.run('a', lambda: 'ok') == ('ok', False)


def test_overlapping_plays_requests_build_once(monkeypatch):
    pytest.importorskip('fastapi')
    pytest.importorskip('httpx')
    from fastapi.testclient import TestClient

    import sports_api.main as api_main

    class Store:
        def versions(self, *namespaces):
            return (1,)

    builds, started, release, responses = [], Event(), Event(), []

    def build(*_):
        builds.append(1)
        started.set()
        release.wait(5)
        return {'board': {'day': '2026-12-31'}, 'cards': []}

    monkeypatch.setenv('API_SECRET', 'current')
    monkeypatch.setattr(api_main, 'build_plays', build)
    monkeypatch.setattr(api_main, 'load_status', lambda *_: {
        'import_complete': True, 'preparation_complete': True, 'snap': 'one'})
    client = TestClient(api_main.create_app(Store()), headers={'Authorization': 'Bearer current'})
    threads = [Thread(target=lambda: responses.append(client.get('/v1/plays'))) for _ in range(2)]
    threads[0].start()
    assert started.wait(5)
    threads[1].start()
    sleep(.5)
    release.set()
    for thread in threads:
        thread.join(10)
    assert builds == [1]
    assert [response.status_code for response in responses] == [200, 200]
    assert responses[0].json()['data'] == responses[1].json()['data']
