// Exercise the actual fallback step with a fake curl, even if the normal notifier never runs.
import { execFile } from 'node:child_process';
import { mkdtemp, readdir, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { promisify } from 'node:util';

import { parse } from 'yaml';
import type { Io } from '#ci/slack.ts';

const run = promisify(execFile);
const WORKFLOWS = join(import.meta.dirname, '..', 'workflows');
export const FALLBACK = 'Post that the run failed';
const EXPRESSIONS: Readonly<Record<string, string>> = {
  'secrets.PERMITIO_RND_SLACK_WEBHOOK_URL': 'PERMITIO_RND_SLACK_WEBHOOK_URL',
  'github.repository': 'GITHUB_REPOSITORY',
  'github.ref_name': 'GITHUB_REF_NAME',
  'secrets.PERMITIO_SECURITY_ALERTS_SLACK_WEBHOOK_URL':
    'PERMITIO_SECURITY_ALERTS_SLACK_WEBHOOK_URL',
};

interface Step {
  readonly name?: string;
  readonly id?: string;
  readonly if?: string;
  readonly run?: string;
  readonly uses?: string;
  readonly env?: Readonly<Record<string, string>>;
  readonly 'continue-on-error'?: boolean;
}

interface Job {
  readonly if?: string;
  readonly 'continue-on-error'?: boolean;
  readonly steps?: readonly Step[];
}

async function jobs(workflow: string): Promise<Record<string, Job>> {
  const yaml = await readFile(join(WORKFLOWS, workflow), 'utf8');
  const spec = parse(yaml) as { jobs: Record<string, Job> };
  return spec.jobs;
}

/** Walk every workflow so new posts must have previews and a tested fallback. */
export async function* workflowJobs() {
  for (const workflow of await readdir(WORKFLOWS)) {
    if (!/\.ya?ml$/u.test(workflow)) continue;
    for (const [job, spec] of Object.entries(await jobs(workflow))) {
      yield { workflow, job, spec, steps: spec.steps ?? [] };
    }
  }
}

function fillExpressions(value: string, io: Io): string {
  return value.replaceAll(/\$\{\{\s*([\w.-]+)\s*\}\}/gu, (_match, expression: string) => {
    const variable = EXPRESSIONS[expression];
    if (variable === undefined) {
      throw new Error(`Unknown expression in ${FALLBACK}: ${expression}`);
    }
    return io.env[variable] ?? '';
  });
}

// Capture the URL sent by pipe and the posted file. Reject URL arguments visible in ps.
const FAKE_CURL = `#!/usr/bin/env bash
set -euo pipefail
while [[ $# -gt 0 ]]; do
  case "$1" in
    --data-binary) cp "\${2#@}" payload.json; shift ;;
    --config) cat "$2" > config.txt; shift ;;
    *hooks.slack.com*) exit 1 ;;
  esac
  shift
done
`;

async function runBash(dir: string, env: Record<string, string>) {
  const args = ['--noprofile', '--norc', '-eo', 'pipefail', 'step.sh'];
  try {
    return { code: 0, ...(await run('bash', args, { env, cwd: dir })) };
  } catch (error) {
    if (
      error instanceof Error &&
      'code' in error &&
      typeof error.code === 'number' &&
      'stdout' in error &&
      'stderr' in error
    ) {
      return { code: error.code, stdout: String(error.stdout), stderr: String(error.stderr) };
    }
    throw error;
  }
}

/** Replay the workflow's last step offline through the same recording IO as the notifier. */
export function runFailedStep(workflow: string, job: string): (io: Io) => Promise<number> {
  return async (io) => {
    const step = (await jobs(workflow))[job]?.steps?.at(-1);
    if (step?.name !== FALLBACK || !step.run || !step.env) {
      throw new Error(`${workflow}#${job} must end with "${FALLBACK}"`);
    }
    const dir = await mkdtemp(join(tmpdir(), 'run-failed-step-'));
    try {
      await writeFile(join(dir, 'curl'), FAKE_CURL, { mode: 0o755 });
      await writeFile(join(dir, 'step.sh'), step.run);
      const env: Record<string, string> = {
        PATH: `${dir}:${process.env['PATH'] ?? ''}`,
        RUNNER_TEMP: dir,
      };
      for (const name of [
        'GITHUB_SERVER_URL',
        'GITHUB_REPOSITORY',
        'GITHUB_RUN_ID',
        'GITHUB_EVENT_NAME',
      ]) {
        env[name] = io.env[name] ?? '';
      }
      for (const [name, value] of Object.entries(step.env)) {
        env[name] = fillExpressions(value, io);
      }
      const result = await runBash(dir, env);
      for (const line of `${result.stdout}${result.stderr}`.split('\n')) {
        if (line !== '') io.log(line);
      }
      if ((await readdir(dir)).includes('payload.json')) {
        const config = await readFile(join(dir, 'config.txt'), 'utf8');
        const url = /^url = "([^"\\]+)"\n$/u.exec(config)?.[1];
        if (!url) throw new Error(`${workflow}#${job} passed curl an invalid webhook config`);
        const body = await readFile(join(dir, 'payload.json'), 'utf8');
        const answer = await io.fetch(new URL(url), { method: 'POST', body });
        if (!answer.ok) throw new Error(`Slack answered ${answer.status}`);
      }
      return result.code;
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  };
}
