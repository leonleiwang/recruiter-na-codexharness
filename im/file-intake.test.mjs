import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

import {
  MAX_DOCUMENT_BYTES,
  isDingTalkDocument,
  resolveDingTalkDocument,
} from './file-intake.mjs';

function makeStream(buf) {
  return new ReadableStream({
    start(controller) {
      controller.enqueue(buf);
      controller.close();
    },
  });
}

test('isDingTalkDocument detects file, picture, and richText attachments only', () => {
  assert.equal(isDingTalkDocument({ messageType: 'file', raw: { msgtype: 'file', content: { downloadCode: 'abc' } } }), true);
  assert.equal(isDingTalkDocument({ messageType: 'picture', raw: { msgtype: 'picture', content: { pictureDownloadCode: 'pic' } } }), true);
  assert.equal(isDingTalkDocument({ messageType: 'richText', raw: { msgtype: 'richText', content: { richText: [{ type: 'picture', downloadCode: 'r1' }] } } }), true);
  assert.equal(isDingTalkDocument({ messageType: 'text', raw: { msgtype: 'text', text: { content: '你好' } } }), false);
  assert.equal(isDingTalkDocument({ messageType: 'audio', raw: { msgtype: 'audio' } }), false);
});

test('resolveDingTalkDocument downloads trusted DingTalk file safely to temp dir', async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'rn-file-intake-'));
  try {
    const content = Buffer.from('岗位名称：测试工程师\n1. 本科及以上学历。', 'utf8');
    const seenUrls = [];
    const result = await resolveDingTalkDocument(
      {
        messageType: 'file',
        raw: {
          msgtype: 'file',
          content: { downloadCode: 'dl-code-123', fileName: '测试工程师JD.txt' },
        },
      },
      {
        env: { DINGTALK_CLIENT_ID: 'robot-1' },
        accessToken: async () => 'secret-token-xyz',
        downloadDir: tmpDir,
        fetchImpl: async (url) => {
          seenUrls.push(String(url));
          if (String(url).includes('/messageFiles/download')) {
            return {
              ok: true,
              headers: new Headers({ 'content-length': '80' }),
              body: makeStream(Buffer.from(JSON.stringify({
                errcode: 0,
                downloadUrl: 'http://cdn.dingtalk.com/signed/jd.txt?token=abc',
              }))),
            };
          }
          return {
            ok: true,
            headers: new Headers({ 'content-length': String(content.byteLength) }),
            body: makeStream(content),
          };
        },
      },
    );
    assert.equal(result.originalFilename, '测试工程师JD.txt');
    assert.equal(result.messageType, 'file');
    assert.ok(result.filePath.endsWith('.txt'));
    assert.equal(fs.readFileSync(result.filePath, 'utf8'), content.toString('utf8'));
    assert.equal(seenUrls[1].startsWith('https://cdn.dingtalk.com/'), true);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('resolveDingTalkDocument rejects untrusted download host and oversized payloads', async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'rn-file-intake-err-'));
  try {
    await assert.rejects(
      () => resolveDingTalkDocument(
        { messageType: 'file', raw: { msgtype: 'file', content: { downloadCode: 'x', fileName: 'a.pdf' } } },
        {
          env: { DINGTALK_CLIENT_ID: 'robot-1' },
          accessToken: async () => 'tok',
          downloadDir: tmpDir,
          fetchImpl: async () => ({
            ok: true,
            headers: new Headers(),
            body: makeStream(Buffer.from(JSON.stringify({ downloadUrl: 'https://evil.example.com/a.pdf' }))),
          }),
        },
      ),
      (err) => err.code === 'DOC_MEDIA_INVALID' && !err.message.includes('evil.example.com'),
    );

    await assert.rejects(
      () => resolveDingTalkDocument(
        { messageType: 'file', raw: { msgtype: 'file', content: { downloadCode: 'x', fileName: 'big.pdf' } } },
        {
          env: { DINGTALK_CLIENT_ID: 'robot-1' },
          accessToken: async () => 'tok',
          downloadDir: tmpDir,
          fetchImpl: async (url) => {
            if (String(url).includes('/messageFiles/download')) {
              return {
                ok: true,
                headers: new Headers(),
                body: makeStream(Buffer.from(JSON.stringify({ downloadUrl: 'https://cdn.dingtalk.com/big.pdf' }))),
              };
            }
            return {
              ok: true,
              headers: new Headers({ 'content-length': String(MAX_DOCUMENT_BYTES + 10) }),
              body: makeStream(Buffer.from('x')),
            };
          },
        },
      ),
      (err) => err.code === 'DOC_MEDIA_INVALID',
    );
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
