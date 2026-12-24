import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test, type TestContext } from 'node:test';
import { parse } from 'yaml';

interface Step {
  if?: string;
  uses?: string;
  run?: string;
  with?: Record<string, unknown>;
}

interface Job {
  name?: string;
  uses?: string;
  if?: string;
  needs: string | string[];
  environment?: { name: string };
  permissions?: Record<string, string>;
  'runs-on': string;
  'timeout-minutes': number;
  strategy?: { matrix: { python: string[]; include: { python: string; resolution: string }[] } };
  steps: Step[];
}

interface Workflow {
  on: { pull_request: null; push: { branches: string[] } };
  jobs: Record<string, Job> & {
    candidate: Job;
    gate: Job & { needs: string[] };
    alert: Job;
    publish: Job;
    verify: Job;
    notify: Job;
  };
}

function workflow(name: string): Workflow {
  return parse(read(`.github/workflows/${name}.yml`)) as Workflow;
}

function read(path: string): string {
  return readFileSync(path, 'utf8');
}

const ci = workflow('tests');
const validation = workflow('validate');
const release = workflow('release');

test('CI runs on all PRs and checks every job that can run on them', () => {
  assert.equal(ci.on.pull_request, null);
  assert.deepEqual(ci.on.push.branches, ['master']);
  const { gate, alert, ...jobs } = ci.jobs;
  assert.equal(gate.name, 'CI');
  assert.equal(gate.if, 'always()');
  assert.equal(alert.needs, 'gate');
  assert.deepEqual(gate.needs.toSorted(), Object.keys(jobs).toSorted());
});

test('CI tests each supported Python, and the locked versions on the one of a checkout', () => {
  const classifiers = read('pyproject.toml').matchAll(/Python :: (3\.\d+)"/gu);
  const supported = Array.from(classifiers, ([, version]) => version ?? '');
  assert.deepEqual(supported, ['3.11', '3.12', '3.13', '3.14', '3.15']);
  const matrix = validation.jobs['test']?.strategy?.matrix;
  assert.ok(matrix);
  for (const version of supported) assert.ok(matrix.python.includes(version), version);
  const python = read('.python-version').trim();
  assert.deepEqual(matrix.include, [{ python, resolution: 'locked' }]);
  assert.ok(python.startsWith('3.14.'));
});

test('CI rejects failures, cancellations and unexpected skips', () => {
  const { gate } = ci.jobs;
  const script = gate.steps[0]?.run;
  assert.ok(script);
  for (const event of ['push', 'pull_request']) {
    const results = Object.fromEntries(
      gate.needs.map((key) => [
        key,
        { result: key === 'dependency-review' && event === 'push' ? 'skipped' : 'success' },
      ]),
    );
    const check = (overrides: Record<string, { result: string }>): number | null =>
      spawnSync('bash', ['-euo', 'pipefail', '-c', script], {
        env: {
          PATH: process.env['PATH'],
          JOBS: JSON.stringify({ ...results, ...overrides }),
          GITHUB_EVENT_NAME: event,
        },
      }).status;
    assert.equal(check({}), 0);
    for (const key of gate.needs) {
      for (const result of ['skipped', 'cancelled', 'failure']) {
        if (result !== results[key]?.result) {
          assert.equal(check({ [key]: { result } }), 1, `${key} ${result} on ${event}`);
        }
      }
    }
  }
});

test('every action is pinned and no checked-out job gets publishing credentials', () => {
  for (const current of [ci, release, validation]) {
    for (const job of Object.values(current.jobs)) {
      if (job.uses) {
        assert.equal(job.uses, './.github/workflows/validate.yml');
        continue;
      }
      if (job !== release.jobs.publish) assert.equal(job.permissions?.['id-token'], undefined);
      assert.equal(job['runs-on'], 'ubuntu-24.04');
      assert.ok(job['timeout-minutes'] > 0);
      for (const step of job.steps) {
        if (!step.uses) continue;
        assert.match(step.uses, /@[a-f0-9]{40}$/u);
        if (step.uses.startsWith('actions/checkout@')) {
          assert.notEqual(job, release.jobs.publish);
          assert.equal(step.with?.['persist-credentials'], false);
        }
      }
    }
  }
});

test('only an approved PyPI job may publish the tested distributions using OIDC', () => {
  assert.deepEqual(release.on, { release: { types: ['published'] } });
  assert.equal(release.jobs.candidate.uses, ci.jobs.candidate.uses);
  const { publish, verify, notify } = release.jobs;
  assert.equal(publish.needs, 'candidate');
  assert.equal(publish.environment?.name, 'pypi');
  assert.equal(publish.permissions?.['id-token'], 'write');
  assert.doesNotMatch(JSON.stringify(publish), /secrets\.|password|skip-existing/u);
  const download = publish.steps.findIndex((step) =>
    step.uses?.startsWith('actions/download-artifact@'),
  );
  const check = publish.steps.findIndex((step) => step.run?.includes('sha256sum -c SHA256SUMS'));
  const upload = publish.steps.findIndex((step) =>
    step.uses?.startsWith('pypa/gh-action-pypi-publish@'),
  );
  assert.ok(download !== -1 && check > download && upload > check);
  assert.deepEqual(verify.needs, ['candidate', 'publish']);
  assert.deepEqual(notify.needs, ['candidate', 'publish', 'verify']);
});

const digest = (content: string) => createHash('sha256').update(content).digest('hex');

function buildFixture(context: TestContext) {
  const directory = mkdtempSync(join(tmpdir(), 'pypi-check-'));
  context.after(() => rmSync(directory, { recursive: true }));
  const candidate = join(directory, 'candidate');
  mkdirSync(join(candidate, 'dist'), { recursive: true });
  const files = ['dist/pkg.whl', 'dist/pkg.tar.gz', 'sbom.cdx.json'];
  const manifest = files
    .map((file) => {
      writeFileSync(join(candidate, file), 'tested');
      return `${digest('tested')}  ${file}\n`;
    })
    .join('');
  writeFileSync(join(candidate, 'SHA256SUMS'), manifest);
  writeFileSync(
    join(directory, 'gh'),
    `#!/usr/bin/env bash
set -euo pipefail
[[ $1 == attestation && $2 == verify && $* == *--source-digest* ]]
exit "$GH_STATUS"
`,
    { mode: 0o700 },
  );
  writeFileSync(
    join(directory, 'curl'),
    `#!/usr/bin/env bash
set -euo pipefail
case "$*" in
  *pypi.org/pypi/test-sdk/1.2.3/json*) printf '%s' "$METADATA" > release.json ;;
  *files.pythonhosted.org/packages/*) printf '%s' "$BYTES" > downloaded ;;
  *) exit 22 ;;
esac
`,
    { mode: 0o700 },
  );
  const metadata = {
    info: { name: 'test_sdk', version: '1.2.3' },
    urls: ['pkg.whl', 'pkg.tar.gz'].map((filename) => ({
      filename,
      url: `https://files.pythonhosted.org/packages/${filename}`,
      yanked: false,
    })),
  };
  const env = {
    PATH: `${directory}:${process.env['PATH']}`,
    RUNNER_TEMP: directory,
    GITHUB_REPOSITORY: 'example/test_sdk',
    GITHUB_SHA: 'b'.repeat(40),
    VERSION: '1.2.3',
    DIGEST: digest(manifest),
    METADATA: JSON.stringify(metadata),
    BYTES: 'tested',
    GH_STATUS: '0',
  };
  return { candidate, env, metadata };
}

test('checksums reject tampering and extra distributions', (context) => {
  const { candidate, env } = buildFixture(context);
  const check = release.jobs.publish.steps.find((step) => step.run?.includes('SHA256SUMS'))?.run;
  assert.ok(check);
  const run = () =>
    spawnSync('bash', ['-euo', 'pipefail', '-c', check], { env, cwd: candidate }).status;
  assert.equal(run(), 0);
  writeFileSync(join(candidate, 'dist/pkg.whl'), 'other');
  assert.notEqual(run(), 0);
  writeFileSync(join(candidate, 'dist/pkg.whl'), 'tested');
  writeFileSync(join(candidate, 'dist/extra.whl'), 'extra');
  assert.notEqual(run(), 0);
});

test('verification requires matching PyPI downloads and valid attestations', (context) => {
  const { env, metadata } = buildFixture(context);
  const run = (overrides: Record<string, string>) =>
    spawnSync('bash', ['.github/scripts/verify-package.sh'], { env: { ...env, ...overrides } })
      .status;
  assert.equal(run({}), 0);
  assert.notEqual(run({ GH_STATUS: '1' }), 0);
  assert.notEqual(run({ BYTES: 'other' }), 0);
  assert.notEqual(run({ DIGEST: '0'.repeat(64) }), 0);
  assert.notEqual(run({ METADATA: JSON.stringify({ ...metadata, urls: [] }) }), 0);
  assert.notEqual(run({ METADATA: env.METADATA.replaceAll('pythonhosted.org', 'example.org') }), 0);
});

test('release tags must match the committed version on master', (context) => {
  const [step] =
    validation.jobs['check']?.steps.filter((item) => item.run?.includes('git merge-base')) ?? [];
  assert.ok(step?.run);
  const guard = step.run;
  const directory = mkdtempSync(join(tmpdir(), 'release-check-'));
  context.after(() => rmSync(directory, { recursive: true }));
  writeFileSync(join(directory, 'uv'), '#!/bin/sh\nset -eu\necho 1.2.3\n', { mode: 0o700 });
  writeFileSync(
    join(directory, 'git'),
    '#!/bin/sh\nset -eu\ntest "$*" = "merge-base --is-ancestor merged origin/master"\n',
    { mode: 0o700 },
  );
  const run = (tag: string, sha = 'merged', prerelease = false) =>
    spawnSync('bash', ['-euo', 'pipefail', '-c', guard], {
      env: {
        PATH: `${directory}:${process.env['PATH']}`,
        GITHUB_SHA: sha,
        RELEASE_TAG: tag,
        PRERELEASE: String(prerelease),
      },
    }).status;
  assert.equal(run('v1.2.3'), 0);
  assert.equal(run('1.2.3'), 0);
  assert.notEqual(run('1.2.3', 'unmerged'), 0);
  assert.notEqual(run('1.2.3', 'merged', true), 0);
  for (const tag of ['1.2.4', 'v1.2', 'v1.2.3-rc1', '1.2.3\n', '']) {
    assert.notEqual(run(tag), 0);
  }
});

test('only a pull request may lock a package from Git', (context) => {
  const step = validation.jobs['check']?.steps.find((item) => item.run?.includes('git = '));
  assert.ok(step?.run);
  assert.equal(step.if, "github.event_name != 'pull_request'");
  const guard = step.run;
  const directory = mkdtempSync(join(tmpdir(), 'lock-check-'));
  context.after(() => rmSync(directory, { recursive: true }));
  const run = (source: string) => {
    writeFileSync(join(directory, 'uv.lock'), `[[package]]\nname = "one"\nsource = ${source}\n`);
    return spawnSync('bash', ['-euo', 'pipefail', '-c', guard], { cwd: directory }).status;
  };
  assert.equal(run('{ registry = "https://pypi.org/simple" }'), 0);
  assert.equal(run('{ git = "https://example.com/one?branch=fix#abc" }'), 1);
});

test('the exceptions for packages from Git go away together with them', () => {
  const fromGit = read('uv.lock').includes('source = { git = ');
  assert.equal(read('pyproject.toml').includes('[tool.uv.sources]'), fromGit);
  assert.equal(read('.github/workflows/validate.yml').includes('@ git+https:'), fromGit);
  assert.equal(read('.github/scripts/audit.sh').includes('--no-emit-package'), fromGit);
});

test('Trivy distinguishes findings and incomplete scans from clean runs', (context) => {
  const directory = mkdtempSync(join(tmpdir(), 'audit-test-'));
  context.after(() => rmSync(directory, { recursive: true }));
  for (const name of ['uv', 'trivy']) {
    writeFileSync(join(directory, name), '#!/bin/sh\nset -eu\nexit "$STATUS"\n', { mode: 0o700 });
  }
  const report = join(directory, 'trivy.json');
  const env = {
    PATH: `${directory}:${process.env['PATH']}`,
    RUNNER_TEMP: directory,
  };
  const trees = [
    { Type: 'uv', Target: 'uv.lock', Packages: [{ Name: 'pytest' }, { Name: 'fastapi' }] },
    { Type: 'pnpm', Target: 'pnpm-lock.yaml', Packages: [{ Name: 'typescript' }] },
    ...['highest', 'lowest-direct'].map((name) => ({
      Type: 'pip',
      Target: `${name}/requirements.txt`,
      Packages: [{ Name: 'fastapi' }],
    })),
  ];
  const post = workflow('security').jobs.notify.steps.find((step) => step.with?.['config']);
  const { parts } = JSON.parse(String(post?.with?.['config'])) as { parts: { targets?: object }[] };
  assert.deepEqual(
    parts.find(({ targets }) => targets)?.targets,
    Object.fromEntries(trees.map(({ Target, Type }) => [Target, Type])),
    'the Slack message expects other trees than the scan',
  );
  const run = (results: unknown[], status = '0') => {
    writeFileSync(report, JSON.stringify({ SchemaVersion: 2, Results: results }));
    return spawnSync('bash', ['.github/scripts/trivy.sh', report], {
      env: { ...env, STATUS: status },
    }).status;
  };
  assert.equal(run(trees), 0);
  assert.equal(run(trees, '2'), 2);
  assert.equal(run([]), 2);
  assert.equal(run(trees.slice(1)), 2);
  assert.equal(run([...trees.slice(1), trees[1]]), 2);
  const withFinding = (severity: string, fixed: string) => [
    ...trees.slice(1),
    { ...trees[0], Vulnerabilities: [{ Severity: severity, FixedVersion: fixed }] },
  ];
  assert.equal(run(withFinding('CRITICAL', '2')), 1);
  assert.equal(run(withFinding('HIGH', '2')), 1);
  assert.equal(run(withFinding('HIGH', '')), 0);
  assert.equal(run(withFinding('MEDIUM', '2')), 0);
});

test('Dependabot tracks the private tooling package outside the workflow directory', () => {
  const config = parse(read('.github/dependabot.yml')) as {
    updates: {
      'package-ecosystem': string;
      directory?: string;
      directories?: string[];
      ignore?: { 'dependency-name': string; 'update-types': string[] }[];
    }[];
  };
  for (const update of config.updates) {
    if (update['package-ecosystem'] === 'github-actions') continue;
    for (const directory of update.directories ?? [update.directory]) {
      assert.ok(directory);
      assert.doesNotMatch(directory, /(?:^|\/)\.github(?:\/|$)/u);
    }
  }
  const npm = config.updates.find((entry) => entry['package-ecosystem'] === 'npm');
  assert.equal(npm?.directory, '/');
  assert.deepEqual(
    npm.ignore?.find((entry) => entry['dependency-name'] === '@types/node')?.['update-types'],
    ['version-update:semver-major'],
  );
  const pkg = JSON.parse(read('package.json')) as {
    private: boolean;
    engines: { node: string };
    devDependencies: { '@types/node': string };
  };
  assert.equal(pkg.private, true);
  assert.equal(pkg.engines.node.split('.')[0], '26');
  assert.equal(pkg.devDependencies['@types/node'].split('.')[0], pkg.engines.node.split('.')[0]);
});

test('Dependabot leaves the lower bounds of the published ranges alone', () => {
  const { updates } = parse(read('.github/dependabot.yml')) as {
    updates: { 'package-ecosystem': string; 'versioning-strategy'?: string }[];
  };
  const python = updates.find((entry) => entry['package-ecosystem'] === 'uv');
  assert.equal(python?.['versioning-strategy'], 'increase-if-necessary');
});
