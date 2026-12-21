import assert from 'node:assert/strict';
import { test } from 'node:test';
import { InputError } from '#ci/slack.ts';
import { parseTrivy } from '#ci/trivy-report.ts';

const python = { Target: 'uv.lock', Type: 'uv', Packages: [{ Name: 'fastapi' }] };
const consumers = ['lowest-direct', 'highest'].map((resolution) => ({
  ...python,
  Type: 'pip',
  Target: `${resolution}/requirements.txt`,
}));
const tools = {
  Target: '.github/scripts/pnpm-lock.yaml',
  Type: 'pnpm',
  Packages: [{ Name: 'typescript' }],
};
const finding = { PkgName: 'example', VulnerabilityID: 'CVE-2026-1111', Severity: 'MEDIUM' };

test('Trivy reports the lockfile severity even without an available fix', () => {
  assert.deepEqual(
    parseTrivy({
      SchemaVersion: 2,
      Results: [...consumers, tools, { ...python, Vulnerabilities: [finding] }],
    }),
    [{ name: 'example', severity: 'moderate', id: 'CVE-2026-1111' }],
  );
});

test('partial and unreadable reports cannot count as clean', () => {
  assert.throws(() => parseTrivy({ SchemaVersion: 2, Results: [python, tools] }), InputError);
  for (const results of [
    null,
    [python],
    [tools, tools],
    [tools, null],
    [tools, { ...python, Packages: [] }],
    [tools, { ...python, Vulnerabilities: 'invalid' }],
    [tools, { ...python, Vulnerabilities: [{ ...finding, Severity: 'urgent' }] }],
    [tools, { ...python, Vulnerabilities: [{ ...finding, VulnerabilityID: ' ' }] }],
  ]) {
    assert.throws(
      () => parseTrivy({ SchemaVersion: 2, Results: results && [...consumers, ...results] }),
      InputError,
    );
  }
});
