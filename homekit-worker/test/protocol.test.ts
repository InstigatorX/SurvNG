import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm, chmod, readFile, lstat } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { connect } from 'node:net';
import { once } from 'node:events';
import { RTCPeerConnection, RtpHeader, RtpPacket, type RTCSessionDescriptionInit } from 'werift';
import { Accessory, AudioBitrate, AudioRecordingCodecType, AudioRecordingSamplerate, Characteristic,
  H264Level, H264Profile, MediaContainerType, SecureVideoController, StreamTierVideoCodec,
  VideoCodecType, uuid } from '@homebridge/hap-nodejs';
import { FragmentRing, FragmentParser, LabRecording, producerReferenceTime, boxes } from '../src/fragments.js';
import { privateDirectory, identity, controlServer } from '../src/control.js';
import { SecureVideoSFrame, SFrameCipherSuite, SFrameReceiver, encodeHeader } from '../src/vendor/sframe.js';
import { HevcAccessUnitAssembler, SFrameRtpPacketizer } from '../src/vendor/sframeRtp.js';
import { LocalStreams, RemoteStreams, videoOffer, watchStreamPermissions } from '../src/transports.js';
import { RtpFeed, SyntheticMedia, tiers } from '../src/media.js';

test('fragment retention has an explicit gap instead of skipping a slow reader', async () => {
  const ring = new FragmentRing(32, 6);
  ring.append(Buffer.alloc(8), 0); ring.append(Buffer.alloc(8), 2);
  const cursor = ring.cursor(); assert.equal(cursor, 1);
  ring.append(Buffer.alloc(8), 4); ring.append(Buffer.alloc(8), 6);
  assert.equal(ring.coverage, 6); assert.equal(ring.size, 24);
  await assert.rejects(ring.read(cursor, new AbortController().signal), /fell behind/);
  assert.throws(() => ring.append(Buffer.alloc(33), 8), /capacity/);
  assert.throws(() => ring.append(Buffer.alloc(1), 6), /discontinuity/);
});

test('fragment follow wakes on data, cancellation, and source closure', async () => {
  const ring = new FragmentRing();
  assert.throws(() => ring.cursor(), /not ready/);
  const abort = new AbortController();
  const next = ring.read(1, abort.signal); ring.append(Buffer.from('first'), 0);
  assert.equal((await next).data.toString(), 'first');
  const wait = ring.read(2, abort.signal); abort.abort(); await assert.rejects(wait);
  const closed = ring.read(2, new AbortController().signal); ring.close();
  await assert.rejects(closed, /closed/); assert.equal(ring.size, 0);
});

function box(name: string, payload = Buffer.alloc(0)): Buffer {
  const header = Buffer.alloc(8); header.writeUInt32BE(8 + payload.length); header.write(name, 4);
  return Buffer.concat([header, payload]);
}
test('MP4 parser accepts split reads and rejects corrupt or unbounded boxes', () => {
  const init: Buffer[] = []; const media: Buffer[] = [];
  const parser = new FragmentParser(value => init.push(value), value => media.push(value));
  const data = Buffer.concat([box('ftyp'), box('moov'), box('moof'), box('mdat', Buffer.from('payload'))]);
  for (const byte of data) parser.push(Buffer.from([byte]));
  assert.equal(init.length, 1); assert.equal(media.length, 1);
  assert.deepEqual(boxes(media[0]).map(value => value.type), ['moof', 'mdat']);
  const bad = Buffer.alloc(8); bad.writeUInt32BE(0xffffffff);
  assert.throws(() => parser.push(bad), /size/);
  assert.throws(() => boxes(Buffer.from('short')), /truncated/);
});

test('producer reference time preserves decode time and wall-clock milliseconds', () => {
  const data = producerReferenceTime(7, 123456789n, 1700000000125);
  assert.equal(data.toString('ascii', 4, 8), 'prft'); assert.equal(data[8], 1);
  assert.equal(data.readUInt32BE(12), 7); assert.equal(data.readBigUInt64BE(24), 123456789n);
  const ntp = data.readBigUInt64BE(16);
  assert.equal(ntp >> 32n, 1700000000n + 2208988800n); assert.equal(ntp & 0xffffffffn, 0x20000000n);
});

test('pairing identity is private and stable, and unsafe state is rejected', async () => {
  const root = await mkdtemp(join(tmpdir(), 'survng-hksv-'));
  try {
    await privateDirectory(root); const first = await identity(root); const second = await identity(root);
    assert.deepEqual(first, second);
    assert.equal((await lstat(join(root, 'identity.json'))).mode & 0o777, 0o600);
    assert.equal(JSON.parse(await readFile(join(root, 'identity.json'), 'utf8')).id, first.id);
    await chmod(root, 0o755); await assert.rejects(privateDirectory(root), /0700/);
  } finally { await rm(root, { recursive: true, force: true }); }
});

test('control endpoint validates framing and cannot replace a live endpoint', async () => {
  const root = await mkdtemp(join(tmpdir(), 'survng-hksv-'));
  const socket = join(root, 'test.sock');
  const server = await controlServer(socket, method => {
    if (method !== 'status') throw new Error('secret internal details'); return { ready: true };
  });
  const request = async (data: object) => {
    const client = connect(socket); client.on('error', () => {}); await once(client, 'connect');
    const chunks: Buffer[] = []; client.on('data', chunk => chunks.push(chunk));
    client.write(JSON.stringify(data) + '\n'); await once(client, 'end');
    return JSON.parse(Buffer.concat(chunks).toString());
  };
  try {
    assert.deepEqual(await request({ version: 1, id: 'a', method: 'status' }), { version: 1, id: 'a', result: { ready: true } });
    assert.equal((await request({ version: 2, id: 'a', method: 'status' })).error, 'invalid_request');
    assert.equal((await request({ version: 1, id: 'a', method: 'bad' })).error, 'request_failed');
    await assert.rejects(controlServer(socket, () => null), /EADDRINUSE/);
  } finally { await server.close(); await rm(root, { recursive: true, force: true }); }
});

test('SFrame authenticates payloads and isolates RTP streams', () => {
  const frame = new SecureVideoSFrame(true); const key = frame.senderKey!;
  const group = new Map([[key.kid, key.key]]);
  const sender = frame.videoStream(1234);
  const receiver = new SFrameReceiver(group, 1234, SFrameCipherSuite.AES_256_CTR_HMAC_SHA512_80);
  const clear = Buffer.from('encoded-video-frame'); const sealed = sender.protectFrame(clear);
  assert.deepEqual(receiver.unprotectFrame(sealed), clear);
  assert.notDeepEqual(sender.protectFrame(clear), sealed);
  const corrupt = Buffer.from(sealed); corrupt[corrupt.length - 1] ^= 1;
  assert.throws(() => receiver.unprotectFrame(corrupt), /auth/);
  assert.throws(() => receiver.unprotectFrame(Buffer.from([0xff])), /truncated/);
  assert.throws(() => new SFrameReceiver(group, 5678, SFrameCipherSuite.AES_256_CTR_HMAC_SHA512_80).unprotectFrame(sealed), /auth/);
  assert.throws(() => encodeHeader(-1n, 0n), /range/);
  assert.throws(() => encodeHeader(0n, 1n << 64n), /range/);
});

test('HEVC access units retain NAL lengths and SFrame packets remain bounded', () => {
  const assembler = new HevcAccessUnitAssembler();
  const nal = Buffer.from([0x26, 0x01, 3, 4, 5]);
  const packet = new RtpPacket(new RtpHeader({ ssrc: 1, timestamp: 90, marker: true }), nal);
  const frame = assembler.push(packet)!;
  assert.equal(frame.data.readUInt32BE(0), nal.length); assert.deepEqual(frame.data.subarray(4), nal);
  const packetizer = new SFrameRtpPacketizer({ ssrc: 42, payloadType: 99, maxPayload: 1200 });
  const packets = packetizer.packetize(Buffer.alloc(3000), 90, true);
  assert.ok(packets.length > 1); assert.ok(packets.every(value => value.payload.length <= 1200));
  assert.equal(packets.at(-1)!.header.marker, true);
});

test('remote SDP has tier bounds and a unique RTP stream extension advertisement', () => {
  const offer = videoOffer('v=0\r\nm=video 9 UDP/TLS/RTP/SAVPF 99\r\nc=IN IP4 0.0.0.0\r\na=extmap:1 existing\r\nm=audio 9 UDP/TLS/RTP/SAVPF 110\r\n', tiers[0]);
  assert.match(offer, /b=TIAS:1800000/); assert.match(offer, /a=extmap:2 urn:ietf/);
  assert.match(offer, /max-width=1920;max-height=1080/);
  assert.ok(offer.indexOf('a=simulcast:send 1') < offer.indexOf('m=audio'));
});

for (const transport of ['local', 'remote'] as const) {
  test(`${transport} audio and video forwarding ends before feed shutdown completes`, async t => {
    let allowed = true;
    const media = new SyntheticMedia(tmpdir());
    const local = new LocalStreams(media, () => allowed);
    const remote = new RemoteStreams(media, () => allowed, '127.0.0.1');
    const streams = transport === 'local' ? local : remote;
    const id = 'privacy-test';
    const writes = { video: 0, audio: 0 };
    let callbacks!: Parameters<RtpFeed['start']>;
    t.mock.method(RtpFeed.prototype, 'start', async (...handlers: Parameters<RtpFeed['start']>) => {
      callbacks = handlers;
    });
    let releaseStop!: () => void;
    const stopping = new Promise<void>(resolve => { releaseStop = resolve; });
    t.mock.method(RtpFeed.prototype, 'stop', () => stopping);
    t.mock.method(RTCPeerConnection.prototype, 'setLocalDescription', async function (
      this: RTCPeerConnection, offer: RTCSessionDescriptionInit,
    ) {
      Object.defineProperty(this, 'localDescription', { value: offer });
    });
    const start = async () => {
      if (transport === 'remote') {
        await remote.handleSolicitOffer({ sessionIdentifier: id, options: { sframeEnabled: true } });
        const { pc } = remote.sessions.get(id)!;
        for (const { track } of pc.getSenders()) {
          const kind = track!.kind === 'video' ? 'video' : 'audio';
          t.mock.method(track!, 'writeRtp', () => writes[kind]++);
        }
        pc.connectionStateChange.execute('connected');
      } else {
        const crypto = { cryptoSuite: 0, masterKey: Buffer.alloc(16), masterSalt: Buffer.alloc(14) };
        const response = await local.prepareStream({ sessionIdentifier: id, addressVersion: 'ipv4',
          targetAddress: '127.0.0.1', sourceAddress: '127.0.0.1', controllerVideoPort: 1, controllerAudioPort: 1,
          video: crypto, audio: crypto });
        const { sockets } = local.sessions.get(id)!;
        t.mock.method(sockets[0], 'send', () => writes.video++);
        t.mock.method(sockets[1], 'send', () => writes.audio++);
        await local.startStream({ sessionIdentifier: id, videoTier: tiers[0].identifier, videoSSRC: response.videoSSRC });
      }
      return callbacks;
    };
    const deliver = ([video, audio]: Parameters<RtpFeed['start']>) => {
      const header = () => new RtpHeader({ ssrc: 1, timestamp: 90, marker: true });
      video(new RtpPacket(header(), Buffer.from([0x26, 0x01, 3])));
      audio(new RtpPacket(header(), Buffer.from([1, 2, 3])));
    };
    try {
      const first = await start();
      deliver(first);
      assert.deepEqual(writes, { video: 1, audio: 1 });
      allowed = false;
      deliver(first);
      assert.deepEqual(writes, { video: 1, audio: 1 });

      const closed = streams.close();
      allowed = true;
      deliver(first);
      assert.deepEqual(writes, { video: 1, audio: 1 });
      releaseStop();
      await closed;

      const replacement = await start();
      deliver(first);
      first[2](); // A delayed feed error still belongs to the retired session.
      deliver(replacement);
      assert.equal(streams.counters.failures, 0);
      assert.deepEqual(writes, { video: 2, audio: 2 });
    } finally {
      releaseStop();
      await streams.close();
    }
  });
}

test('local start is cancelled if the stream closes while media starts', async t => {
  const local = new LocalStreams(new SyntheticMedia(tmpdir()), () => true);
  let resume!: () => void;
  t.mock.method(RtpFeed.prototype, 'start', () => new Promise<void>(resolve => { resume = resolve; }));
  t.mock.method(RtpFeed.prototype, 'stop', async () => {});
  const crypto = { cryptoSuite: 0, masterKey: Buffer.alloc(16), masterSalt: Buffer.alloc(14) };
  const id = 'pending-local-start';
  const response = await local.prepareStream({ sessionIdentifier: id, addressVersion: 'ipv4',
    targetAddress: '127.0.0.1', sourceAddress: '127.0.0.1', controllerVideoPort: 1, controllerAudioPort: 1,
    video: crypto, audio: crypto });
  try {
    const starting = local.startStream({ sessionIdentifier: id, videoTier: tiers[0].identifier, videoSSRC: response.videoSSRC });
    const rejected = assert.rejects(starting, /local stream cancelled/);
    await local.stopStream(id);
    resume();
    await rejected;
    assert.equal(local.counters.started, 0);
  } finally {
    resume?.();
    await local.close();
  }
});

test('a remote session rides out an ICE disconnect and ends when the connection fails', async t => {
  t.mock.method(RTCPeerConnection.prototype, 'setLocalDescription', async function (
    this: RTCPeerConnection, offer: RTCSessionDescriptionInit,
  ) {
    Object.defineProperty(this, 'localDescription', { value: offer });
  });
  const remote = new RemoteStreams(new SyntheticMedia(tmpdir()), () => true, '127.0.0.1');
  const id = 'path-loss';
  try {
    await remote.handleSolicitOffer({ sessionIdentifier: id, options: { sframeEnabled: true } });
    const { pc } = remote.sessions.get(id)!;
    // A handover or roam: the selected pair stops answering, then may recover by itself.
    pc.connectionStateChange.execute('disconnected');
    assert.equal(remote.counters.lastState, 'disconnected');
    assert.equal(remote.counters.failures, 0);
    assert.ok(remote.sessions.has(id));
    pc.connectionStateChange.execute('failed');
    assert.equal(remote.counters.failures, 1);
    await remote.handleEndSession(id);
    assert.equal(remote.sessions.size, 0);
  } finally {
    await remote.close();
  }
});

test('an unusable controller candidate does not end the remote session', async t => {
  t.mock.method(RTCPeerConnection.prototype, 'setLocalDescription', async function (
    this: RTCPeerConnection, offer: RTCSessionDescriptionInit,
  ) {
    Object.defineProperty(this, 'localDescription', { value: offer });
  });
  t.mock.method(RTCPeerConnection.prototype, 'setRemoteDescription', async () => {});
  const added: string[] = [];
  t.mock.method(RTCPeerConnection.prototype, 'addIceCandidate', async (value: { candidate: string }) => {
    if (value.candidate.includes('unusable')) throw new Error('Failed to parse ICE candidate');
    added.push(value.candidate);
  });
  const errors = t.mock.method(console, 'error', () => {});
  const remote = new RemoteStreams(new SyntheticMedia(tmpdir()), () => true, '127.0.0.1');
  const id = 'candidates';
  const host = 'candidate:1 1 udp 2122317823 192.0.2.77 50000 typ host';
  try {
    await remote.handleSolicitOffer({ sessionIdentifier: id, options: { sframeEnabled: true } });
    await remote.handleProvideAnswer({ sessionIdentifier: id, sdpAnswer: 'v=0\r\n', candidates: [
      { candidate: `a=${host}\r\n`, sdpMid: '0', sdpMLineIndex: 0 },
      { candidate: 'candidate:unusable', sdpMid: '0', sdpMLineIndex: 0 },
      { candidate: ` ${host} `, sdpMid: '0', sdpMLineIndex: 0 },
    ] });
    assert.deepEqual(added, [host, host]);
    assert.equal(errors.mock.callCount(), 1);
    assert.equal(remote.counters.answers, 1);
    assert.ok(remote.sessions.has(id));
  } finally {
    await remote.close();
  }
});

test('closing WebRTC transports releases the HAP session cap', async t => {
  // Build real offers and exercise HAP's characteristic handler without opening ICE sockets.
  let beforeLocalDescription: (() => Promise<void>) | undefined;
  t.mock.method(RTCPeerConnection.prototype, 'setLocalDescription', async function (
    this: RTCPeerConnection, offer: RTCSessionDescriptionInit,
  ) {
    await beforeLocalDescription?.();
    Object.defineProperty(this, 'localDescription', { value: offer });
  });
  const media = new SyntheticMedia(tmpdir());
  const remote = new RemoteStreams(media, () => true, '127.0.0.1', tiers,
    (id): Promise<void> => controller.endWebRTCSession(id));
  const controller = new SecureVideoController({
    sensor: { uuid: uuid.generate('webrtc-session-cap-sensor'), width: 1920, height: 1080 },
    video: { codec: StreamTierVideoCodec.H265, tiers },
    rtp: { delegate: new LocalStreams(media, () => true) },
    webrtc: { delegate: remote, maxSessions: 6 },
    recording: {
      delegate: new LabRecording(media, () => true),
      options: {
        prebufferLength: 4000,
        mediaContainerConfiguration: { type: MediaContainerType.FRAGMENTED_MP4, fragmentLength: 4000 },
        video: { type: VideoCodecType.H264, parameters: { levels: [H264Level.LEVEL4_0], profiles: [H264Profile.MAIN] },
          resolutions: [[1920, 1080, 30]] },
        audio: { codecs: [{ type: AudioRecordingCodecType.AAC_LC, bitrateMode: AudioBitrate.VARIABLE,
          samplerate: AudioRecordingSamplerate.KHZ_32, audioChannels: 1 }] },
      },
    },
  });
  const accessory = new Accessory('WebRTC Session Cap', uuid.generate('webrtc-session-cap'));
  accessory.configureController(controller);
  const localClose = t.mock.fn(async () => {});
  watchStreamPermissions(controller, { close: localClose }, remote);
  const solicit = controller.webrtcStreamManagementService!.getCharacteristic(Characteristic.WebRTCSolicitOffer);
  try {
    for (let i = 0; i < 6; i++) await solicit.handleSetRequest('');
    assert.equal(controller.activeWebRTCSessions.length, 6);
    assert.equal(remote.sessions.size, 6);

    const [failed] = controller.activeWebRTCSessions;
    remote.sessions.get(failed)!.pc.connectionStateChange.execute('failed');
    await remote.handleEndSession(failed);
    assert.equal(controller.activeWebRTCSessions.length, 5);
    await Promise.all([remote.close(), remote.close(), controller.endWebRTCSession(controller.activeWebRTCSessions[0])]);
    assert.equal(remote.sessions.size, 0);

    // Home can solicit a seventh offer even though no peer sent an END command.
    await solicit.handleSetRequest('');
    assert.equal(remote.counters.offers, 7);
    assert.equal(controller.activeWebRTCSessions.length, 1);

    let resumeOffer!: () => void;
    const pausedOffer = new Promise<void>(entered => {
      beforeLocalDescription = () => new Promise<void>(resume => {
        resumeOffer = resume;
        entered();
      });
    });
    const pending = solicit.handleSetRequest('');
    await pausedOffer;
    await remote.close();
    resumeOffer();
    await pending;
    assert.equal(remote.counters.offers, 7);
    assert.equal(remote.sessions.size, 0);
    assert.equal(controller.activeWebRTCSessions.length, 0);

    beforeLocalDescription = undefined;
    await solicit.handleSetRequest('');
    const [active] = remote.sessions.values();
    assert.ok(active);
    controller.webrtcStreamManagementService!.updateCharacteristic(Characteristic.StreamingEnabled, false);
    assert.ok(active.closed);
    await active.stopping;
    assert.equal(remote.sessions.size, 0);
    assert.equal(localClose.mock.callCount(), 0);
    controller.multiTierStreamManagementService!.updateCharacteristic(Characteristic.StreamingEnabled, false);
    assert.equal(localClose.mock.callCount(), 1);

    controller.webrtcStreamManagementService!.updateCharacteristic(Characteristic.StreamingEnabled, true);
    for (const operation of ['answer', 'reoffer'] as const) {
      await solicit.handleSetRequest('');
      const [id] = controller.activeWebRTCSessions;
      const { pc } = remote.sessions.get(id)!;
      let resume!: () => void;
      t.mock.method(pc, 'setRemoteDescription', () => new Promise<void>(resolve => { resume = resolve; }));
      const counters = { answers: remote.counters.answers, reoffers: remote.counters.reoffers };
      const pending = operation === 'answer'
        ? remote.handleProvideAnswer({ sessionIdentifier: id, sdpAnswer: '', candidates: [] })
        : remote.handleReoffer({ sessionIdentifier: id, sdpOffer: '' });
      const cancelled = assert.rejects(pending, /remote session cancelled/);
      try { await remote.close(); } finally { resume(); }
      await cancelled;
      assert.equal(remote.counters.answers, counters.answers);
      assert.equal(remote.counters.reoffers, counters.reoffers);
    }
  } finally {
    await remote.close();
    await Promise.all(controller.activeWebRTCSessions.map(id => controller.endWebRTCSession(id)));
  }
});
