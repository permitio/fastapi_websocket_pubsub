// Tests for slack.ts: `node --test .github/scripts/slack.test.ts`.
import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { posted, recordingIo, RUNNER_ENV, WEBHOOK } from '#ci/slack-testing.ts';
import {
  codeSpan,
  ended,
  escapeMrkdwn,
  fitLines,
  header,
  InputError,
  JOB_RESULTS,
  parseWebhookUrl,
  postToSlack,
  runContext,
  runStep,
  section,
  SLACK_MAX_RETRY_AFTER_MS,
  SlackFormatError,
  type SlackPayload,
  truncate,
  TRUNCATED,
  UPSTREAM_REPOSITORY,
  validatePayload,
} from '#ci/slack.ts';

const PAYLOAD: SlackPayload = {
  text: 'hello',
  blocks: [section('hello')],
  unfurl_links: false,
  unfurl_media: false,
};

function post(answers: readonly (Response | Error)[], payload: SlackPayload = PAYLOAD) {
  const { io, recorded } = recordingIo({}, answers);
  const posting = postToSlack(new URL(WEBHOOK), payload, {
    fetch: io.fetch,
    sleep: io.sleep,
    secretName: 'THE_SECRET',
  });
  return { posting, recorded };
}

describe('escapeMrkdwn', () => {
  it('keeps untrusted text from pinging, linking or formatting', () => {
    assert.equal(
      escapeMrkdwn('<!channel> @here <https://x|y> a & b *bold* _it_ ~s~ `c`'),
      '&lt;!channel&gt; @\u200Bhere &lt;https://x|y&gt; a &amp; b \u2217bold\u2217 ' +
        '\uFF3Fit\uFF3F \uFF5Es\uFF5E \u2019c\u2019',
    );
  });

  it('keeps the text on one line and drops invisible characters', () => {
    assert.equal(escapeMrkdwn('a\nb\r\n\tc\u2028d\u202Ee\u200Bf'), 'a b c def');
  });

  it('cuts the text before escaping it', () => {
    assert.equal(escapeMrkdwn('&&&&', 2), '&amp;&amp;…');
  });
});

describe('codeSpan', () => {
  it('keeps the span closed and the name as it is spelled', () => {
    assert.equal(codeSpan('typing_extensions`<b>'), '`typing_extensions\u2019&lt;b&gt;`');
  });
});

describe('ended', () => {
  it("words each job result to follow the job's name", () => {
    assert.deepEqual(JOB_RESULTS, ['success', 'failure', 'cancelled', 'skipped']);
    assert.deepEqual(
      JOB_RESULTS.map((result) => ended(result)),
      ['passed', 'failed', 'was cancelled', 'did not run'],
    );
  });
});

describe('header', () => {
  it("keeps the plain text on one line and within Slack's 150 characters", () => {
    const block = header(`a\nb ${'x'.repeat(300)}`);
    assert.ok(block.type === 'header');
    const { text } = block.text;
    assert.ok(text.startsWith('a b x'));
    assert.equal([...text].length, 150);
    assert.ok(text.endsWith('…'));
  });
});

describe('fitLines', () => {
  it('says how many lines it left out', () => {
    assert.equal(fitLines(['a', 'b', 'c'], 2), 'a\nb\n…and 1 more.');
    assert.equal(fitLines(['a', 'b'], 2), 'a\nb');
  });

  it("keeps a section within Slack's limit", () => {
    const text = fitLines(
      Array.from({ length: 10 }, () => 'x'.repeat(1000)),
      10,
    );
    assert.ok(text.length < 3000);
    assert.ok(text.endsWith('…and 8 more.'));
  });
});

describe('truncate', () => {
  it('leaves text within the limit as it is', () => {
    assert.equal(truncate('x'.repeat(20), 20), 'x'.repeat(20));
  });

  it('cuts at a line break when that keeps at least half the text', () => {
    const text = ['a'.repeat(30), 'b'.repeat(30), 'c'.repeat(30)].join('\n');
    assert.equal(truncate(text, 80), `${'a'.repeat(30)}\n${'b'.repeat(30)}\n${TRUNCATED}`);
  });

  // Each `max` puts the plain cut inside what the case names.
  for (const [what, text, max, kept] of [
    ['a link', 'see <https://example.com/a/long/path|the page> now', 22, 'see'],
    ['an entity', 'a &amp; b &amp; c &amp; d &amp; e and more', 36, 'a &amp; b &amp; c'],
    ['a code span', 'run `pip install a-long-name` now', 22, 'run'],
    ['bold text', 'plain *bold words here* end', 24, 'plain'],
    [
      'a surrogate pair',
      `${'x'.repeat(13)}${'\u{1F680}'.repeat(10)}`,
      32,
      `${'x'.repeat(13)}\u{1F680}\u{1F680}`,
    ],
  ] as const) {
    it(`does not cut inside ${what}`, () => {
      assert.equal(truncate(text, max), `${kept}${TRUNCATED}`);
    });
  }

  it('keeps a closed code span with * and a link with ` in its label', () => {
    const text = '`a*b` <https://x.example|`c`> *bold* tail of the line goes on';
    assert.equal(truncate(text, 55), `\`a*b\` <https://x.example|\`c\`> *bold* tail${TRUNCATED}`);
  });

  // Text built the way the scripts build it stays valid mrkdwn however it is cut.
  it('keeps escaped text valid wherever it cuts', () => {
    let seed = 7;
    const random = (below: number) => {
      seed = (seed * 1_103_515_245 + 12_345) % 2_147_483_648;
      return seed % below;
    };
    const pieces = ['a', ' ', '\n', '&', '<', '>', '*', '_', '`', '~', '@here', '\u{1F680}', '|'];
    const untrusted = () =>
      Array.from({ length: 1 + random(30) }, () => pieces[random(pieces.length)]).join('');
    for (let round = 0; round < 500; round += 1) {
      const lines = Array.from({ length: 1 + random(6) }, () => {
        const parts = [
          `*${escapeMrkdwn(untrusted())}*`,
          codeSpan(untrusted()),
          `<https://example.com/${round}|${escapeMrkdwn(untrusted()) || 'x'}>`,
          escapeMrkdwn(untrusted()),
        ];
        return parts.filter(() => random(2) === 0).join(' ') || 'x';
      });
      const text = lines.join('\n');
      validatePayload({ ...PAYLOAD, blocks: [section(text)] });
      const max = TRUNCATED.length + 2 + random(text.length);
      const cut = truncate(text, max);
      assert.ok(cut.length <= max, `${cut.length} > ${max}`);
      assert.ok(cut === text || cut.endsWith(TRUNCATED));
      if (cut !== TRUNCATED) {
        validatePayload({ ...PAYLOAD, blocks: [section(cut)] });
      }
    }
  });
});

const fields = (count: number, text = 'x') => ({
  type: 'section',
  fields: Array.from({ length: count }, () => ({ type: 'mrkdwn', text })),
});

/** Every text in a payload, top-level text first. */
function texts(payload: SlackPayload): string[] {
  return [
    payload.text,
    ...payload.blocks.flatMap((block) => {
      if (block.type === 'header') return [block.text.text];
      if (block.type === 'context') return block.elements.map((element) => element.text);
      return 'fields' in block ? block.fields.map((item) => item.text) : [block.text.text];
    }),
  ];
}

describe('validatePayload', () => {
  const withBlock = (block: unknown) => ({ ...PAYLOAD, blocks: [block] });

  it('takes every kind of block the scripts send, as it is', () => {
    const payload = {
      text: 'a &amp; b',
      blocks: [
        header(':rotating_light: Security alert'),
        section('*Title*\n• `pkg` 1.0 — <https://example.com/x|the advisory>'),
        fields(10),
        { type: 'context', elements: [{ type: 'mrkdwn', text: 'Branch `master`' }] },
      ],
      unfurl_links: false,
      unfurl_media: false,
    };
    assert.deepEqual(validatePayload(payload), payload);
  });

  it('takes 50 blocks', () => {
    const blocks = Array.from({ length: 50 }, () => section('x'));
    assert.equal(validatePayload({ ...PAYLOAD, blocks }).blocks.length, 50);
  });

  const longHeader = {
    type: 'header',
    text: { type: 'plain_text', text: 'h'.repeat(400), emoji: true },
  };
  const longContext = { type: 'context', elements: [{ type: 'mrkdwn', text: 'y'.repeat(3500) }] };
  for (const [what, payload, max] of [
    ['the top-level text', { ...PAYLOAD, text: 'x'.repeat(5000) }, 4000],
    ['a header', withBlock(longHeader), 150],
    ["a section's text", withBlock(section('line\n'.repeat(1000))), 3000],
    ['a field', withBlock(fields(2, 'x'.repeat(2500))), 2000],
    ['a context element', withBlock(longContext), 3000],
  ] as const) {
    it(`cuts ${what} to Slack's ${max} characters, with a marker`, () => {
      const cut = texts(validatePayload(payload)).filter((text) => text.endsWith(TRUNCATED));
      assert.equal(cut.length, what === 'a field' ? 2 : 1);
      for (const text of cut) {
        assert.ok(text.length <= max, `${text.length} characters`);
      }
    });
  }

  const refused: [string, unknown, string][] = [
    ['a payload that is not an object', [], 'the payload is not an object'],
    [
      'a key a webhook ignores',
      { ...PAYLOAD, channel: '#general' },
      'the payload has channel, which this poster does not send',
    ],
    ['no top-level text', { ...PAYLOAD, text: undefined }, 'text is not text, or is empty'],
    ['a blank top-level text', { ...PAYLOAD, text: ' \n' }, 'text is not text, or is empty'],
    ['unfurled links', { ...PAYLOAD, unfurl_links: true }, 'unfurl_links is not false'],
    ['no blocks', { ...PAYLOAD, blocks: [] }, 'blocks is not a list with at least one item'],
    [
      '51 blocks',
      { ...PAYLOAD, blocks: Array.from({ length: 51 }, () => section('x')) },
      'blocks has 51 items, and Slack takes at most 50',
    ],
    [
      'a block type it does not send',
      withBlock({ type: 'divider' }),
      'blocks[0].type is not header, section or context',
    ],
    [
      'a block_id',
      withBlock({ ...section('x'), block_id: 'a' }),
      'blocks[0] has block_id, which this poster does not send',
    ],
    [
      'a section with an accessory',
      withBlock({ ...section('x'), accessory: {} }),
      'blocks[0] has accessory, which this poster does not send',
    ],
    [
      'a mrkdwn header',
      withBlock({ type: 'header', text: { type: 'mrkdwn', text: 'x', emoji: true } }),
      'blocks[0].text.type is not "plain_text"',
    ],
    [
      'a header without emoji',
      withBlock({ type: 'header', text: { type: 'plain_text', text: 'x' } }),
      'blocks[0].text.emoji is not true',
    ],
    [
      'a header on two lines',
      withBlock({ type: 'header', text: { type: 'plain_text', text: 'a\nb', emoji: true } }),
      'blocks[0].text.text has a line break; a header is one line',
    ],
    ['an empty section', withBlock({ type: 'section' }), 'blocks[0] has neither text nor fields'],
    [
      'a section with text and fields',
      withBlock({ ...fields(1), text: { type: 'mrkdwn', text: 'x' } }),
      'blocks[0] has both text and fields',
    ],
    [
      '11 fields',
      withBlock(fields(11)),
      'blocks[0].fields has 11 items, and Slack takes at most 10',
    ],
    [
      'an empty field',
      withBlock(fields(1, '')),
      'blocks[0].fields[0].text is not text, or is empty',
    ],
    [
      'a plain_text field',
      withBlock({ type: 'section', fields: [{ type: 'plain_text', text: 'x' }] }),
      'blocks[0].fields[0].type is not "mrkdwn"',
    ],
    [
      '11 context elements',
      withBlock({
        type: 'context',
        elements: Array.from({ length: 11 }, () => ({ type: 'mrkdwn', text: 'x' })),
      }),
      'blocks[0].elements has 11 items, and Slack takes at most 10',
    ],
    [
      'an image in a context',
      withBlock({ type: 'context', elements: [{ type: 'image', image_url: 'https://x' }] }),
      'blocks[0].elements[0] has image_url, which this poster does not send',
    ],
    ['a raw <', withBlock(section('a < b')), 'blocks[0].text.text has a < or > outside a link'],
    ['a raw >', withBlock(section('> quoted')), 'blocks[0].text.text has a < or > outside a link'],
    [
      'a raw &',
      withBlock(section('a & b')),
      'blocks[0].text.text has an & that is not &amp;, &lt; or &gt;',
    ],
    [
      'a link that is not https',
      withBlock(section('<http://example.com|x>')),
      'blocks[0].text.text has a <…> that is not an https link',
    ],
    [
      'a channel ping',
      withBlock(section('<!channel> look')),
      'blocks[0].text.text has a <…> that is not an https link',
    ],
    [
      'a user mention',
      withBlock(section('<@U0123> look')),
      'blocks[0].text.text has a <…> that is not an https link',
    ],
    [
      'an @here',
      withBlock(section('look @here')),
      'blocks[0].text.text has @channel, @here or @everyone',
    ],
    [
      'a ping in the top-level text',
      { ...PAYLOAD, text: '<!here> look' },
      'text has a <…> that is not an https link',
    ],
  ];
  for (const [what, payload, problem] of refused) {
    it(`refuses ${what}`, () => {
      assert.throws(
        () => validatePayload(payload),
        (error: unknown) => {
          assert.ok(error instanceof SlackFormatError);
          assert.ok(
            error.message.startsWith(`The Slack message is not valid Block Kit: ${problem}`),
            error.message,
          );
          return true;
        },
      );
    });
  }

  it('never repeats the text in its error', () => {
    const secret = 'private-location & line';
    assert.throws(
      () => validatePayload(withBlock(section(secret))),
      (error: unknown) => error instanceof Error && !error.message.includes('private-location'),
    );
  });
});

describe('parseWebhookUrl', () => {
  it('takes a Slack incoming webhook', () => {
    assert.equal(parseWebhookUrl(WEBHOOK)?.href, WEBHOOK);
  });

  for (const raw of [
    'http://hooks.slack.com/services/T000/B000/x',
    'https://hooks.slack.com.evil.example/services/T000/B000/x',
    'https://evil.example/services/T000/B000/x',
    'https://user:pass@hooks.slack.com/services/T000/B000/x',
    'https://hooks.slack.com:8443/services/T000/B000/x',
    'https://hooks.slack.com/workflows/T000/x',
    'hooks.slack.com/services/T000/B000/x',
    'not a url',
  ]) {
    it(`refuses ${raw}`, () => {
      assert.equal(parseWebhookUrl(raw), null);
    });
  }
});

describe('postToSlack', () => {
  it('posts the payload as JSON, refusing redirects', async () => {
    const { posting, recorded } = post([new Response('ok')]);
    await posting;
    const [call] = recorded.calls;
    assert.equal(call?.url, WEBHOOK);
    assert.equal(call?.init.method, 'POST');
    assert.equal(call?.init.redirect, 'error');
    assert.deepEqual(posted(recorded), [PAYLOAD]);
  });

  it("fails at once on a 4xx, naming the secret and Slack's code", async () => {
    const { posting, recorded } = post([new Response('invalid_token', { status: 403 })]);
    await assert.rejects(posting, {
      name: 'SlackPostError',
      message: 'Slack answered 403 (invalid_token). Check the THE_SECRET secret.',
    });
    assert.equal(recorded.calls.length, 1);
  });

  it("does not repeat a body that is not one of Slack's codes", async () => {
    const { posting } = post([new Response(`<html>${WEBHOOK}</html>`, { status: 404 })]);
    await assert.rejects(posting, {
      name: 'SlackPostError',
      message: 'Slack answered 404. Check the THE_SECRET secret.',
    });
  });

  it('tries a 5xx three times, waiting 2 s then 4 s', async () => {
    const { posting, recorded } = post([new Response('', { status: 503 })]);
    await assert.rejects(posting, { message: 'Slack answered 503, after 3 attempts.' });
    assert.equal(recorded.calls.length, 3);
    assert.deepEqual(recorded.sleeps, [2000, 4000]);
  });

  it('waits as long as a 429 asks, up to its cap', async () => {
    const { posting, recorded } = post([
      new Response('', { status: 429, headers: { 'retry-after': '5' } }),
      new Response('', { status: 429, headers: { 'retry-after': '999' } }),
      new Response('ok'),
    ]);
    await posting;
    assert.deepEqual(recorded.sleeps, [5000, SLACK_MAX_RETRY_AFTER_MS]);
  });

  it("tries a network error again, naming only the error's name and code", async () => {
    const failure = new TypeError(`fetch failed for ${WEBHOOK}`, {
      cause: { code: 'ECONNRESET' },
    });
    const { posting, recorded } = post([failure]);
    await assert.rejects(posting, {
      message: 'the request to Slack failed: TypeError (ECONNRESET), after 3 attempts.',
    });
    assert.equal(recorded.calls.length, 3);
  });

  it("posts a text over Slack's limit cut, with the marker", async () => {
    const { posting, recorded } = post([new Response('ok')], {
      ...PAYLOAD,
      blocks: [section('line\n'.repeat(1000))],
    });
    await posting;
    const sent = posted(recorded)[0]?.blocks[0];
    assert.ok(sent?.type === 'section' && 'text' in sent);
    assert.ok(sent.text.text.length <= 3000);
    assert.ok(sent.text.text.endsWith(`line\n${TRUNCATED}`));
  });

  it('refuses a payload that is not valid Block Kit, posting nothing', async () => {
    const { posting, recorded } = post([new Response('ok')], {
      ...PAYLOAD,
      blocks: [section('<!here> a & b')],
    });
    await assert.rejects(posting, SlackFormatError);
    assert.equal(recorded.calls.length, 0);
  });

  it('says when Slack did not answer in time', async () => {
    const timeout = new DOMException('timed out', 'TimeoutError');
    await post([timeout, new Response('ok')]).posting;
    await assert.rejects(post([timeout]).posting, {
      message: 'Slack did not answer within 10 s, after 3 attempts.',
    });
  });
});

describe('runContext', () => {
  it('links the commit and the run', () => {
    const repoUrl = 'https://github.com/permitio/fastapi_websocket_pubsub';
    assert.deepEqual(runContext(RUNNER_ENV), {
      repo: 'permitio/fastapi_websocket_pubsub',
      branch: 'master',
      sha: RUNNER_ENV.GITHUB_SHA,
      repoUrl,
      runUrl: `${repoUrl}/actions/runs/42`,
      commitUrl: `${repoUrl}/commit/${RUNNER_ENV.GITHUB_SHA}`,
    });
  });

  for (const [name, value] of [
    ['GITHUB_SERVER_URL', 'http://github.com'],
    ['GITHUB_REPOSITORY', 'permitio/fastapi_websocket_pubsub/../x'],
    ['GITHUB_RUN_ID', '42; rm'],
    ['GITHUB_SHA', 'HEAD'],
    ['GITHUB_REF_NAME', ''],
  ] as const) {
    it(`refuses ${name}=${JSON.stringify(value)}`, () => {
      assert.throws(() => runContext({ ...RUNNER_ENV, [name]: value }), InputError);
    });
  }
});

describe('runStep', () => {
  const message = {
    payload: PAYLOAD,
    what: 'the test message',
    secretName: 'THE_SECRET',
    notConfigured: 'THE_SECRET is not set.',
  };

  it("posts the message to the secret's webhook", async () => {
    const { io, recorded } = recordingIo({ THE_SECRET: ` ${WEBHOOK} ` });
    assert.equal(await runStep(io, async () => message), 0);
    assert.equal(recorded.calls.length, 1);
    assert.deepEqual(recorded.lines, ['Posted the test message to Slack.']);
  });

  for (const [what, env] of [
    [
      "a fork's run",
      { GITHUB_REPOSITORY: 'someone/fastapi_websocket_pubsub', GITHUB_EVENT_NAME: 'schedule' },
    ],
    [
      "a pull request's run",
      { GITHUB_REPOSITORY: UPSTREAM_REPOSITORY, GITHUB_EVENT_NAME: 'pull_request' },
    ],
  ] as const) {
    it(`skips the post with a notice on ${what} without a webhook`, async () => {
      const { io, recorded } = recordingIo(env);
      assert.equal(await runStep(io, async () => message), 0);
      assert.deepEqual(recorded.lines, [
        '::notice title=Slack not configured::THE_SECRET is not set.',
      ]);
      assert.equal(recorded.calls.length, 0);
    });
  }

  for (const event of ['schedule', 'workflow_dispatch', 'release', '']) {
    const name = event === '' ? 'unnamed' : event;
    it(`fails without a webhook on the upstream repository's ${name} run`, async () => {
      const { io, recorded } = recordingIo({
        GITHUB_REPOSITORY: UPSTREAM_REPOSITORY,
        GITHUB_EVENT_NAME: event,
        THE_SECRET: ' ',
      });
      assert.equal(await runStep(io, async () => message), 1);
      assert.deepEqual(recorded.lines, [
        '::error title=Slack not configured::THE_SECRET is not set.',
      ]);
      assert.equal(recorded.calls.length, 0);
    });
  }

  it("fails on a webhook that is not Slack's, without printing it", async () => {
    const elsewhere = 'https://evil.example/services/T000/B000/planted';
    const { io, recorded } = recordingIo({ THE_SECRET: elsewhere });
    assert.equal(await runStep(io, async () => message), 1);
    assert.equal(recorded.calls.length, 0);
    assert.ok(!recorded.lines.join('\n').includes('evil.example'));
    assert.match(recorded.lines[0] ?? '', /^::error title=Slack post failed::THE_SECRET is not/u);
  });

  it('fails when Slack refuses the post, without printing the webhook', async () => {
    const { io, recorded } = recordingIo({ THE_SECRET: WEBHOOK }, [
      new Response('no_service', { status: 404 }),
    ]);
    assert.equal(await runStep(io, async () => message), 1);
    assert.deepEqual(recorded.lines, [
      '::error title=Slack post failed::Slack answered 404 (no_service). ' +
        'Check the THE_SECRET secret.',
    ]);
  });

  it('exits 2 on an input it cannot use', async () => {
    const { io, recorded } = recordingIo({ THE_SECRET: WEBHOOK });
    const status = await runStep(io, async () => {
      throw new InputError('X is not set.\nsecond line');
    });
    assert.equal(status, 2);
    assert.deepEqual(recorded.lines, [
      '::error title=Slack message not built::X is not set.%0Asecond line',
    ]);
    assert.equal(recorded.calls.length, 0);
  });

  it('exits 2 on a message that is not valid Block Kit, posting nothing', async () => {
    const { io, recorded } = recordingIo({ THE_SECRET: WEBHOOK });
    const invalid = { ...message, payload: { ...PAYLOAD, blocks: [section('a < b')] } };
    assert.equal(await runStep(io, async () => invalid), 2);
    assert.deepEqual(recorded.lines, [
      '::error title=Slack message not built::The Slack message is not valid Block Kit: ' +
        'blocks[0].text.text has a < or > outside a link; escape it as &lt; or &gt;.',
    ]);
    assert.equal(recorded.calls.length, 0);
  });

  it('logs why there is nothing to post, and posts nothing', async () => {
    const { io, recorded } = recordingIo({ THE_SECRET: WEBHOOK });
    assert.equal(await runStep(io, async () => ({ nothing: 'Nothing found.' })), 0);
    assert.deepEqual(recorded.lines, ['Nothing found.']);
    assert.equal(recorded.calls.length, 0);
  });
});
