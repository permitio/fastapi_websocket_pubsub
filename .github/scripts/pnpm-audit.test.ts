import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { spawnSync } from 'node:child_process';
import { test } from 'node:test';
import { parseAudit } from '#ci/pnpm-audit.ts';

function report(name: string) {
  return join(import.meta.dirname, 'testdata', 'security-slack', `${name}.json`);
}

const clean = JSON.parse(readFileSync(report('clean'), 'utf8'));
const alert = JSON.parse(readFileSync(report('alert'), 'utf8'));

test('the scheduled scan accepts completed scans with or without advisories', () => {
  assert.deepEqual(parseAudit(clean, 0), []);
  assert.deepEqual(
    parseAudit(alert, 1).map(({ severity }) => severity),
    ['critical', 'low'],
  );
});

test('reject missing, invalid or inconsistent counts and unexpected command results', () => {
  const { metadata } = clean;
  for (const data of [
    null,
    {},
    [],
    { error: { message: 'offline' } },
    { ...clean, metadata: { ...metadata, totalDependencies: 0 } },
    { ...clean, metadata: { ...metadata, vulnerabilities: { high: -1 } } },
    { ...alert, metadata: clean.metadata },
    { ...alert, advisories: { '123': {} } },
    { ...clean, metadata: alert.metadata },
  ]) {
    assert.throws(() => parseAudit(data), /pnpm audit/u);
  }
  assert.throws(() => parseAudit(clean, 1), /exit/u);
  assert.throws(() => parseAudit(alert, 0), /exit/u);
  assert.throws(() => parseAudit(alert, 2), /exit/u);
});

test('the CLI distinguishes findings from scan errors and omits registry responses', () => {
  const command = join(import.meta.dirname, 'pnpm-audit.ts');
  for (const [file, code, expected] of [
    ['alert', '1', 1],
    ['clean', '0', 0],
    ['clean', '1', 2],
    ['missing', '1', 2],
    ['unreadable', '1', 2],
  ] as const) {
    const result = spawnSync(process.execPath, [command, report(file), code], { encoding: 'utf8' });
    assert.equal(result.status, expected, result.stderr);
    assert.doesNotMatch(result.stdout + result.stderr, /planted/u);
  }
});
