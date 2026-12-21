import { mkdir, writeFile } from 'node:fs/promises';
import { join } from 'node:path';

import { RELEASE_PREVIEWS } from '#ci/release-previews.ts';
import { SECURITY_PREVIEWS } from '#ci/security-previews.ts';
import { posted, recordingIo } from '#ci/slack-testing.ts';
import { type Io, type SlackPayload, validatePayload } from '#ci/slack.ts';

export interface MessagePreview {
  readonly name: string;
  readonly workflow: string;
  readonly job: string;
  readonly cases: readonly {
    readonly name: string;
    readonly when: string;
    readonly env: Readonly<Record<string, string>>;
    readonly run: (io: Io) => Promise<number>;
    readonly expectCode?: number;
  }[];
}

export const MESSAGES: readonly MessagePreview[] = [...SECURITY_PREVIEWS, ...RELEASE_PREVIEWS];

interface Preview {
  readonly message: string;
  readonly name: string;
  readonly when: string;
  readonly payload: SlackPayload | null;
}

/** Render each notification through its real entry point without contacting Slack. */
export async function buildPreviews(): Promise<Preview[]> {
  const previews: Preview[] = [];
  for (const message of MESSAGES) {
    for (const entry of message.cases) {
      const { io, recorded } = recordingIo(entry.env);
      const code = await entry.run(io);
      const payloads = posted(recorded);
      if (code !== (entry.expectCode ?? 0) || payloads.length > 1) {
        const trace = recorded.lines.join(' | ');
        const id = `${message.name}--${entry.name}`;
        throw new Error(`${id}: exit ${code}, ${payloads.length} posts. ${trace}`);
      }
      previews.push({
        message: message.name,
        name: entry.name,
        when: entry.when,
        payload: payloads[0] ?? null,
      });
    }
  }
  return previews;
}

if (import.meta.main) {
  const dir = join(import.meta.dirname, 'slack-previews');
  await mkdir(dir, { recursive: true });
  for (const preview of await buildPreviews()) {
    const file = `${preview.message}--${preview.name}.json`;
    const { payload } = preview;
    let link = 'No post';
    if (payload) {
      const { blocks } = validatePayload(payload);
      const data = encodeURIComponent(JSON.stringify({ blocks }));
      link = `https://app.slack.com/block-kit-builder#${data}`;
    }
    await writeFile(join(dir, file), `${JSON.stringify(preview, null, 2)}\n`);
    console.log(`${file}: ${link}`);
  }
}
