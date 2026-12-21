import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test, type TestContext } from 'node:test';

function tools(context: TestContext, stubs: Record<string, string>) {
  const dir = mkdtempSync(join(tmpdir(), 'weekly-scan-'));
  context.after(() => rmSync(dir, { recursive: true }));
  for (const [name, body] of Object.entries(stubs)) {
    writeFileSync(join(dir, name), `#!/usr/bin/env bash\nset -euo pipefail\n${body}\n`, {
      mode: 0o700,
    });
  }
  return (script: string) => {
    const output = join(dir, 'output');
    const result = spawnSync('bash', [join(import.meta.dirname, script)], {
      encoding: 'utf8',
      env: {
        GITHUB_REPOSITORY: 'example/pubsub',
        PATH: `${dir}:${process.env['PATH']}`,
        RUNNER_TEMP: dir,
        GITHUB_OUTPUT: output,
      },
    });
    return {
      status: result.status,
      output: existsSync(output) ? readFileSync(output, 'utf8') : '',
      log: result.stdout + result.stderr,
    };
  };
}

const log = '2 commits scanned.';
const clean = '{"runs":[{"results":[]}]}';
for (const [name, shallow, message, sarif, code] of [
  ['shallow checkout', true, log, clean, 0],
  ['no commits', false, '0 commits scanned.', clean, 0],
  ['upstream error', false, `${log} stderr is not empty`, clean, 0],
  ['invalid JSON', false, log, '{', 0],
  ['missing result', false, log, '{"runs":[{}]}', 0],
  ['empty report', false, log, '{"runs":[]}', 0],
  ['scanner failure', false, log, clean, 1],
] as const) {
  test(`history scan treats ${name} as an incomplete scan`, (context) => {
    const run = tools(context, {
      git: `echo ${shallow}`,
      gitleaks: `echo '${message}'; echo '${sarif}' > "$RUNNER_TEMP/gitleaks.sarif"; exit ${code}`,
    });
    const result = run('scan-history.sh');
    assert.equal(result.status, 2, result.log);
    assert.equal(result.output, '');
  });
}

for (const count of [0, 2]) {
  test(`history scan reports ${count} findings without printing the report`, (context) => {
    const results = Array.from({ length: count }, () => ({ message: 'private finding' }));
    const sarif = JSON.stringify({ runs: [{ results }] });
    const run = tools(context, {
      git: 'echo false',
      gitleaks: `echo '${log}'; echo '${sarif}' > "$RUNNER_TEMP/gitleaks.sarif"`,
    });
    const result = run('scan-history.sh');
    assert.equal(result.status, 0, result.log);
    assert.equal(result.output, `findings=${count}\n`);
    assert.doesNotMatch(result.log, /private finding/u);
  });
}

test('Dependabot reports the oldest open pull request in days', (context) => {
  const run = tools(context, {
    date: 'echo 864000',
    gh: `echo '[{"createdAt":"1970-01-06T00:00:00Z"},{"createdAt":"1970-01-02T00:00:00Z"}]'`,
  });
  const result = run('dependabot-queue.sh');
  assert.equal(result.status, 0, result.log);
  assert.match(result.output, /open<<[^\n]+\n2\n/u);
  assert.match(result.output, /oldest_days<<[^\n]+\n9\n/u);
});

test('an empty Dependabot queue has no oldest date', (context) => {
  const result = tools(context, { gh: "echo '[]'" })('dependabot-queue.sh');
  assert.equal(result.status, 0, result.log);
  assert.match(result.output, /open<<[^\n]+\n0\n/u);
  assert.match(result.output, /oldest_days<<[^\n]+\n\n/u);
});

for (const command of ['exit 1', "echo '{}'", "echo '[{}]'"]) {
  test(`an unavailable queue leaves counts unset when gh runs ${command}`, (context) => {
    const result = tools(context, { gh: command })('dependabot-queue.sh');
    assert.notEqual(result.status, 0);
    assert.equal(result.output, '');
  });
}
