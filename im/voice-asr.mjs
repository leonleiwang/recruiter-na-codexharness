/** Owner-scoped voice input for the authenticated DingTalk Stream bridge. */
export const MAX_AUDIO_BYTES = 5 * 1024 * 1024;
const MAX_AUDIO_SECONDS = 60;
const MAX_TRANSCRIPT_CHARS = 8000;
const VOICE_DEADLINE_MS = 35_000;
const MODEL = 'qwen-audio-3.1-asr-flash';
const AUDIO_TYPES = new Set(['audio', 'voice']);
const DINGTALK_MEDIA = 'https://api.dingtalk.com/v1.0/robot/messageFiles/download';
const MEDIA_SUFFIXES = ['dingtalk.com', 'alicdn.com', 'aliyuncs.com', 'alimediafile.com', 'dingtalkapps.com'];

class VoiceInputError extends Error {
  constructor(code) {
    super(code);
    this.code = code;
  }
}

export function asrSettings(env = process.env) {
  const keyName = env.RECRUITER_ASR_API_KEY_ENV;
  const llmKeyName = env.RECRUITER_LLM_API_KEY_ENV;
  return {
    endpoint: env.RECRUITER_ASR_ENDPOINT || '',
    apiKey: (keyName
      ? env[keyName]
      : env.RECRUITER_ASR_API_KEY || env.RECRUITER_LLM_API_KEY || (llmKeyName && env[llmKeyName])) || '',
    model: env.RECRUITER_ASR_MODEL || MODEL,
  };
}

function parseUrl(value, code) {
  if (typeof value !== 'string') throw new VoiceInputError(code);
  try {
    return new URL(value);
  } catch {
    throw new VoiceInputError(code);
  }
}

function asrEndpoint(endpoint, apiKey) {
  const code = 'VOICE_CONFIG_INVALID';
  const url = parseUrl(endpoint, code);
  if (!apiKey?.trim() || url.protocol !== 'https:' || !url.hostname.endsWith('.maas.aliyuncs.com') ||
      url.username || url.password || url.port || url.search || url.hash ||
      !url.pathname.endsWith('/multimodal-generation/generation')) {
    throw new VoiceInputError(code);
  }
  return url;
}

function audioFormat(audio) {
  const has = (text, offset = 0) => audio.subarray(offset, offset + text.length).toString('ascii') === text;
  if (has('RIFF') && has('WAVE', 8)) return ['wav', 'audio/wav'];
  if (has('#!AMR')) return ['amr', 'audio/amr'];
  if (has('OggS')) return ['opus', 'audio/opus'];
  if (has('ID3') || (audio[0] === 0xff && [0xfb, 0xf3, 0xf2].includes(audio[1]))) return ['mp3', 'audio/mpeg'];
  if (has('ftyp', 4)) return ['m4a', 'audio/mp4'];
  throw new VoiceInputError('VOICE_MEDIA_INVALID');
}

async function readBody(response, maxBytes, errorCode) {
  if (!response.ok || !response.body || Number(response.headers.get('content-length')) > maxBytes) {
    void response.body?.cancel().catch(() => {});
    throw new VoiceInputError(errorCode);
  }
  const chunks = [];
  const reader = response.body.getReader();
  let total = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) return Buffer.concat(chunks, total);
      total += value.byteLength;
      if (total > maxBytes) {
        void reader.cancel().catch(() => {});
        throw new VoiceInputError(errorCode);
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
}

async function readJson(response, errorCode) {
  try {
    return JSON.parse((await readBody(response, 64 * 1024, errorCode)).toString('utf8'));
  } catch {
    throw new VoiceInputError(errorCode);
  }
}

/** Speak-to-text for a bounded clip. Provider credentials stay server-side. */
export async function transcribeAudio(audio, {
  endpoint, apiKey, model = MODEL, signal, fetchImpl = globalThis.fetch,
}) {
  if (!(audio instanceof Uint8Array) || !audio.byteLength || audio.byteLength > MAX_AUDIO_BYTES) {
    throw new VoiceInputError('VOICE_MEDIA_INVALID');
  }
  const deadline = signal
    ? AbortSignal.any([signal, AbortSignal.timeout(25_000)])
    : AbortSignal.timeout(25_000);
  const url = asrEndpoint(endpoint, apiKey);
  const bytes = Buffer.from(audio.buffer, audio.byteOffset, audio.byteLength);
  const [format, type] = audioFormat(bytes);
  const data = `data:${type};base64,${bytes.toString('base64')}`;
  const payload = {
    model,
    input: { messages: [{ role: 'user', content: [{ type: 'input_audio', input_audio: { data } }] }] },
    parameters: { format },
  };
  try {
    const response = await fetchImpl(url, {
      method: 'POST',
      headers: { Authorization: `Bearer ${apiKey}`, 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      redirect: 'error',
      signal: deadline,
    });
    const body = await readJson(response, 'VOICE_ASR_FAILED');
    deadline.throwIfAborted();
    const text = body?.output?.output?.sentence?.text || body?.output?.text;
    if (typeof text === 'string' && text.trim() && text.length <= MAX_TRANSCRIPT_CHARS && !text.includes('\0')) {
      return text.trim();
    }
  } catch {
    // Provider body, signed media URL and transcript never belong in logs.
    throw new VoiceInputError('VOICE_ASR_FAILED');
  }
  throw new VoiceInputError('VOICE_ASR_EMPTY');
}

function object(value) {
  if (typeof value === 'string' && value.length <= 16_384) {
    try { value = JSON.parse(value); } catch { return {}; }
  }
  return value && typeof value === 'object' && !Array.isArray(value) ? value : {};
}

export function isDingTalkVoice(envelope) {
  return [envelope?.messageType, envelope?.raw?.msgtype, envelope?.raw?.messageType]
    .some(value => typeof value === 'string' && AUDIO_TYPES.has(value.trim().toLowerCase()));
}

function mediaMetadata(raw, robotCode) {
  const fields = [object(raw.content), object(raw.voice), object(raw.audio), raw];
  const downloadCode = fields.map(x => x.downloadCode).find(x => typeof x === 'string' && x.trim())?.trim();
  const duration = fields.map(x => x.duration).find(x => x !== undefined && x !== null && x !== '');
  if (!robotCode || (raw.robotCode && raw.robotCode !== robotCode) || !downloadCode || downloadCode.length > 4096 ||
      (duration !== undefined && (!/^\d+$/.test(String(duration)) || Number(duration) > MAX_AUDIO_SECONDS))) {
    throw new VoiceInputError('VOICE_MEDIA_INVALID');
  }
  return { downloadCode, robotCode };
}

function trustedMediaUrl(rawUrl) {
  const code = 'VOICE_MEDIA_INVALID';
  const url = parseUrl(rawUrl, code);
  const trusted = MEDIA_SUFFIXES.some(suffix => url.hostname === suffix || url.hostname.endsWith(`.${suffix}`));
  if (!trusted || url.username || url.password || url.port || url.hash ||
      (url.protocol !== 'http:' && url.protocol !== 'https:')) throw new VoiceInputError(code);
  // A signed media URL can arrive as HTTP. Upgrade before calling fetch.
  url.protocol = 'https:';
  return url;
}

async function waitForToken(accessToken, signal) {
  signal.throwIfAborted();
  let onAbort;
  try {
    const deadline = new Promise((_, reject) => {
      onAbort = () => reject(new VoiceInputError('VOICE_DOWNLOAD_FAILED'));
      signal.addEventListener('abort', onAbort, { once: true });
    });
    return await Promise.race([accessToken(), deadline]);
  } finally {
    signal.removeEventListener('abort', onAbort);
  }
}

export async function resolveDingTalkVoice(envelope, {
  env = process.env, accessToken, fetchImpl = globalThis.fetch,
}) {
  const pilots = (env.RECRUITER_ASR_PILOT_OWNERS || '').split(',').map(value => value.trim()).filter(Boolean);
  if (envelope.chatType !== 'p2p' || envelope.metadata?.transport !== 'stream-bot' ||
      !isDingTalkVoice(envelope) || !pilots.includes(envelope.senderId)) {
    throw new VoiceInputError('VOICE_PILOT_DENIED');
  }
  const settings = asrSettings(env);
  asrEndpoint(settings.endpoint, settings.apiKey);
  const media = mediaMetadata(object(envelope.raw), env.DINGTALK_CLIENT_ID);
  const signal = AbortSignal.timeout(VOICE_DEADLINE_MS);
  let audio;
  try {
    const token = await waitForToken(accessToken, signal);
    if (typeof token !== 'string' || !token) throw new VoiceInputError('VOICE_DOWNLOAD_FAILED');
    const response = await fetchImpl(DINGTALK_MEDIA, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'x-acs-dingtalk-access-token': token },
      body: JSON.stringify(media),
      redirect: 'error',
      signal,
    });
    const body = await readJson(response, 'VOICE_DOWNLOAD_FAILED');
    if (body?.success === false || (body?.errcode != null && String(body.errcode) !== '0')) {
      throw new VoiceInputError('VOICE_DOWNLOAD_FAILED');
    }
    const url = trustedMediaUrl(body?.downloadUrl);
    const file = await fetchImpl(url, { redirect: 'error', signal });
    audio = await readBody(file, MAX_AUDIO_BYTES, 'VOICE_MEDIA_INVALID');
  } catch (error) {
    if (error instanceof VoiceInputError) throw error;
    throw new VoiceInputError('VOICE_DOWNLOAD_FAILED');
  }
  return transcribeAudio(audio, { ...settings, fetchImpl, signal });
}
