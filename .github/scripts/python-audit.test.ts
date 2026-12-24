import assert from 'node:assert/strict';
import { test } from 'node:test';
import { parsePython } from '#ci/python-audit.ts';
import { InputError } from '#ci/input-error.ts';

const dependency = { name: 'client', version: '1.0', vulns: [] };
const clean = { dependencies: [dependency] };
const affected = {
  dependencies: [
    dependency,
    { ...dependency, name: 'plugin', vulns: [{ id: 'PYSEC-2026-1' }, { id: 'GHSA-test' }] },
  ],
};

test('clean pip-audit results agree with the process exit status', () => {
  assert.deepEqual(parsePython(clean, 0), []);
  assert.throws(() => parsePython(clean, 1), InputError);
});

test('pip-audit findings have no severity score', () => {
  assert.deepEqual(parsePython(affected, 1), [
    { name: 'plugin', severity: 'unknown', id: 'PYSEC-2026-1' },
    { name: 'plugin', severity: 'unknown', id: 'GHSA-test' },
  ]);
  for (const status of [0, 2, Number.NaN]) {
    assert.throws(() => parsePython(affected, status), InputError);
  }
});

test('missing entries and skipped packages invalidate the whole report', () => {
  for (const report of [null, [], {}, { dependencies: [] }, { ...clean, error: 'offline' }]) {
    assert.throws(() => parsePython(report), InputError);
  }
  for (const item of [
    null,
    { ...dependency, name: ' ' },
    { ...dependency, version: '' },
    { ...dependency, skip_reason: 'offline' },
    { ...dependency, vulns: null },
    { ...dependency, vulns: [{ id: ' ' }] },
  ]) {
    assert.throws(() => parsePython({ dependencies: [dependency, item] }), InputError);
  }
});
