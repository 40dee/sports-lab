import json
import logging

from sports_api import store


class Response:
    status_code = 200

    def __init__(self, rows):
        self.content = json.dumps({'results': [{'type': 'ok', 'response': {
            'type': 'execute', 'result': {'rows': rows}}}]}).encode()

    def json(self):
        return json.loads(self.content)


def test_record_reads_log_size_before_parsing(monkeypatch, caplog):
    replies = iter([Response([[{'value': '{"v4_rows": []}'}]]),
                    Response([[{'value': 'combo'}, {'value': 'a'}, {'value': '{"size": 2}'}]])])
    monkeypatch.setattr(store.requests, 'post', lambda *args, **kwargs: next(replies))
    reader = store.TursoReader('libsql://example.turso.io', 'token')
    with caplog.at_level(logging.INFO, logger='uvicorn.error'):
        assert reader.get('board', 'board') == {'v4_rows': []}
        assert reader.get_many('combo', ['a']) == {'a': {'size': 2}}
    text = caplog.text
    assert 'store_read_start namespace=board keys=1' in text
    assert 'store_read_received namespace=board keys=1 bytes=' in text
    assert 'store_read_received namespace=combo keys=1 bytes=' in text
