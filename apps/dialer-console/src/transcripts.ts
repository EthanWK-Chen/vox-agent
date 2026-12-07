import type { Room } from 'livekit-client';

export type Transcript = {
  key: string;
  caller: boolean;
  text: string;
  final: boolean;
  streamOrder: number;
};

export function receiveTranscripts(room: Room, signal: AbortSignal, update: (segment: Transcript) => void) {
  let streamOrder = 0;

  room.registerTextStreamHandler('lk.transcription', async (reader, { identity }) => {
    const attributes = reader.info.attributes;
    const key = JSON.stringify([identity, attributes?.['lk.segment_id'] || reader.info.id]);
    const segment = { key, caller: identity.startsWith('caller-'), streamOrder: ++streamOrder };
    const finalAtStart = attributes?.['lk.transcription_final'] === 'true';
    let text = '';

    try {
      for await (const chunk of reader.withAbortSignal(signal)) {
        text += chunk;
        if (!signal.aborted && !finalAtStart && text.trim()) {
          update({ ...segment, text, final: false });
        }
      }
    } catch {
      // An interrupted stream can be replaced by a later update for the same segment.
      return;
    }

    // Agent streams can mark a segment final in their closing trailer.
    if (!signal.aborted && text.trim() && reader.info.attributes?.['lk.transcription_final'] === 'true') {
      update({ ...segment, text, final: true });
    }
  });
}

export function upsertTranscript(segments: Map<string, Transcript>, segment: Transcript) {
  const previous = segments.get(segment.key);
  if (previous?.final || (previous && !segment.final && previous.streamOrder > segment.streamOrder)) {
    return segments;
  }
  return new Map(segments).set(segment.key, segment);
}
