import assert from 'node:assert/strict';
import { test } from 'node:test';
import { apiError, failureView } from '../lib/errors.js';

const body = (code) => ({ error: { code } });

test('results_busy keeps Retry-After', () => {
  const view = failureView(apiError(503, body('results_busy'), '7'));
  assert.deepEqual(view, { message: 'Results is busy.', wait: 7 });
});

test('missing or invalid Retry-After falls back to 5 seconds', () => {
  for (const header of [null, '', 'soon', '-1', '1.5']) {
    assert.equal(apiError(503, body('results_busy'), header).retryAfter, 5);
  }
});

test('504 timeout allows an immediate retry', () => {
  assert.deepEqual(failureView(apiError(504, body('timeout'), null)),
    { message: 'Results timed out.', wait: 0 });
});

test('other errors keep their existing messages', () => {
  assert.match(failureView(apiError(503, body('no_snapshot'), null)).message, /Waiting for today/);
  assert.match(failureView(apiError(500, null, null)).message, /couldn’t load/);
  assert.match(failureView(apiError(503, body('upstream_unavailable'), null)).message, /couldn’t load/);
});

test('plays_preparing explains the wait and keeps Retry-After', () => {
  const view = failureView(apiError(503, body('plays_preparing'), '20'));
  assert.equal(view.message, 'Preparing Plays. This takes about a minute.');
  assert.equal(view.wait, 20);
});
