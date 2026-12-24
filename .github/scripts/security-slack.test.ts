import assert from 'node:assert/strict';
import { join } from 'node:path';
import { test } from 'node:test';
import { buildWeeklyMessage, main, SECRET_NAME } from '#ci/security-slack.ts';
import { posted, recordingIo, RUNNER_ENV, WEBHOOK } from '#ci/slack-testing.ts';
import { runContext, validatePayload } from '#ci/slack.ts';

const fixtures = join(import.meta.dirname, 'testdata', 'security-slack');
const env = {
  ...RUNNER_ENV,
  [SECRET_NAME]: WEBHOOK,
  GITHUB_EVENT_NAME: 'schedule',
  PYTHON_FILE: join(fixtures, 'python-clean.json'),
  PYTHON_RESULT: 'success',
  TRIVY_FILE: join(fixtures, 'trivy-clean.json'),
  TRIVY_RESULT: 'success',
  TRIVY_DOWNLOAD: 'success',
  PYTHON_DOWNLOAD: 'success',
  AUDIT_FILE: join(fixtures, 'clean.json'),
  AUDIT_RESULT: 'success',
  AUDIT_DOWNLOAD: 'success',
  GITLEAKS_RESULT: 'success',
  GITLEAKS_FINDINGS: '0',
  DEPENDABOT_OPEN: '3',
  DEPENDABOT_OLDEST_DAYS: '8',
};

async function weekly(changes: Record<string, string>) {
  const { io, recorded } = recordingIo({ ...env, ...changes });
  assert.equal(await main(io), 0);
  assert.deepEqual(
    recorded.calls.map((call) => call.url),
    [WEBHOOK],
  );
  const [message] = posted(recorded);
  assert.ok(message);
  assert.deepEqual(validatePayload(message), message);
  assert.ok(message.text.includes(env.GITHUB_REPOSITORY));
  assert.match(JSON.stringify(message.blocks), /actions\/runs\/42/u);
  return message;
}

test('even an old queue alone stays quiet', async () => {
  const { io, recorded } = recordingIo(env);
  assert.equal(await main(io), 0);
  assert.equal(recorded.calls.length, 0);
});

test('sort advisories worst first and flag an old queue', async () => {
  const message = await weekly({ AUDIT_FILE: join(fixtures, 'alert.json') });
  assert.match(message.text, /Security alert/u);
  assert.match(message.text, /Weekly scan found issues in/u);
  const blocks = JSON.stringify(message.blocks);
  assert.match(blocks, /CRITICAL demo-plugin.*LOW demo-library/u);
  assert.match(blocks, /:warning: 3 open. Oldest is 8 days old/u);
});

test('moderate advisories and Gitleaks findings are notices', async () => {
  const message = await weekly({
    AUDIT_FILE: join(fixtures, 'notice.json'),
    GITLEAKS_FINDINGS: '2',
    DEPENDABOT_OPEN: '0',
    DEPENDABOT_OLDEST_DAYS: '',
  });
  assert.match(message.text, /Security notice/u);
  assert.match(message.text, /Weekly scan found issues in/u);
  const blocks = JSON.stringify(message.blocks);
  assert.match(blocks, /MEDIUM demo-library/u);
  assert.match(blocks, /2 findings to review/u);
  assert.match(blocks, /No open pull requests/u);
  assert.match((await weekly({ GITLEAKS_FINDINGS: '1' })).text, /Security notice/u);
});

for (const [name, changes, expected] of [
  ['pip-audit audit failed', { PYTHON_RESULT: 'failure' }, 'Audit failed'],
  ['pip-audit download failed', { PYTHON_DOWNLOAD: 'failure' }, 'Report download failed'],
  ['pip-audit report missing', { PYTHON_FILE: join(fixtures, 'absent') }, 'Report missing'],
  ['unexpected pip-audit data', { PYTHON_FILE: join(fixtures, 'clean.json') }, 'Report unreadable'],
  ['Trivy failed', { TRIVY_RESULT: 'failure' }, 'Audit failed'],
  ['Trivy download failed', { TRIVY_DOWNLOAD: 'failure' }, 'Report download failed'],
  ['unexpected Trivy data', { TRIVY_FILE: join(fixtures, 'clean.json') }, 'Report unreadable'],
  ['audit failed', { AUDIT_RESULT: 'failure' }, 'Audit failed'],
  ['download failed', { AUDIT_DOWNLOAD: 'failure' }, 'Report download failed'],
  ['report missing', { AUDIT_FILE: join(fixtures, 'absent') }, 'Report missing'],
  ['invalid report', { AUDIT_FILE: join(fixtures, 'unreadable.json') }, 'Report unreadable'],
  ['no scan', { GITLEAKS_RESULT: 'skipped' }, 'Scan or upload did not run'],
  ['cancelled', { GITLEAKS_RESULT: 'cancelled' }, 'Scan or upload was cancelled'],
  ['missing output', { GITLEAKS_FINDINGS: '' }, 'Missing result'],
  ['no queue', { DEPENDABOT_OPEN: '' }, 'Queue unavailable'],
  ['no age', { DEPENDABOT_OLDEST_DAYS: '' }, 'Queue unavailable'],
] as const) {
  test(`${name} raises an alert`, async () => {
    const message = await weekly(changes);
    assert.match(message.text, /Security alert/u);
    assert.match(message.text, /Weekly scan incomplete for/u);
    assert.ok(JSON.stringify(message.blocks).includes(`:x: ${expected}`));
    assert.doesNotMatch(JSON.stringify(message), /planted/u);
  });
}

test('if nothing ran the alert links to the failed run', async () => {
  const message = await weekly({
    AUDIT_FILE: join(fixtures, 'absent'),
    PYTHON_RESULT: 'cancelled',
    TRIVY_RESULT: 'cancelled',
    TRIVY_FILE: join(fixtures, 'absent'),
    PYTHON_FILE: join(fixtures, 'absent'),
    AUDIT_RESULT: 'cancelled',
    GITLEAKS_RESULT: 'cancelled',
    GITLEAKS_FINDINGS: '',
  });
  assert.match(message.text, /Weekly scan failed/u);
  assert.match(JSON.stringify(message.blocks), /produced no scan results/u);
});

test('high advisories are escaped and the message lists at most ten', () => {
  const message = buildWeeklyMessage({
    context: runContext(env),
    trivy: { result: 'success', download: 'success', report: { state: 'read', findings: [] } },
    python: { result: 'success', download: 'success', report: { state: 'read', findings: [] } },
    audit: {
      result: 'success',
      download: 'success',
      report: {
        state: 'read',
        findings: Array.from({ length: 50 }, () => ({
          name: '<!channel> @here *bold*',
          severity: 'high',
          id: 'GHSA-test',
        })),
      },
    },
    gitleaks: { result: 'success', findings: 0 },
    dependabot: { open: 1, oldestDays: 7 },
  });
  assert.ok(message);
  assert.deepEqual(validatePayload(message), message);
  assert.match(message.text, /Security alert/u);
  const blocks = JSON.stringify(message.blocks);
  assert.doesNotMatch(blocks, /<!channel>|@here|\*bold\*/u);
  assert.match(blocks, /&lt;!channel&gt;/u);
  assert.match(blocks, /40 more/u);
  assert.match(blocks, /:inbox_tray:/u);
});

test('invalid job inputs fail closed and refused posts fail the step', async () => {
  for (const key of [
    'AUDIT_FILE',
    'PYTHON_FILE',
    'PYTHON_RESULT',
    'PYTHON_DOWNLOAD',
    'TRIVY_RESULT',
    'TRIVY_DOWNLOAD',
    'TRIVY_FILE',
    'AUDIT_DOWNLOAD',
    'AUDIT_RESULT',
    'GITLEAKS_RESULT',
  ]) {
    const broken = recordingIo({ ...env, [key]: '' });
    assert.equal(await main(broken.io), 2);
    assert.equal(broken.recorded.calls.length, 0);
  }
  const { io, recorded } = recordingIo({ ...env, GITLEAKS_FINDINGS: '1' }, [
    new Response('invalid_payload', { status: 400 }),
  ]);
  assert.equal(await main(io), 1);
  assert.ok(!recorded.lines.join('').includes(WEBHOOK));
});

test('both registries contribute to the same ordered advisory list', async () => {
  const message = await weekly({
    PYTHON_FILE: join(fixtures, 'python-alert.json'),
    AUDIT_FILE: join(fixtures, 'alert.json'),
  });
  assert.match(message.text, /Security alert/u);
  assert.match(
    JSON.stringify(message.blocks),
    /CRITICAL demo-plugin.*LOW demo-library.*UNKNOWN example-client/u,
  );
});

test('a high Trivy finding raises an alert, an unscored pip-audit finding a notice', async () => {
  const trivy = await weekly({ TRIVY_FILE: join(fixtures, 'trivy-alert.json') });
  assert.match(trivy.text, /Security alert/u);
  assert.match(JSON.stringify(trivy.blocks), /HIGH example-client/u);
  const python = await weekly({ PYTHON_FILE: join(fixtures, 'python-alert.json') });
  assert.match(python.text, /Security notice/u);
  assert.match(JSON.stringify(python.blocks), /UNKNOWN example-client/u);
});
