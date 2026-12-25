'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {createIntercom, UI_IDS} = require('../web/app.js');

function element() {
  const set = new Set();
  const el = {
    hidden: false, disabled: false, muted: true, textContent: '', sources: [], dataset: {}, attributes: {}, children: [], parts: {},
    get src() { return this.sources.at(-1) ?? ''; },
    set src(value) { this.sources.push(value); },
    classList: {toggle(name, force = !set.has(name)) { force ? set.add(name) : set.delete(name); return force; }, add(name) { set.add(name); }, contains: name => set.has(name)},
    style: {props: {}, setProperty(name, value) { this.props[name] = value; }},
    setAttribute(name, value) { this.attributes[name] = String(value); },
    appendChild(child) { this.children.push(child); return child; },
    querySelector(selector) { return this.parts[selector] ??= element(); },
    cloneNode: () => element(),
    play: () => Promise.resolve()
  };
  el.content = {firstElementChild: el};
  return el;
}
function fixture(t, {href = 'https://ha.test/ingress/token/', cameras = [{id: 'front-door', label: '玄関'}]} = {}) {
  const listeners = {};
  const ui = Object.fromEntries(UI_IDS.map(id => [id.replace(/-(\w)/g, (_, c) => c.toUpperCase()), element()]));
  const sockets = [], peers = [];
  class PC {
    constructor() { this.connectionState = 'new'; this.transceivers = []; peers.push(this); }
    addTransceiver(track, options) { this.transceivers.push([track, options]); }
    async createOffer() { return {sdp: 'offer'}; }
    async setLocalDescription(offer) { this.localDescription = offer; }
    async setRemoteDescription(answer) { this.answer = answer; }
    async addIceCandidate(candidate) { this.candidate = candidate; }
    close() { this.closed = true; }
  }
  class WS {
    constructor(url) { this.url = url; this.sent = []; sockets.push(this); }
    send(message) { this.sent.push(JSON.parse(message)); }
    close() { this.closed = true; }
  }
  const env = {RTCPeerConnection: PC, WebSocket: WS, MediaStream: class {addTrack() {}}, location: {href}, navigator: {mediaDevices: {}}, document: {documentElement: element(), addEventListener: (name, fn) => { listeners[name] = fn; }}, addEventListener: (name, fn) => { listeners[name] = fn; }, fetch: async url => { env.fetched = url; return {ok: true, json: async () => ({cameras})}; }};
  env.parent = env;
  env.IntersectionObserver = class {
    constructor(callback) { listeners.intersection = callback; }
    observe() {}
  };
  const app = createIntercom(env, ui);
  t.after(() => app.stopView());
  return {env, ui, sockets, peers, listeners, app};
}
const flush = () => new Promise(resolve => setImmediate(resolve));
const viewAnswer = 'v=0\r\na=group:BUNDLE video audio\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\na=sendonly\r\nm=audio 9 UDP/TLS/RTP/SAVPF 0\r\na=sendonly\r\n';
const talkAnswer = 'v=0\r\na=group:BUNDLE mic\r\nm=audio 9 UDP/TLS/RTP/SAVPF 0\r\na=recvonly\r\n';
function socketMessage(socket, type, value) {
  socket.onmessage({data: JSON.stringify({type, value})});
}
function connected(peer) {
  peer.connectionState = 'connected';
  peer.onconnectionstatechange();
}
function microphone(f) {
  const track = Object.assign(new EventTarget(), {
    enabled: true, readyState: 'live',
    stop() { this.readyState = 'ended'; this.stopped = true; },
    end() { this.readyState = 'ended'; this.dispatchEvent(new Event('ended')); }
  });
  const stream = {getTracks: () => [track], getAudioTracks: () => [track]};
  f.env.navigator.mediaDevices.getUserMedia = async () => stream;
  return {track, stream};
}
async function connectedView(f) {
  await f.app.init(); await f.app.startView();
  await f.sockets[0].onopen();
  socketMessage(f.sockets[0], 'webrtc/answer', viewAnswer);
  await flush(); connected(f.peers[0]);
}
async function connectedTalk(f) {
  await connectedView(f);
  const {track} = microphone(f);
  await f.app.startTalk();
  await f.sockets[1].onopen();
  socketMessage(f.sockets[1], 'webrtc/answer', talkAnswer);
  await flush(); connected(f.peers[1]);
  return track;
}
test('view uses receive-only connections and negotiated candidate MID', async t => {
  const f = fixture(t);
  let permissionRequested = false;
  f.env.navigator.mediaDevices.getUserMedia = async () => { permissionRequested = true; };
  await connectedView(f);
  assert.equal(permissionRequested, false);
  assert.match(f.sockets[0].url, /^wss:\/\/ha\.test\/ingress\/token\/api\/cameras\/front-door\/webrtc\?mode=view$/);
  assert.deepEqual(f.peers[0].transceivers.map(x => x[1].direction), ['recvonly', 'recvonly']);
  f.sockets[0].onmessage({data: JSON.stringify({type: 'webrtc/candidate', value: 'candidate:test'})}); await flush();
  assert.equal(f.peers[0].candidate.sdpMid, 'video');
  f.app.stopView(); assert.equal(f.peers[0].closed, true);
});
test('cancelled permission stops late microphone without opening talk connection', async t => {
  const f = fixture(t); await connectedView(f);
  let resolve; f.env.navigator.mediaDevices.getUserMedia = () => new Promise(r => { resolve = r; });
  let stopped = false; const track = {stop() { stopped = true; }};
  const pending = f.app.startTalk(); f.app.endTalk(); resolve({getTracks: () => [track], getAudioTracks: () => [track]}); await pending;
  assert.equal(stopped, true); assert.equal(f.sockets.length, 1);
});
test('talk only enables microphone after answer and connection and cleans up independently', async t => {
  const f = fixture(t); await connectedView(f);
  const {track, stream} = microphone(f);
  f.env.navigator.mediaDevices.getUserMedia = async options => { assert.deepEqual(options, {audio: true, video: false}); return stream; };
  await f.app.startTalk(); assert.equal(track.enabled, false);
  assert.equal(f.peers[1].transceivers[0][1].direction, 'sendonly');
  await f.sockets[1].onopen(); connected(f.peers[1]); assert.equal(track.enabled, false);
  const sessionDirection = talkAnswer.replace('m=audio', 'a=recvonly\r\nm=audio').replace(/a=recvonly\r\n$/, '');
  socketMessage(f.sockets[1], 'webrtc/answer', sessionDirection); await flush(); assert.equal(track.enabled, true);
  f.app.endTalk(); assert.equal(track.stopped, true); assert.equal(f.peers[1].closed, true); assert.equal(f.peers[0].closed, undefined);
  f.app.stopView();
});

for (const mode of ['view', 'talk']) {
  for (const phase of ['before answer', 'after answer']) {
    test(`${mode} ignores ICE gathering end markers ${phase}`, async t => {
      const f = fixture(t);
      if (mode === 'view') {
        await f.app.init();
        await f.app.startView();
      } else {
        await connectedView(f);
        microphone(f);
        await f.app.startTalk();
      }
      const socket = f.sockets.at(-1);
      const peer = f.peers.at(-1);
      const send = socket.send.bind(socket);
      socket.send = message => {
        send(message);
        const {type, value} = JSON.parse(message);
        if (type === 'webrtc/candidate' && !value.startsWith('candidate:')) {
          queueMicrotask(() => socket.onclose({code: 1008}));
        }
      };
      await socket.onopen();
      const answer = mode === 'view' ? viewAnswer : talkAnswer;
      if (phase === 'after answer') {
        socketMessage(socket, 'webrtc/answer', answer);
        await flush();
      }
      peer.onicecandidate({candidate: null});
      peer.onicecandidate({candidate: {candidate: ''}});
      peer.onicecandidate({candidate: {candidate: 'candidate:test'}});
      if (phase === 'before answer') {
        assert.deepEqual(socket.sent.map(msg => msg.type), ['webrtc/offer']);
        socketMessage(socket, 'webrtc/answer', answer);
      }
      await flush();
      assert.equal(peer.closed, undefined);
      assert.deepEqual(socket.sent.slice(1), [{type: 'webrtc/candidate', value: 'candidate:test'}]);
      connected(peer);
    });
  }
}

for (const withAnswer of [false, true]) {
  test(`view times out at 10 seconds ${withAnswer ? 'without a connected peer' : 'without an answer'} and can retry`, async t => {
    t.mock.timers.enable({apis: ['setTimeout']});
    const f = fixture(t);
    await f.app.init();
    await f.app.startView();
    await f.sockets[0].onopen();
    if (withAnswer) {
      socketMessage(f.sockets[0], 'webrtc/answer', viewAnswer);
      await flush();
    }
    t.mock.timers.tick(9999);
    assert.equal(f.ui.view.disabled, true);
    t.mock.timers.tick(1);
    assert.equal(f.sockets[0].closed, true);
    assert.equal(f.peers[0].closed, true);
    assert.equal(f.ui.status.textContent, 'ライブ接続に失敗しました。');
    assert.equal(f.ui.view.disabled, false);
    await f.app.startView();
    assert.equal(f.sockets.length, 2);
  });
}

test('successful view and talk clear their connection timeouts', async t => {
  t.mock.timers.enable({apis: ['setTimeout']});
  const f = fixture(t);
  const track = await connectedTalk(f);
  t.mock.timers.tick(10000);
  assert.equal(f.ui.status.textContent, '通話中です。');
  assert.equal(track.enabled, true);
  assert.equal(f.peers.some(peer => peer.closed), false);
});

for (const [event, disconnect] of [
  ['socket close', (socket) => socket.onclose()],
  ['socket error', (socket) => socket.onerror()],
  ['peer disconnect', (_, peer) => {
    peer.connectionState = 'disconnected';
    peer.onconnectionstatechange();
  }]
]) {
  for (const ready of [false, true]) {
    test(`talk ${event} ${ready ? 'after' : 'before'} readiness closes only talk`, async t => {
      const f = fixture(t);
      let track;
      if (ready) {
        track = await connectedTalk(f);
      } else {
        await connectedView(f);
        ({track} = microphone(f));
        await f.app.startTalk();
      }
      f.peers[0].ontrack({track: {}});
      const videoStream = f.ui.video.srcObject;
      disconnect(f.sockets[1], f.peers[1]);
      assert.equal(track.stopped, true);
      assert.equal(f.sockets[1].closed, true);
      assert.equal(f.peers[1].closed, true);
      assert.equal(f.sockets[0].closed, undefined);
      assert.equal(f.peers[0].closed, undefined);
      assert.equal(f.ui.video.srcObject, videoStream);
      assert.equal(f.ui.app.dataset.state, 'live');
      assert.equal(f.ui.status.textContent, ready ? '通話が終了しました。' : '通話接続に失敗しました。');
      assert.equal(f.ui.status.dataset.tone, ready ? '' : 'error');
    });
  }
}

for (const [label, answer] of [
  ['inactive audio', talkAnswer.replace('a=recvonly', 'a=inactive')],
  ['rejected audio', talkAnswer.replace('m=audio 9', 'm=audio 0')],
  ['sendrecv audio', talkAnswer.replace('a=recvonly', 'a=sendrecv')],
  ['additional media', talkAnswer + 'm=video 9 UDP/TLS/RTP/SAVPF 96\r\na=recvonly\r\n']
]) {
  test(`talk rejects an answer with ${label} while view stays open`, async t => {
    const f = fixture(t);
    await connectedView(f);
    f.ui.speaker.onclick();
    const {track} = microphone(f);
    await f.app.startTalk();
    await f.sockets[1].onopen();
    connected(f.peers[1]);
    socketMessage(f.sockets[1], 'webrtc/answer', answer);
    await flush();
    assert.equal(track.enabled, false);
    assert.equal(track.stopped, true);
    assert.equal(f.sockets[1].closed, true);
    assert.equal(f.sockets[0].closed, undefined);
    assert.equal(f.ui.video.muted, false);
    assert.equal(f.ui.status.textContent, '通話接続に失敗しました。');
    assert.equal(f.ui.talkCap.textContent, '通話開始');
  });
}

test('missing backchannel answer times out after microphone permission', async t => {
  t.mock.timers.enable({apis: ['setTimeout']});
  const f = fixture(t);
  await connectedView(f);
  const {track, stream} = microphone(f);
  let grant;
  f.env.navigator.mediaDevices.getUserMedia = () => new Promise(resolve => { grant = resolve; });
  const pending = f.app.startTalk();
  t.mock.timers.tick(20000);
  assert.equal(f.sockets.length, 1);
  assert.equal(f.ui.status.textContent, 'マイクの許可を確認中です。');
  grant(stream);
  await pending;
  connected(f.peers[1]);
  t.mock.timers.tick(10000);
  assert.equal(track.enabled, false);
  assert.equal(track.stopped, true);
  assert.equal(f.peers[1].closed, true);
  assert.equal(f.peers[0].closed, undefined);
  assert.equal(f.ui.talkCap.textContent, '通話開始');
});

test('an already-ended microphone does not open a talk socket', async t => {
  const f = fixture(t);
  await connectedView(f);
  const {track} = microphone(f);
  track.end();
  await f.app.startTalk();
  assert.equal(f.sockets.length, 1);
  assert.equal(track.stopped, true);
  assert.equal(f.ui.status.textContent, '通話接続に失敗しました。');
});

test('a microphone that ends before readiness stays disabled', async t => {
  const f = fixture(t);
  await connectedView(f);
  const {track} = microphone(f);
  await f.app.startTalk();
  await f.sockets[1].onopen();
  connected(f.peers[1]);
  track.readyState = 'ended';
  socketMessage(f.sockets[1], 'webrtc/answer', talkAnswer);
  await flush();
  assert.equal(track.enabled, false);
  assert.equal(track.stopped, true);
  assert.equal(f.ui.status.textContent, '通話接続に失敗しました。');
});

for (const during of ['connecting', 'talking']) {
  test(`microphone ended while ${during} closes only that attempt`, async t => {
    const f = fixture(t);
    let track;
    if (during === 'connecting') {
      await connectedView(f);
      ({track} = microphone(f));
      await f.app.startTalk();
    } else {
      track = await connectedTalk(f);
    }
    track.end();
    assert.equal(track.stopped, true);
    assert.equal(f.peers[1].closed, true);
    assert.equal(f.peers[0].closed, undefined);
    assert.equal(f.ui.talkCap.textContent, '通話開始');

    const next = microphone(f).track;
    await f.app.startTalk();
    track.end();
    assert.equal(next.stopped, undefined);
    assert.equal(f.peers[2].closed, undefined);
  });
}

test('mic and speaker mute independently and speaker stays unmuted after ending talk', async t => {
  const f = fixture(t);
  const track = await connectedTalk(f);
  assert.equal(f.ui.video.muted, true);
  f.ui.speaker.onclick();
  assert.equal(f.ui.video.muted, false);
  assert.equal(track.enabled, true);
  f.ui.mic.onclick();
  assert.equal(track.enabled, false);
  assert.equal(f.ui.mic.attributes['aria-pressed'], 'true');
  assert.equal(f.ui.video.muted, false);
  assert.equal(f.ui.speaker.attributes['aria-pressed'], 'false');
  f.ui.talk.onclick();
  assert.equal(f.ui.video.muted, false);
  assert.equal(track.stopped, true);
  assert.equal(f.peers[0].closed, undefined);
});

for (const [event, trigger] of [
  ['visibilitychange', f => { f.env.document.hidden = true; f.listeners.visibilitychange(); }],
  ['pagehide', f => f.listeners.pagehide()],
  ['panel hidden', f => f.listeners.intersection([{isIntersecting: false}])]
]) {
  test(`${event} closes both sessions and releases media`, async t => {
    const f = fixture(t);
    const track = await connectedTalk(f);
    f.peers[0].ontrack({track: {}});
    assert.ok(f.ui.video.srcObject);
    trigger(f);
    assert.equal(track.stopped, true);
    assert.ok(f.peers.every(peer => peer.closed));
    assert.ok(f.sockets.every(socket => socket.closed));
    assert.equal(f.ui.video.srcObject, null);
    assert.equal(f.ui.talk.disabled, true);
    assert.equal(f.ui.view.disabled, false);
  });
}

test('a delayed talk answer cannot enable a microphone after hiding', async t => {
  const f = fixture(t);
  await connectedView(f);
  const {track} = microphone(f);
  await f.app.startTalk();
  let applyAnswer;
  f.peers[1].setRemoteDescription = () => new Promise(resolve => { applyAnswer = resolve; });
  await f.sockets[1].onopen();
  connected(f.peers[1]);
  socketMessage(f.sockets[1], 'webrtc/answer', talkAnswer);
  await flush();
  f.listeners.pagehide();
  applyAnswer();
  await flush();
  assert.equal(track.enabled, false);
  assert.equal(track.stopped, true);
  assert.equal(f.ui.status.textContent, '「ライブ表示」を押してください。');
});

test('late socket open cannot create an offer for a closed view', async t => {
  const f = fixture(t);
  await f.app.init();
  await f.app.startView();
  let offered = false;
  f.peers[0].createOffer = async () => { offered = true; };
  f.listeners.pagehide();
  await f.sockets[0].onopen();
  assert.equal(offered, false);
});

test('late speaker playback rejection cannot overwrite a new view status', async t => {
  const f = fixture(t);
  await connectedView(f);
  let rejectPlayback;
  f.ui.video.play = () => new Promise((_, reject) => { rejectPlayback = reject; });
  f.ui.speaker.onclick();
  f.listeners.pagehide();
  await f.app.startView();
  rejectPlayback(new Error());
  await flush();
  assert.equal(f.ui.status.textContent, 'ライブに接続中です。');
});

const twoCameras = [{id: 'cam-a', label: 'カメラA'}, {id: 'cam-b', label: 'カメラB'}];
const tileFor = (f, index) => f.ui.cameras.children[index];

test('camera tiles show authenticated snapshots and switch the live view', async t => {
  const f = fixture(t, {cameras: twoCameras});
  await f.app.init();
  assert.equal(f.env.fetched, './api/cameras');
  assert.equal(f.ui.cameras.children.length, 2);
  const [a, b] = [tileFor(f, 0), tileFor(f, 1)];
  assert.equal(a.querySelector('img').src, './api/cameras/cam-a/snapshot.jpg');
  assert.equal(b.querySelector('.name').textContent, 'カメラB');
  assert.equal(a.attributes['aria-pressed'], 'true');
  assert.equal(b.attributes['aria-pressed'], 'false');
  assert.equal(f.ui.poster.src, './api/cameras/cam-a/snapshot.jpg');
  assert.equal(f.sockets.length, 0);
  b.onclick();
  assert.equal(b.attributes['aria-pressed'], 'true');
  assert.equal(f.ui.label.textContent, 'カメラB');
  assert.match(f.sockets[0].url, /\/api\/cameras\/cam-b\/webrtc\?mode=view$/);
  a.onclick();
  assert.equal(f.sockets[0].closed, true);
  assert.match(f.sockets[1].url, /\/api\/cameras\/cam-a\/webrtc\?mode=view$/);
});

for (const recovers of [false, true]) {
  test(`cold poster and thumbnail get one same-URL retry ${recovers ? 'with recovery' : 'with fallback'}`, async t => {
    t.mock.timers.enable({apis: ['setTimeout']});
    const f = fixture(t);
    await f.app.init();
    const tile = tileFor(f, 0);
    const images = [f.ui.poster, tile.querySelector('img')];
    const url = './api/cameras/front-door/snapshot.jpg';
    for (const img of images) img.onerror();
    assert.equal(f.ui.poster.hidden, true);
    assert.equal(tile.classList.contains('noimg'), true);
    for (const img of images) assert.deepEqual(img.sources, [url]);
    t.mock.timers.tick(1000);
    for (const img of images) {
      assert.deepEqual(img.sources, [url, url]);
      if (recovers) img.onload(); else img.onerror();
    }
    f.app.stopView();
    t.mock.timers.tick(5000);
    for (const img of images) assert.deepEqual(img.sources, [url, url]);
    assert.equal(f.ui.poster.hidden, !recovers);
    assert.equal(tile.classList.contains('noimg'), !recovers);
  });
}

test('camera switch cancels the previous poster retry and ignores stale handlers', async t => {
  t.mock.timers.enable({apis: ['setTimeout']});
  const f = fixture(t, {cameras: twoCameras});
  await f.app.init();
  const {onerror: oldError} = f.ui.poster;
  oldError();
  tileFor(f, 1).onclick();
  oldError();
  t.mock.timers.tick(1000);
  assert.equal(f.ui.poster.hidden, false);
  assert.deepEqual(f.ui.poster.sources, ['./api/cameras/cam-a/snapshot.jpg', './api/cameras/cam-b/snapshot.jpg']);
});

test('tiles are locked while talking so an active call cannot be switched', async t => {
  const f = fixture(t, {cameras: twoCameras});
  await connectedTalk(f);
  assert.equal(tileFor(f, 1).disabled, true);
  tileFor(f, 1).onclick();
  assert.equal(f.sockets.length, 2);
  assert.equal(f.peers.some(peer => peer.closed), false);
  assert.equal(f.ui.app.dataset.state, 'talking');
});

test('compact camera query adds and opens only the requested camera', async t => {
  const f = fixture(t, {href: 'https://ha.test/ingress/token/?camera=cam-b&compact=1', cameras: twoCameras});
  let permissionRequested = false;
  f.env.navigator.mediaDevices.getUserMedia = async () => { permissionRequested = true; };
  await f.app.init();
  assert.equal(f.env.document.documentElement.classList.contains('compact'), true);
  assert.equal(f.ui.cameras.children.length, 1);
  assert.equal(tileFor(f, 0).attributes['aria-pressed'], 'true');
  assert.equal(tileFor(f, 0).querySelector('img').src, './api/cameras/cam-b/snapshot.jpg');
  assert.equal(f.ui.poster.src, './api/cameras/cam-b/snapshot.jpg');
  assert.equal(f.ui.label.textContent, 'カメラB');
  assert.equal(f.sockets.length, 1);
  assert.match(f.sockets[0].url, /\/api\/cameras\/cam-b\/webrtc\?mode=view$/);
  assert.equal(permissionRequested, false);
  assert.equal(f.ui.app.dataset.state, 'connecting');
});

for (const requested of ['missing', '']) {
  test(`compact refuses ${requested ? 'an unknown' : 'an empty'} camera query`, async t => {
    const f = fixture(t, {href: `https://ha.test/ingress/token/?compact=1&camera=${requested}`, cameras: twoCameras});
    await f.app.init();
    assert.equal(f.ui.cameras.children.length, 0);
    assert.equal(f.ui.poster.src, '');
    assert.equal(f.ui.poster.hidden, true);
    assert.equal(f.ui.view.disabled, true);
    await f.ui.view.onclick();
    assert.equal(f.sockets.length, 0);
    f.listeners.intersection([{isIntersecting: false}]);
    assert.equal(f.ui.status.textContent, '指定されたカメラを利用できません。');
    assert.equal(f.ui.status.dataset.tone, 'error');
  });
}

test('compact without a camera query still offers all cameras', async t => {
  const f = fixture(t, {href: 'https://ha.test/ingress/token/?compact=1', cameras: twoCameras});
  await f.app.init();
  assert.equal(f.ui.cameras.children.length, 2);
  assert.equal(tileFor(f, 0).attributes['aria-pressed'], 'true');
  assert.equal(f.sockets.length, 0);
});

test('standalone camera query still opens the requested camera and offers the others', async t => {
  const f = fixture(t, {href: 'https://ha.test/ingress/token/?camera=cam-b', cameras: twoCameras});
  await f.app.init();
  assert.equal(f.ui.cameras.children.length, 2);
  assert.equal(tileFor(f, 1).attributes['aria-pressed'], 'true');
  assert.match(f.sockets[0].url, /\/api\/cameras\/cam-b\/webrtc\?mode=view$/);
});

test('unknown camera query falls back to the first tile without connecting', async t => {
  const f = fixture(t, {href: 'https://ha.test/ingress/token/?camera=missing', cameras: twoCameras});
  await f.app.init();
  assert.equal(f.sockets.length, 0);
  assert.equal(f.env.document.documentElement.classList.contains('compact'), false);
  assert.equal(tileFor(f, 0).attributes['aria-pressed'], 'true');
});

test('same-origin parent visitor message highlights a tile without touching calls', async t => {
  const f = fixture(t, {cameras: twoCameras});
  f.env.parent = {location: {origin: 'https://ha.test'}};
  const track = await connectedTalk(f);
  const post = (data, origin = 'https://ha.test', source = f.env.parent) => f.listeners.message({data, origin, source});
  post({type: 'reolink-intercom', camera: 'cam-b', visitor: true}, 'https://evil.test');
  post({type: 'reolink-intercom', camera: 'cam-b', visitor: true}, 'https://ha.test', {});
  post({type: 'reolink-intercom', camera: 'cam-b', visitor: 'yes'});
  assert.equal(tileFor(f, 1).classList.contains('ringing'), false);
  post({type: 'reolink-intercom', camera: 'cam-b', visitor: true});
  assert.equal(tileFor(f, 1).classList.contains('ringing'), true);
  assert.equal(tileFor(f, 0).attributes['aria-pressed'], 'true');
  assert.equal(f.ui.status.textContent, '通話中です。');
  assert.equal(track.enabled, true);
  assert.equal(f.peers.some(peer => peer.closed), false);
  post({type: 'reolink-intercom', camera: 'cam-b', visitor: false});
  assert.equal(tileFor(f, 1).classList.contains('ringing'), false);
});

test('idle visitor message announces the ringing camera', async t => {
  const f = fixture(t, {cameras: twoCameras});
  f.env.parent = {location: {origin: 'https://ha.test'}};
  await f.app.init();
  f.listeners.message({data: {type: 'reolink-intercom', camera: 'cam-b', visitor: true}, origin: 'https://ha.test', source: f.env.parent});
  assert.equal(f.ui.status.textContent, 'カメラBに来客です。');
  assert.equal(f.sockets.length, 0);
});

test('connected talk reports intercom/ready exactly once on the talk socket', async t => {
  const f = fixture(t);
  await connectedTalk(f);
  connected(f.peers[1]);
  const ready = f.sockets[1].sent.filter(msg => msg.type === 'intercom/ready');
  assert.deepEqual(ready, [{type: 'intercom/ready', value: 'connected'}]);
  assert.equal(f.sockets[0].sent.some(msg => msg.type === 'intercom/ready'), false);
});

test('talk does not report ready before the answer is applied', async t => {
  const f = fixture(t);
  await connectedView(f);
  microphone(f);
  await f.app.startTalk();
  await f.sockets[1].onopen();
  connected(f.peers[1]);
  assert.equal(f.sockets[1].sent.some(msg => msg.type === 'intercom/ready'), false);
});

test('Home Assistant theme variables are copied only from a same-origin parent', async t => {
  const f = fixture(t);
  const values = {'--primary-color': ' #ffc107 ', '--card-background-color': '#1c1c1c', '--error-color': 'url(https://x)'};
  f.env.getComputedStyle = () => ({getPropertyValue: name => values[name] ?? '', colorScheme: 'dark'});
  f.env.parent = {location: {origin: 'https://ha.test'}, document: {documentElement: {}}};
  await f.app.init();
  const props = f.env.document.documentElement.style.props;
  assert.equal(props['--primary-color'], '#ffc107');
  assert.equal(props['--card-background-color'], '#1c1c1c');
  assert.equal(props['--error-color'], undefined);
  assert.equal(props['color-scheme'], 'dark');

  const g = fixture(t);
  g.env.getComputedStyle = () => { throw new Error('should not read'); };
  g.env.parent = {get location() { throw new Error('cross-origin'); }};
  await g.app.init();
  assert.deepEqual(g.env.document.documentElement.style.props, {});
  assert.equal(g.ui.cameras.children.length, 1);
});
