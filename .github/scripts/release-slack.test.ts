import assert from 'node:assert/strict';
import { test } from 'node:test';
import { buildReleasePayload, main, RELEASE_JOBS, SECRET_NAME } from '#ci/release-slack.ts';
import { posted, recordingIo, RUNNER_ENV, WEBHOOK } from '#ci/slack-testing.ts';
import { InputError, validatePayload } from '#ci/slack.ts';

function release(tag = '1.2.3') {
  return {
    ...RUNNER_ENV,
    [SECRET_NAME]: WEBHOOK,
    GITHUB_EVENT_NAME: 'release',
    GITHUB_REF_NAME: tag,
    CANDIDATE_RESULT: 'success',
    PUBLISH_RESULT: 'success',
    VERIFY_RESULT: 'success',
    RELEASE_TAG: tag,
    RELEASE_NAME: 'Release notes',
    RELEASE_URL: `https://github.com/${RUNNER_ENV.GITHUB_REPOSITORY}/releases/tag/${tag}`,
    RELEASE_PRERELEASE: String(tag.includes('-')),
  };
}

for (const tag of ['1.2.3', 'v1.2.3']) {
  test(`a verified ${tag} links to PyPI and GitHub`, async () => {
    const env = release(tag);
    const { io, recorded } = recordingIo(env);
    assert.equal(await main(io), 0);
    assert.deepEqual(
      recorded.calls.map(({ url }) => url),
      [WEBHOOK],
    );
    const [payload] = posted(recorded);
    assert.ok(payload);
    assert.deepEqual(validatePayload(payload), payload);
    assert.match(payload.text, /Release .*published on PyPI/u);
    assert.ok(payload.text.includes(env.GITHUB_REPOSITORY));
    assert.ok(JSON.stringify(payload.blocks[0]).includes(env.GITHUB_REPOSITORY));
    const text = JSON.stringify(payload.blocks);
    assert.ok(text.includes(env.RELEASE_URL));
    assert.ok(text.includes('https://pypi.org/project/fastapi-websocket-pubsub/1.2.3/'));
  });
}

for (const { name, variable } of RELEASE_JOBS) {
  for (const outcome of ['cancelled', 'failure', 'skipped']) {
    test(`${name} ${outcome} cannot announce success`, () => {
      const env = {
        ...release(),
        ...(variable === 'CANDIDATE_RESULT' && {
          PUBLISH_RESULT: 'skipped',
          VERIFY_RESULT: 'skipped',
        }),
        [variable]: outcome,
      };
      const message = buildReleasePayload(env);
      assert.match(message.text, /Release failed/u);
      assert.ok(message.text.includes(env.GITHUB_REPOSITORY));
      assert.ok(JSON.stringify(message.blocks[0]).includes(env.GITHUB_REPOSITORY));
      assert.ok(message.text.includes(name));
      assert.equal(
        JSON.stringify(message.blocks).includes('before retrying'),
        env.PUBLISH_RESULT !== 'skipped',
      );
      assert.deepEqual(validatePayload(message), message);
    });
  }
}

test('malformed tags and mismatched release metadata cannot generate a package link', () => {
  for (const env of [
    release('vv1.0.0'),
    release('1.2.3-rc.1'),
    release('1.2'),
    release('1.02.3'),
    release('1.0.0-rc.03'),
    release('1.2.3|unsafe'),
    { ...release(), RELEASE_PRERELEASE: 'true' },
    { ...release('1.2.3-rc.1'), RELEASE_PRERELEASE: 'false' },
    { ...release(), RELEASE_URL: 'https://example.invalid' },
    { ...release(), VERIFY_RESULT: 'unknown' },
    { ...release(), CANDIDATE_RESULT: '' },
  ]) {
    assert.throws(() => buildReleasePayload(env), InputError);
  }
});

test('failed release validation does not attempt to post', async () => {
  const { io, recorded } = recordingIo({ ...release(), RELEASE_TAG: '' });
  assert.equal(await main(io), 2);
  assert.equal(recorded.calls.length, 0);
});

test('a refused post fails the step and never logs the webhook', async () => {
  const { io, recorded } = recordingIo(release(), [
    new Response('invalid_payload', { status: 400 }),
  ]);
  assert.equal(await main(io), 1);
  assert.ok(!recorded.lines.join('').includes(WEBHOOK));
});
