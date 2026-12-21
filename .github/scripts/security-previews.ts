import { join } from 'node:path';
import { runFailedStep } from '#ci/run-failed-step.ts';
import { main, SECRET_NAME } from '#ci/security-slack.ts';
import type { MessagePreview } from '#ci/slack-previews.ts';
import { RUNNER_ENV, WEBHOOK } from '#ci/slack-testing.ts';

const workflow = 'security.yml';
const job = 'notify';
const fixtures = join(import.meta.dirname, 'testdata', 'security-slack');
const scan = {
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
  DEPENDABOT_OPEN: '2',
  DEPENDABOT_OLDEST_DAYS: '8',
};

const cases = [
  { name: 'clean', when: 'All scans passed with no findings.', env: scan, run: main },
  ...['notice', 'alert', 'unreadable', 'missing'].map((name) => ({
    name,
    when: `Dependency report case: ${name}.`,
    env: { ...scan, AUDIT_FILE: join(fixtures, `${name}.json`) },
    run: main,
  })),
  {
    name: 'trivy',
    when: 'Trivy reported a high severity advisory.',
    env: { ...scan, TRIVY_FILE: join(fixtures, 'trivy-alert.json') },
    run: main,
  },
  {
    name: 'python',
    when: 'The pip-audit report contains an advisory.',
    env: { ...scan, PYTHON_FILE: join(fixtures, 'python-alert.json') },
    run: main,
  },
  {
    name: 'download-failed',
    when: 'The audit succeeded but the download failed.',
    env: { ...scan, AUDIT_DOWNLOAD: 'failure' },
    run: main,
  },
  {
    name: 'history',
    when: 'Review a redacted Gitleaks finding.',
    env: { ...scan, GITLEAKS_FINDINGS: '1' },
    run: main,
  },
  {
    name: 'queue-failed',
    when: 'GitHub did not return the Dependabot queue.',
    env: { ...scan, DEPENDABOT_OPEN: '' },
    run: main,
  },
  {
    name: 'cancelled',
    when: 'The scan stopped before any job completed.',
    env: {
      ...scan,
      PYTHON_RESULT: 'cancelled',
      TRIVY_RESULT: 'cancelled',
      TRIVY_FILE: join(fixtures, 'absent'),
      PYTHON_FILE: join(fixtures, 'absent'),
      AUDIT_RESULT: 'cancelled',
      AUDIT_DOWNLOAD: 'failure',
      AUDIT_FILE: join(fixtures, 'missing.json'),
      GITLEAKS_RESULT: 'cancelled',
      GITLEAKS_FINDINGS: '',
    },
    run: main,
  },
  {
    name: 'worst-case',
    when: 'A long branch name includes Slack markup.',
    env: {
      ...scan,
      GITHUB_REF_NAME: `<!channel> @here <https://evil.invalid|ping> *bold*${'&'.repeat(4000)}`,
      AUDIT_FILE: join(fixtures, 'alert.json'),
    },
    run: main,
  },
  {
    name: 'fallback',
    when: 'The notification script did not run.',
    env: scan,
    run: runFailedStep(workflow, job),
  },
];
export const SECURITY_PREVIEWS: MessagePreview[] = [
  { name: 'security-weekly', workflow, job, cases },
];
