import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test, type TestContext } from 'node:test';
import { parse } from 'yaml';

interface Step {
  id?: string;
  name?: string;
  if?: string;
  uses?: string;
  run?: string;
  with?: Record<string, string>;
  env?: Record<string, string>;
  'continue-on-error'?: boolean;
}

interface Job {
  if?: string;
  needs?: string | string[];
  outputs?: Record<string, string>;
  steps?: Step[];
}

interface Part {
  type: string;
  job?: string;
  step?: string;
  file?: string;
}

interface Config {
  jobs?: { job: string }[];
  parts?: Part[];
  'publish-job'?: string;
}

const folder = '.github/workflows';
const repository = 'permitio/fastapi_websocket_pubsub';
const slackHook = 'https://hooks.slack.com/services/T000/B000/planted';
const posts = [
  {
    file: 'release.yml',
    id: 'notify',
    message: 'release',
    secret: 'PERMITIO_RND_SLACK_WEBHOOK_URL',
    lost:
      `:rotating_light: The release of ${repository} could not post its results. ` +
      'Check the run and PyPI before retrying.',
  },
  {
    file: 'security.yml',
    id: 'notify',
    message: 'security-scan',
    secret: 'PERMITIO_SECURITY_ALERTS_SLACK_WEBHOOK_URL',
    lost:
      `:rotating_light: Security alert: the weekly security scan of ${repository} ` +
      "could not post its results, so nothing is known about this week's scan.",
  },
  {
    file: 'tests.yml',
    id: 'alert',
    message: 'checks',
    secret: 'PERMITIO_RND_SLACK_WEBHOOK_URL',
    lost: `:rotating_light: CI of ${repository} did not pass on master.`,
  },
] as const;
type Post = (typeof posts)[number];

function jobsOf(file: string): Record<string, Job> {
  return (parse(readFileSync(join(folder, file), 'utf8')) as { jobs: Record<string, Job> }).jobs;
}

function jobOf({ file, id }: Post): Job & { steps: Step[] } {
  const job = jobsOf(file)[id];
  assert.ok(job?.steps, `${file} has no steps in the job ${id}`);
  return { ...job, steps: job.steps };
}

/** The last two steps: the action, and the text for when it did not start. */
function stepsOf(post: Post): { action: Step; fallback: Step } {
  const [action, fallback] = jobOf(post).steps.slice(-2);
  assert.ok(action && fallback);
  return { action, fallback };
}

function configOf(post: Post): Config {
  return JSON.parse(stepsOf(post).action.with?.['config'] ?? '') as Config;
}

test('only the pinned action and its fallbacks post to Slack', () => {
  const users: string[] = [];
  for (const file of readdirSync(folder)) {
    const post = posts.find((candidate) => candidate.file === file);
    const reads = readFileSync(join(folder, file), 'utf8').match(/secrets\.\w*SLACK\w*/gu) ?? [];
    const secret = `secrets.${post?.secret}`;
    assert.deepEqual([...reads], post ? [secret, secret] : [], file);
    for (const [id, job] of Object.entries(jobsOf(file))) {
      for (const { uses } of job.steps ?? []) {
        if (!/slack/iu.test(uses ?? '')) continue;
        assert.match(uses ?? '', /^permitio\/actions\/slack-notify@[\da-f]{40}$/u);
        users.push(`${file} ${id}`);
      }
    }
  }
  assert.deepEqual(
    users,
    posts.map(({ file, id }) => `${file} ${id}`),
  );
});

for (const post of posts) {
  const { file, message, secret, lost } = post;

  test(`${file} posts to its channel and fails when Slack refuses the message`, () => {
    const { action, fallback } = stepsOf(post);
    assert.equal(action.id, 'post');
    assert.equal(action.if, '${{ always() }}');
    assert.equal(action.with?.['webhook-url'], `\${{ secrets.${secret} }}`);
    assert.equal(action.with['message'], message);
    assert.equal(action.with['needs'], '${{ toJSON(needs) }}');
    assert.equal(action.with['dry-run'], undefined);
    assert.equal(action['continue-on-error'], undefined);
    assert.equal(fallback.if, "${{ always() && steps.post.outputs.outcome == '' }}");
    assert.equal(fallback.env?.['WEBHOOK'], `\${{ secrets.${secret} }}`);
    assert.equal(fallback['continue-on-error'], undefined);
    assert.equal(fallback.run, stepsOf(posts[0]).fallback.run);
    assert.doesNotMatch(fallback.run ?? '', /\$\{\{/u);
  });

  test(`${file} has a source for every placeholder of its message`, () => {
    const { action } = stepsOf(post);
    const sources = new Set(['env.RUNNER_TEMP', 'release.version', 'run.repository-url']);
    for (const need of [jobOf(post).needs ?? []].flat()) {
      for (const output of Object.keys(jobsOf(file)[need]?.outputs ?? {})) {
        sources.add(`needs.${need}.outputs.${output}`);
      }
    }
    if (action.with?.['steps'] === '${{ toJSON(steps) }}') {
      sources.add('steps.queue.outputs.open').add('steps.queue.outputs.oldest_days');
    }
    for (const [, name] of (action.with?.['config'] ?? '').matchAll(/\{([a-z][\w.-]*)\}/gu)) {
      assert.ok(name && sources.has(name), name);
    }
  });

  test(`${file} posts a text when the action did not start`, (context) => {
    const { status, output, call } = runFallback(context, post, 0);
    assert.equal(status, 0, output);
    const run = `<https://github.com/${repository}/actions/runs/42|View the run>`;
    assert.deepEqual(call.payload, { text: `${lost} ${run}` });
    assert.equal(call.config, `url = "${slackHook}"\n`);
    assert.ok(call.args.includes('--fail'));
    assert.doesNotMatch(call.args.join(' '), /hooks\.slack\.com/u);
  });

  test(`${file} fails when Slack refuses that text, without printing the webhook`, (context) => {
    const { status, output } = runFallback(context, post, 22);
    assert.equal(status, 22, output);
    assert.doesNotMatch(output, /hooks\.slack\.com/u);
  });
}

// Records the file that --config names, the arguments and the payload instead of posting.
const fakeCurl = `#!${process.execPath}
const { readFileSync, writeFileSync } = require('node:fs');
const args = process.argv.slice(2);
const config = readFileSync(args[args.indexOf('--config') + 1], 'utf8');
const payload = JSON.parse(readFileSync(0, 'utf8'));
writeFileSync(process.env.CURL_LOG, JSON.stringify({ args, config, payload }));
process.exitCode = Number(process.env.CURL_EXIT);
`;

// Nothing escapes the text, so these are all the values that it can hold.
const values: Record<string, string> = {
  'github.repository': repository,
  'github.run_id': '42',
  'github.server_url': 'https://github.com',
};

function resolve(text = ''): string {
  return text.replaceAll(/\$\{\{ (.+?) \}\}/gu, (_, name: string) => {
    const value = values[name];
    assert.ok(value, `${name} is not a value for this text`);
    return value;
  });
}

function runFallback(context: TestContext, post: Post, exit: number) {
  const directory = mkdtempSync(join(tmpdir(), 'slack-fallback-'));
  context.after(() => rmSync(directory, { recursive: true }));
  writeFileSync(join(directory, 'curl'), fakeCurl, { mode: 0o700 });
  const log = join(directory, 'call.json');
  const { env, run } = stepsOf(post).fallback;
  const result = spawnSync('bash', ['-euo', 'pipefail', '-c', run ?? ''], {
    encoding: 'utf8',
    env: {
      PATH: `${directory}:${process.env['PATH']}`,
      CURL_LOG: log,
      CURL_EXIT: String(exit),
      WEBHOOK: slackHook,
      TEXT: resolve(env?.['TEXT']),
      RUN: resolve(env?.['RUN']),
    },
  });
  const call = JSON.parse(readFileSync(log, 'utf8')) as {
    args: string[];
    config: string;
    payload: unknown;
  };
  return { status: result.status, output: result.stdout + result.stderr, call };
}

test('the release message reports every job of the release', () => {
  const [release] = posts;
  const { notify, ...others } = jobsOf(release.file);
  const ids = Object.keys(others);
  assert.equal(notify?.if, '${{ always() }}');
  assert.deepEqual(notify.needs, ids);
  const config = configOf(release);
  assert.deepEqual(
    config.jobs?.map(({ job }) => job),
    ids,
  );
  assert.equal(config['publish-job'], 'publish');
});

test('the weekly message reports every scan and reads the report that its job saved', () => {
  const [, security] = posts;
  const { notify, ...scans } = jobsOf(security.file);
  const ids = Object.keys(scans);
  assert.match(notify?.if ?? '', /^\$\{\{ always\(\) && github\.ref == 'refs\/heads\/master' &&/u);
  assert.deepEqual([notify?.needs ?? []].flat().toSorted(), ids.toSorted());

  const parts = configOf(security).parts ?? [];
  const reported = parts.flatMap(({ job }) => job ?? []);
  assert.deepEqual(reported.toSorted(), ids.toSorted());

  const steps = notify?.steps ?? [];
  for (const step of steps) assert.match(step.if ?? '', /^\$\{\{ always\(\)/u, step.name);
  const reports = parts.filter(({ type }) => type === 'report');
  assert.equal(reports.length, 3);
  for (const { job, step, file } of reports) {
    const upload = scans[job ?? '']?.steps?.find((item) =>
      item.uses?.startsWith('actions/upload-artifact@'),
    );
    const download = steps.find((item) => item.id === step);
    assert.ok(upload?.with && download?.with, `${job} has no report`);
    assert.equal(download['continue-on-error'], true);
    assert.equal(download.with['name'], upload.with['name']);
    const saved = `${download.with['path']}/${upload.with['path']?.split('/').at(-1)}`;
    assert.equal(file, saved.replace('${{ runner.temp }}', '{env.RUNNER_TEMP}'));
  }
  const queue = parts.find(({ type }) => type === 'dependabot-queue');
  const count = steps.find((item) => item.id === queue?.step);
  assert.equal(count?.run, '.github/scripts/dependabot-queue.sh');
  assert.equal(count['continue-on-error'], undefined);
});

test('the CI alert is not a part of the required check', () => {
  const { gate, alert } = jobsOf('tests.yml');
  assert.doesNotMatch(JSON.stringify(gate), /slack/iu);
  assert.match(alert?.if ?? '', /^always\(\) && needs\.gate\.result != 'success' &&/u);
  assert.match(alert?.if ?? '', /github\.event_name == 'push'/u);
});
