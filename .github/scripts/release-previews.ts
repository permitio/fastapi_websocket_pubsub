import { main, SECRET_NAME } from '#ci/release-slack.ts';
import { runFailedStep } from '#ci/run-failed-step.ts';
import type { MessagePreview } from '#ci/slack-previews.ts';
import { RUNNER_ENV, WEBHOOK } from '#ci/slack-testing.ts';

const workflow = 'release.yml';
const job = 'notify';
const release = {
  ...RUNNER_ENV,
  [SECRET_NAME]: WEBHOOK,
  GITHUB_EVENT_NAME: 'release',
  GITHUB_REF_NAME: '1.2.3',
  CANDIDATE_RESULT: 'success',
  PUBLISH_RESULT: 'success',
  VERIFY_RESULT: 'success',
  RELEASE_TAG: '1.2.3',
  RELEASE_NAME: 'Example release',
  RELEASE_URL: `https://github.com/${RUNNER_ENV.GITHUB_REPOSITORY}/releases/tag/1.2.3`,
  RELEASE_PRERELEASE: 'false',
};
const planted = '<!channel> @here <https://evil.invalid|ping> *bold*';

export const RELEASE_PREVIEWS: MessagePreview[] = [
  {
    name: 'release',
    workflow,
    job,
    cases: [
      {
        name: 'stable',
        when: 'The package is available on PyPI.',
        env: release,
        run: main,
      },
      {
        name: 'verify-failed',
        when: 'The release was published but verification failed.',
        env: { ...release, VERIFY_RESULT: 'failure' },
        run: main,
      },
      {
        name: 'build-failed',
        when: 'The build failed its checks.',
        env: {
          ...release,
          CANDIDATE_RESULT: 'failure',
          PUBLISH_RESULT: 'skipped',
          VERIFY_RESULT: 'skipped',
        },
        run: main,
      },
      {
        name: 'publish-failed',
        when: 'Publishing failed.',
        env: { ...release, PUBLISH_RESULT: 'failure', VERIFY_RESULT: 'skipped' },
        run: main,
      },
      {
        name: 'cancelled',
        when: 'GitHub cancelled the release.',
        env: {
          ...release,
          CANDIDATE_RESULT: 'cancelled',
          PUBLISH_RESULT: 'skipped',
          VERIFY_RESULT: 'skipped',
        },
        run: main,
      },
      {
        name: 'worst-case',
        when: 'The release name is long and contains Slack markup.',
        env: { ...release, RELEASE_NAME: planted + '&'.repeat(4000) },
        run: main,
      },
      {
        name: 'fallback',
        when: 'The notification script did not run.',
        env: { ...release, PUBLISH_RESULT: 'failure', VERIFY_RESULT: 'skipped' },
        run: runFailedStep(workflow, job),
      },
    ],
  },
];
