import assert from 'node:assert/strict';
import test from 'node:test';
import { number, percent, playerName, resultsHref, sharpCsv, shortDate, tone } from '../lib/results.js';

test('formats values without inventing numbers', () => {
  assert.equal(percent(null), '—');
  assert.equal(number(null), '—');
  assert.equal(number(9.0), '9');
  assert.equal(number(21.456), '21.46');
  assert.equal(playerName('Miller, Brandon'), 'Brandon Miller');
  assert.equal(shortDate('2026-12-30'), 'Dec 30');
});

test('colours a rate like the Streamlit page', () => {
  assert.deepEqual([tone(0.55), tone(0.51), tone(0.49), tone(null)], ['good', '', 'bad', '']);
});

test('keeps only real filters in the address', () => {
  assert.equal(resultsHref({}), '/results');
  assert.equal(resultsHref({ date: '2026-12-30', player: '', page: 1 }), '/results?date=2026-12-30');
  assert.equal(resultsHref({ result: 'WIN', page: 2, pin: 'abc' }), '/results?result=WIN&page=2&pin=abc');
});

test('writes the Sharp CSV', () => {
  assert.equal(sharpCsv([{ label: 'A "b"', wins: 1, losses: 1 }]), 'Category,Settled,Wins,Losses,Hit rate\n"A ""b""",2,1,1,0.5');
});
