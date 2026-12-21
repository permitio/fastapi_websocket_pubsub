import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { join } from 'node:path';
import { describe, it } from 'node:test';

import { FALLBACK, workflowJobs } from '#ci/run-failed-step.ts';
import { buildPreviews, MESSAGES } from '#ci/slack-previews.ts';
import { escapeMrkdwn, TRUNCATED, validatePayload } from '#ci/slack.ts';

const previews = await buildPreviews();
const planted = '<!channel> @here <https://evil.invalid|ping> *bold*';
const notifier = /\bnode \.github\/scripts\/[\w-]+-slack\.ts\b/u;
const ALWAYS = /^\$\{\{\s*always\(\)/u;
const root = join(import.meta.dirname, '..', '..');

const git = (...args: string[]) => execFileSync('git', args, { cwd: root, encoding: 'utf8' });

describe('Slack previews', () => {
  for (const { message, name, payload, when } of previews) {
    it(`${message}--${name} fits in Block Kit without truncation`, () => {
      assert.match(when, /\S/u);
      if (payload === null) return;
      assert.deepEqual(validatePayload(payload), payload);
      const text = JSON.stringify(payload);
      assert.ok(!text.includes(TRUNCATED));
      assert.doesNotMatch(
        text,
        /\b(?:ended|result:|job|step) (?:success|failure|cancelled|skipped)\b/u,
      );
    });
  }

  for (const message of MESSAGES) {
    it(`${message.name} covers fallback and escapes untrusted text in its worst case`, () => {
      const cases = previews.filter((preview) => preview.message === message.name);
      assert.equal(new Set(cases.map((entry) => entry.name)).size, cases.length);
      assert.ok(cases.find((entry) => entry.name === 'fallback')?.payload);
      const worst = cases.find((entry) => entry.name === 'worst-case')?.payload;
      assert.ok(worst);
      const blocks = worst.blocks.filter((block) => block.type !== 'header');
      const text = JSON.stringify([worst.text, ...blocks]);
      assert.ok(text.includes(escapeMrkdwn(planted)), text);
      assert.doesNotMatch(text, /<!channel>|@here|<https:\/\/evil\.invalid/u);
      assert.doesNotMatch(text.replaceAll(/`[^`]*`/gu, ''), /\*bold\*/u);
    });
  }

  it('covers each notifier and checks the workflow fallback and webhook', async () => {
    const scripts: string[] = [];
    const fallbacks: string[] = [];
    for await (const { workflow, job, spec, steps } of workflowJobs()) {
      const target = `${workflow}#${job}`;
      const post = steps.find((step) => notifier.test(step.run ?? ''));
      const last = steps.at(-1);
      for (const step of steps) {
        assert.ok(!step.uses?.startsWith('slackapi/slack-github-action@'), target);
        if (step.name === FALLBACK) fallbacks.push(target);
      }
      if (!post) continue;
      scripts.push(target);
      assert.match(spec.if ?? '', ALWAYS, target);
      for (const step of steps) assert.match(step.if ?? '', ALWAYS, target);
      assert.ok(!spec['continue-on-error'] && !post['continue-on-error'], target);
      assert.equal(post.id, 'post', target);
      assert.equal(last?.name, FALLBACK, target);
      assert.equal(last.if, "${{ always() && steps.post.outcome != 'success' }}", target);
      assert.ok(!last['continue-on-error'], target);
      const secret =
        workflow === 'security.yml'
          ? 'PERMITIO_SECURITY_ALERTS_SLACK_WEBHOOK_URL'
          : 'PERMITIO_RND_SLACK_WEBHOOK_URL';
      const expression = `\${{ secrets.${secret} }}`;
      assert.equal(post.env?.[secret], expression, target);
      assert.equal(last.env?.['WEBHOOK'], expression, target);
      assert.equal(last.env?.['SECRET_NAME'], secret, target);
    }
    const jobs = MESSAGES.map(({ workflow, job }) => `${workflow}#${job}`).toSorted();
    assert.deepEqual(scripts.toSorted(), jobs);
    assert.deepEqual(fallbacks.toSorted(), jobs);
  });

  it('ignores previews and rejects tracked output in any slack-previews directory', () => {
    const sample = '.github/scripts/slack-previews/sample.json';
    assert.equal(git('check-ignore', '--no-index', sample).trim(), sample);
    assert.equal(git('ls-files', '--', ':(glob)**/slack-previews/**'), '');
  });
});
