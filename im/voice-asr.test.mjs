import assert from 'node:assert/strict';
import test from 'node:test';
import { asrSettings, isDingTalkVoice, resolveDingTalkVoice, transcribeAudio } from './voice-asr.mjs';

const endpoint = 'https://workspace.maas.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation';
const mediaUrl = 'http://example.oss-cn-hangzhou.aliyuncs.com/voice.ogg?sig=temporary';
const settings = { endpoint, apiKey: 'example-asr-key', model: 'qwen-audio-3.1-asr-flash' };
const env = {
  RECRUITER_ASR_ENDPOINT: endpoint,
  RECRUITER_ASR_API_KEY_ENV: 'TEST_ASR_KEY',
  TEST_ASR_KEY: settings.apiKey,
  RECRUITER_ASR_PILOT_OWNERS: 'dingtalk:pilot',
  DINGTALK_CLIENT_ID: 'test-robot',
};
const raw = {
  msgtype: 'audio',
  robotCode: 'test-robot',
  content: JSON.stringify({ downloadCode: 'test-media-code', duration: 2 }),
};
const pilot = {
  senderId: 'dingtalk:pilot', chatType: 'p2p', messageType: 'audio', text: '', raw,
  metadata: { transport: 'stream-bot' },
};

test('resolves ASR credentials from the explicitly configured environment name', () => {
  assert.deepEqual(asrSettings(env), settings);
  assert.equal(asrSettings({ ...env, TEST_ASR_KEY: '' }).apiKey, '');
});

test('Qwen receives a bounded WAV data URI and returns the provider transcript', async () => {
  const wav = Buffer.alloc(46);
  wav.write('RIFF', 0);
  wav.writeUInt32LE(38, 4);
  wav.write('WAVEfmt ', 8);
  wav.writeUInt32LE(16, 16);
  wav.writeUInt16LE(1, 20);
  wav.writeUInt16LE(1, 22);
  wav.writeUInt32LE(16_000, 24);
  wav.writeUInt32LE(32_000, 28);
  wav.writeUInt16LE(2, 32);
  wav.writeUInt16LE(16, 34);
  wav.write('data', 36);
  wav.writeUInt32LE(2, 40);
  const transcript = await transcribeAudio(wav, {
    ...settings,
    fetchImpl: async (url, options) => {
      assert.equal(String(url), endpoint);
      assert.equal(options.redirect, 'error');
      assert.equal(options.headers.Authorization, 'Bearer example-asr-key');
      const payload = JSON.parse(options.body);
      assert.equal(payload.model, settings.model);
      assert.equal(payload.parameters.format, 'wav');
      assert.equal(payload.input.messages[0].content[0].input_audio.data, `data:audio/wav;base64,${wav.toString('base64')}`);
      return Response.json({ output: { output: { sentence: { text: '  查看我的招聘进度  ' } } } });
    },
  });
  assert.equal(transcript, '查看我的招聘进度');
});

test('DingTalk token stays on OpenAPI; trusted HTTP signed media is upgraded before download', async () => {
  const requests = [];
  let tokens = 0;
  const transcript = await resolveDingTalkVoice(pilot, {
    env,
    accessToken: async () => { tokens++; return 'test-dingtalk-token'; },
    fetchImpl: async (url, options) => {
      requests.push([String(url), options]);
      if (requests.length === 1) return Response.json({ downloadUrl: mediaUrl });
      if (requests.length === 2) return new Response(Buffer.from('OggS-test-audio'));
      return Response.json({ output: { text: '查看我的招聘进度' } });
    },
  });
  assert.equal(transcript, '查看我的招聘进度');
  assert.equal(tokens, 1);
  assert.equal(requests[0][0], 'https://api.dingtalk.com/v1.0/robot/messageFiles/download');
  assert.equal(requests[0][1].headers['x-acs-dingtalk-access-token'], 'test-dingtalk-token');
  assert.deepEqual(JSON.parse(requests[0][1].body), { downloadCode: 'test-media-code', robotCode: 'test-robot' });
  assert.equal(requests[1][0], mediaUrl.replace('http:', 'https:'));
  assert.equal(requests[1][1].headers, undefined);
  assert.equal(requests[1][1].redirect, 'error');
  assert.equal(requests[2][1].headers.Authorization, 'Bearer example-asr-key');
  assert.equal(JSON.parse(requests[2][1].body).parameters.format, 'opus');
});

test('outside pilot and private Stream context no voice media is requested', async () => {
  for (const envelope of [
    { ...pilot, senderId: 'dingtalk:pilot-other' },
    { ...pilot, chatType: 'group' },
    { ...pilot, metadata: {} },
  ]) {
    await assert.rejects(resolveDingTalkVoice(envelope, {
      env, accessToken() { assert.fail('must not request token'); }, fetchImpl() { assert.fail('must not request media'); },
    }), { code: 'VOICE_PILOT_DENIED' });
  }
  assert.equal(isDingTalkVoice({ messageType: 'text', raw: { msgtype: 'text' } }), false);
  assert.equal(isDingTalkVoice(pilot), true);
});

test('rejects a foreign robot and oversized duration before requesting a token', async () => {
  for (const rawMessage of [
    { ...raw, robotCode: 'another-robot' },
    { ...raw, content: { downloadCode: 'test-media-code', duration: 61 } },
  ]) {
    await assert.rejects(resolveDingTalkVoice({ ...pilot, raw: rawMessage }, {
      env, accessToken() { assert.fail('must not request token'); }, fetchImpl() { assert.fail('must not request media'); },
    }), { code: 'VOICE_MEDIA_INVALID' });
  }
});

test('rejects nonprovider media addresses and does not expose URL or token in the error', async () => {
  for (const downloadUrl of [
    'https://dingtalk.com.unsafe.invalid/voice?secret=example',
    'https://someone@example.oss-cn-hangzhou.aliyuncs.com/voice',
    'https://example.oss-cn-hangzhou.aliyuncs.com:8443/voice',
  ]) {
    let requests = 0;
    await assert.rejects(resolveDingTalkVoice(pilot, {
      env, accessToken: async () => 'test-dingtalk-token',
      fetchImpl: async () => { requests++; return Response.json({ downloadUrl }); },
    }), err => err.code === 'VOICE_MEDIA_INVALID' && !String(err).includes(downloadUrl));
    assert.equal(requests, 1);
  }
});

test('does not forward oversized or non-audio input to the ASR provider', async () => {
  for (const audio of [Buffer.alloc(5_242_881), Buffer.from('not audio')]) {
    await assert.rejects(transcribeAudio(audio, {
      ...settings, fetchImpl() { assert.fail('must not request ASR'); },
    }), { code: 'VOICE_MEDIA_INVALID' });
  }
  await assert.rejects(transcribeAudio(Buffer.from('OggS-audio'), {
    ...settings, endpoint: 'https://host.maas.aliyuncs.com.bad.invalid/multimodal-generation/generation',
    fetchImpl() { assert.fail('must not request ASR'); },
  }), { code: 'VOICE_CONFIG_INVALID' });
});

test('provider failures use fixed diagnostics instead of returning a body or secret', async () => {
  await assert.rejects(transcribeAudio(Buffer.from('OggS-audio'), {
    ...settings, fetchImpl: async () => Response.json({ message: 'example-asr-key' }, { status: 403 }),
  }), err => err.code === 'VOICE_ASR_FAILED' && !String(err).includes('example-asr-key'));
});

test('cuts off oversized DingTalk audio even when the server omits Content-Length', async () => {
  let requests = 0;
  let cancelled = false;
  const largeBody = new ReadableStream({
    start(controller) {
      controller.enqueue(new Uint8Array(5 * 1024 * 1024));
      controller.enqueue(new Uint8Array(1));
    },
    cancel() { cancelled = true; },
  });
  await assert.rejects(resolveDingTalkVoice(pilot, {
    env, accessToken: async () => 'test-dingtalk-token',
    fetchImpl: async () => {
      requests++;
      if (requests === 1) return Response.json({ downloadUrl: mediaUrl });
      if (requests === 2) return new Response(largeBody);
      assert.fail('must not request ASR after oversized media');
    },
  }), { code: 'VOICE_MEDIA_INVALID' });
  assert.equal(requests, 2);
  assert.equal(cancelled, true);
});
