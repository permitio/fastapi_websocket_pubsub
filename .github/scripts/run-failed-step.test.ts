import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { runFailedStep } from '#ci/run-failed-step.ts';
import { posted, recordingIo, RUNNER_ENV, WEBHOOK } from '#ci/slack-testing.ts';
import { TRUNCATED, validatePayload } from '#ci/slack.ts';

for (const [file, secret] of [
  ['security.yml', 'PERMITIO_SECURITY_ALERTS_SLACK_WEBHOOK_URL'],
  ['release.yml', 'PERMITIO_RND_SLACK_WEBHOOK_URL'],
] as const) {
  describe(`${file} fallback`, () => {
    const fallback = runFailedStep(file, 'notify');
    for (const value of [
      '<!channel> @here *bold* <https://evil.invalid|ping>',
      '&'.repeat(3000),
      '🚀'.repeat(3000),
    ]) {
      it(`keeps ${value.slice(0, 8)}… inert and within Slack limits`, async () => {
        const { io, recorded } = recordingIo({
          ...RUNNER_ENV,
          GITHUB_REF_NAME: value,
          [secret]: WEBHOOK,
        });
        assert.equal(await fallback(io), 0);
        assert.deepEqual(
          recorded.calls.map((call) => call.url),
          [WEBHOOK],
        );
        const [payload] = posted(recorded);
        assert.ok(payload);
        assert.deepEqual(validatePayload(payload), payload);
        assert.ok(payload.text.includes(RUNNER_ENV.GITHUB_REPOSITORY));
        const text = JSON.stringify(payload);
        assert.doesNotMatch(text, /<!channel>|@here|<https:\/\/evil\.invalid|\*bold\*/u);
        assert.ok(!text.includes(TRUNCATED));
        assert.ok(text.includes(`${RUNNER_ENV.GITHUB_REPOSITORY}/actions/runs/42|View the run>`));
      });
    }

    for (const [name, overrides, expected] of [
      ['upstream', {}, 1],
      ['fork', { GITHUB_REPOSITORY: 'example/fork' }, 0],
      ['pull request', { GITHUB_EVENT_NAME: 'pull_request' }, 0],
    ] as const) {
      it(`reports missing webhook on ${name}`, async () => {
        const { io, recorded } = recordingIo({ ...RUNNER_ENV, ...overrides });
        assert.equal(await fallback(io), expected);
        assert.equal(recorded.calls.length, 0);
        assert.ok(recorded.lines[0]?.startsWith(expected ? '::error' : '::notice'));
      });
    }

    it('refuses a non-Slack URL', async () => {
      const { io, recorded } = recordingIo({ ...RUNNER_ENV, [secret]: 'https://example.invalid' });
      assert.equal(await fallback(io), 1);
      assert.equal(recorded.calls.length, 0);
    });

    it('surfaces a rejected post', async () => {
      const { io } = recordingIo({ ...RUNNER_ENV, [secret]: WEBHOOK }, [
        new Response(null, { status: 400 }),
      ]);
      await assert.rejects(fallback(io), /Slack answered 400/u);
    });

    it('fails when the job has no fallback', async () => {
      const { io } = recordingIo(RUNNER_ENV);
      await assert.rejects(runFailedStep(file, 'missing')(io), /must end with/u);
    });
  });
}
