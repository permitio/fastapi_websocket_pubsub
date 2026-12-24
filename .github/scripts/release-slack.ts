// The notify job of release.yml runs this after every release attempt.
import {
  codeSpan,
  contextBlock,
  ended,
  type Env,
  escapeMrkdwn,
  header,
  InputError,
  type Io,
  jobResult,
  type Message,
  processIo,
  required,
  runContext,
  runStep,
  section,
  type SlackPayload,
} from '#ci/slack.ts';

export const SECRET_NAME = 'PERMITIO_RND_SLACK_WEBHOOK_URL';
const PACKAGE = 'fastapi-websocket-pubsub';
const REGISTRY_URL = `https://pypi.org/project/${PACKAGE}`;

export const RELEASE_JOBS = [
  { name: 'Build and test', variable: 'CANDIDATE_RESULT' },
  { name: 'Publish to PyPI', variable: 'PUBLISH_RESULT' },
  { name: 'Verify PyPI package', variable: 'VERIFY_RESULT' },
] as const;

/** Build the release announcement or list the gates that prevented completion. */
export function buildReleasePayload(env: Env): SlackPayload {
  const context = runContext(env);
  const tag = required(env, 'RELEASE_TAG');
  const url = required(env, 'RELEASE_URL');
  const releaseUrl = `${context.repoUrl}/releases/tag/${encodeURIComponent(tag)}`;
  if (url !== releaseUrl) {
    throw new InputError('RELEASE_URL must link to a release in this repository.');
  }
  const title = escapeMrkdwn(env['RELEASE_NAME'] || tag, 150) || 'View release';
  const link = `<${url}|${title}>`;
  const jobs = RELEASE_JOBS.map(({ name, variable }) => ({
    name,
    result: jobResult(env, variable),
  }));
  const failed = jobs.filter(({ result }) => result !== 'success');
  if (failed.length > 0) {
    const reason = failed.map(({ name, result }) => `${name} ${ended(result)}`).join('. ');
    const lines = jobs.map(
      ({ name, result }) =>
        `${result === 'success' ? ':white_check_mark:' : ':x:'} ${name} ${ended(result)}`,
    );
    const checkRegistry = env['PUBLISH_RESULT'] !== 'skipped';
    const advice = checkRegistry
      ? `\nCheck <${REGISTRY_URL}|PyPI> before retrying. Upload may have finished.`
      : '';
    return {
      text: `:x: Release failed for ${codeSpan(context.repo)} ${escapeMrkdwn(tag)}. ${reason}.`,
      blocks: [
        header(`:x: Release failed for ${context.repo} ${tag}`),
        section(`${link}\n${lines.join('\n')}${advice}`),
        contextBlock(context),
      ],
      unfurl_links: false,
      unfurl_media: false,
    };
  }

  const version = tag.replace(/^v/u, '');
  if (
    required(env, 'RELEASE_PRERELEASE') !== 'false' ||
    !/^(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2}$/u.test(version)
  ) {
    throw new InputError('A published package must have a stable X.Y.Z or vX.Y.Z tag.');
  }
  const project = `<${REGISTRY_URL}/${version}/|${PACKAGE} ${version}>`;
  const text = `:rocket: Release ${version} of ${codeSpan(context.repo)} published on PyPI.`;
  return {
    text,
    blocks: [section(`${text}\n${project} · ${link}`), contextBlock(context)],
    unfurl_links: false,
    unfurl_media: false,
  };
}

/** Post only via the configured release webhook. See runStep for exit codes. */
export async function main(io: Io): Promise<number> {
  return runStep(io, async (): Promise<Message> => ({
    payload: buildReleasePayload(io.env),
    secretName: SECRET_NAME,
    what: 'the release outcome',
    notConfigured: `Set ${SECRET_NAME} to post release outcomes.`,
  }));
}

if (import.meta.main) {
  process.exitCode = await main(processIo());
}
