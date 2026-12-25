/** Safe DingTalk document/image attachment downloader for JD intake. */
import fs from 'node:fs';
import path from 'node:path';
import { randomUUID } from 'node:crypto';

export const MAX_DOCUMENT_BYTES = 15 * 1024 * 1024;
const DOCUMENT_DOWNLOAD_DEADLINE_MS = 30_000;
const DINGTALK_MEDIA = 'https://api.dingtalk.com/v1.0/robot/messageFiles/download';
const MEDIA_SUFFIXES = ['dingtalk.com', 'alicdn.com', 'aliyuncs.com', 'alimediafile.com', 'dingtalkapps.com'];
const DOC_TYPES = new Set(['file', 'picture']);
const ALLOWED_EXTENSIONS = new Set(['.pdf', '.docx', '.doc', '.txt', '.md', '.png', '.jpg', '.jpeg', '.webp', '.bmp']);

class FileIntakeError extends Error {
  constructor(code) {
    super(code);
    this.code = code;
  }
}

function parseUrl(value, code) {
  if (typeof value !== 'string') throw new FileIntakeError(code);
  try {
    return new URL(value);
  } catch {
    throw new FileIntakeError(code);
  }
}

function asObject(value) {
  if (typeof value === 'string' && value.length <= 32_768) {
    try { value = JSON.parse(value); } catch { return {}; }
  }
  return value && typeof value === 'object' && !Array.isArray(value) ? value : {};
}

function trustedMediaUrl(rawUrl) {
  const code = 'DOC_MEDIA_INVALID';
  const url = parseUrl(rawUrl, code);
  const trusted = MEDIA_SUFFIXES.some(suffix => url.hostname === suffix || url.hostname.endsWith(`.${suffix}`));
  if (!trusted || url.username || url.password || url.port || url.hash ||
      (url.protocol !== 'http:' && url.protocol !== 'https:')) {
    throw new FileIntakeError(code);
  }
  url.protocol = 'https:';
  return url;
}

async function readBody(response, maxBytes, errorCode) {
  if (!response.ok || !response.body || Number(response.headers.get('content-length')) > maxBytes) {
    void response.body?.cancel().catch(() => {});
    throw new FileIntakeError(errorCode);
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
        throw new FileIntakeError(errorCode);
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
    throw new FileIntakeError(errorCode);
  }
}

async function waitForToken(accessToken, signal) {
  signal.throwIfAborted();
  let onAbort;
  try {
    const deadline = new Promise((_, reject) => {
      onAbort = () => reject(new FileIntakeError('DOC_DOWNLOAD_FAILED'));
      signal.addEventListener('abort', onAbort, { once: true });
    });
    return await Promise.race([accessToken(), deadline]);
  } finally {
    signal.removeEventListener('abort', onAbort);
  }
}

function extractDocumentMeta(envelope) {
  const raw = asObject(envelope?.raw);
  const typeCandidates = [envelope?.messageType, raw.msgtype, raw.messageType]
    .map(v => (typeof v === 'string' ? v.trim().toLowerCase() : ''))
    .filter(Boolean);
  const content = asObject(raw.content);
  const fileObj = asObject(raw.file);
  const picObj = asObject(raw.picture);
  const candidates = [content, fileObj, picObj, raw];

  let downloadCode = candidates
    .map(obj => obj.downloadCode || obj.pictureDownloadCode)
    .find(v => typeof v === 'string' && v.trim())?.trim() || '';
  let fileName = candidates
    .map(obj => obj.fileName || obj.filename || obj.name)
    .find(v => typeof v === 'string' && v.trim())?.trim() || '';
  let detectedType = typeCandidates.find(t => DOC_TYPES.has(t)) || '';

  if (!downloadCode && typeCandidates.includes('richtext')) {
    const items = Array.isArray(content.richText) ? content.richText : [];
    for (const item of items) {
      if (!item || typeof item !== 'object') continue;
      const code = item.downloadCode || item.pictureDownloadCode;
      if (typeof code === 'string' && code.trim()) {
        downloadCode = code.trim();
        fileName = fileName || String(item.fileName || item.filename || '').trim();
        detectedType = String(item.type || '').toLowerCase() === 'picture' ? 'picture' : 'file';
        break;
      }
    }
  }

  return { downloadCode, fileName, messageType: detectedType || 'file' };
}

export function isDingTalkDocument(envelope) {
  const raw = asObject(envelope?.raw);
  const types = [envelope?.messageType, raw.msgtype, raw.messageType]
    .map(v => (typeof v === 'string' ? v.trim().toLowerCase() : ''));
  if (types.some(t => DOC_TYPES.has(t))) return true;
  if (types.includes('richtext')) {
    return Boolean(extractDocumentMeta(envelope).downloadCode);
  }
  return false;
}

function safeExtension(fileName, messageType) {
  const ext = path.extname(path.basename(String(fileName || ''))).toLowerCase();
  if (ALLOWED_EXTENSIONS.has(ext)) return ext;
  return messageType === 'picture' ? '.png' : '.txt';
}

export async function resolveDingTalkDocument(envelope, {
  env = process.env,
  accessToken,
  downloadDir,
  fetchImpl = globalThis.fetch,
}) {
  const robotCode = String(env.DINGTALK_CLIENT_ID || '').trim();
  const meta = extractDocumentMeta(envelope);
  if (!robotCode || !meta.downloadCode || meta.downloadCode.length > 4096) {
    throw new FileIntakeError('DOC_MEDIA_INVALID');
  }
  if (!downloadDir) {
    throw new FileIntakeError('DOC_DOWNLOAD_DIR_MISSING');
  }

  const signal = AbortSignal.timeout(DOCUMENT_DOWNLOAD_DEADLINE_MS);
  let bytes;
  try {
    const token = await waitForToken(accessToken, signal);
    if (typeof token !== 'string' || !token) throw new FileIntakeError('DOC_DOWNLOAD_FAILED');
    const resp = await fetchImpl(DINGTALK_MEDIA, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'x-acs-dingtalk-access-token': token,
      },
      body: JSON.stringify({ downloadCode: meta.downloadCode, robotCode }),
      redirect: 'error',
      signal,
    });
    const body = await readJson(resp, 'DOC_DOWNLOAD_FAILED');
    if (body?.success === false || (body?.errcode != null && String(body.errcode) !== '0')) {
      throw new FileIntakeError('DOC_DOWNLOAD_FAILED');
    }
    const url = trustedMediaUrl(body?.downloadUrl);
    const fileResp = await fetchImpl(url, { redirect: 'error', signal });
    bytes = await readBody(fileResp, MAX_DOCUMENT_BYTES, 'DOC_MEDIA_INVALID');
  } catch (error) {
    if (error instanceof FileIntakeError) throw error;
    throw new FileIntakeError('DOC_DOWNLOAD_FAILED');
  }

  if (!bytes || !bytes.byteLength) {
    throw new FileIntakeError('DOC_MEDIA_INVALID');
  }

  const ext = safeExtension(meta.fileName, meta.messageType);
  const originalFilename = path.basename(meta.fileName || `jd_${Date.now()}${ext}`);
  fs.mkdirSync(downloadDir, { recursive: true, mode: 0o700 });
  const targetPath = path.join(downloadDir, `${Date.now()}-${randomUUID().slice(0, 8)}${ext}`);
  fs.writeFileSync(targetPath, bytes, { mode: 0o600 });

  return {
    filePath: targetPath,
    originalFilename,
    messageType: meta.messageType,
  };
}
