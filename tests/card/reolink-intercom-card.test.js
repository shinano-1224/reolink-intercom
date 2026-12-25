'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname,
  '../../custom_components/reolink_intercom/www/reolink-intercom-card.js'), 'utf8');
const cardType = 'reolink-intercom-card';
const flush = () => new Promise(resolve => setImmediate(resolve));

class Element extends EventTarget {
  constructor(tagName) {
    super();
    this.tagName = tagName;
    this.children = [];
    this.attributes = {};
    this.hidden = false;
    if (tagName === 'iframe') {
      this.messages = [];
      this.contentWindow = {
        postMessage: (message, origin) => this.messages.push({message, origin})
      };
    }
  }

  attachShadow() {
    this.shadowRoot = new Element('shadow-root');
    return this.shadowRoot;
  }

  append(...children) {
    for (const child of children) {
      this.insertBefore(child, null);
    }
  }

  insertBefore(child, reference) {
    child.parentNode = this;
    const index = reference === null ? this.children.length : this.children.indexOf(reference);
    this.children.splice(index, 0, child);
  }

  remove() {
    this.parentNode.children = this.parentNode.children.filter(child => child !== this);
    this.parentNode = undefined;
  }

  setAttribute(name, value) {
    this.attributes[name] = String(value);
  }

  click() {
    if (!this.disabled) this.dispatchEvent(new Event('click'));
  }

  all(tagName) {
    return this.children.flatMap(child => [
      ...(child.tagName === tagName ? [child] : []), ...child.all(tagName)
    ]);
  }
}

function fixture(t, href = 'https://ha.test/intercom-home/doors') {
  const elements = new Map();
  const location = new URL(href);
  const document = Object.assign(new EventTarget(), {
    cookie: '',
    createElement(tagName) {
      const Constructor = elements.get(tagName);
      return Constructor ? new Constructor() : new Element(tagName);
    }
  });
  const window = Object.assign(new EventTarget(), {
    location, isSecureContext: location.protocol === 'https:', navigator: {}
  });
  const cookies = [];
  const timers = new Map();
  const timeouts = new Map();
  let timerId = 0;
  Object.defineProperty(document, 'cookie', {
    set(value) { cookies.push(value); }
  });
  vm.runInNewContext(source, {
    HTMLElement: Element, document, window, location, URL, URLSearchParams, CustomEvent,
    customElements: {
      define: (name, Constructor) => elements.set(name, Constructor),
      get: name => elements.get(name)
    },
    setInterval(callback) {
      timers.set(++timerId, callback);
      return timerId;
    },
    clearInterval(id) { timers.delete(id); },
    setTimeout(callback, delay) {
      timeouts.set(++timerId, {callback, delay});
      return timerId;
    },
    clearTimeout(id) { timeouts.delete(id); }
  });

  const states = {};
  for (const [camera, label] of [['gate', '玄関'], ['garage', '車庫']]) {
    states['camera.' + camera] = {state: 'idle', attributes: {friendly_name: label}};
    states['binary_sensor.' + camera + '_visitor'] = {state: 'off', attributes: {}};
    states['binary_sensor.' + camera + '_calling'] = {
      state: 'off',
      attributes: {
        camera_entity_id: 'camera.' + camera,
        visitor_entity_id: 'binary_sensor.' + camera + '_visitor',
        camera_id: camera,
        addon_slug: 'local_reolink_intercom'
      }
    };
  }

  const requests = [];
  const hass = {
    user: {id: 'admin-id', is_admin: true}, states,
    async callWS(request) {
      requests.push({...request});
      if (request.type === 'supervisor/ingress/info') {
        return {ingress_url: '/api/hassio_ingress/fixture'};
      }
      return {session: 'test-session'};
    }
  };
  const Card = elements.get(cardType);
  function mount(config = {}, instanceHass = hass) {
    const card = new Card();
    card.setConfig({type: 'custom:' + cardType, ...config});
    card.hass = instanceHass;
    card.connectedCallback();
    t.after(() => card.disconnectedCallback());
    return card;
  }
  return {Card, cookies, document, hass, location, mount, requests, states, timers, timeouts, window};
}

const frames = card => card.shadowRoot.all('iframe');
const setupURL = 'https://ha.test/intercom-home/doors?setup=1';

function openCheck(card, index = 0) {
  const details = card.shadowRoot.all('details')[index];
  assert.ok(details, 'camera setup check exists');
  details.open = true;
  details.dispatchEvent(new Event('toggle'));
  return details;
}

function microphone(f) {
  const tracks = [{stops: 0, stop() { this.stops++; }}];
  const stream = {getTracks: () => tracks};
  const requests = [];
  const contexts = [];
  f.window.navigator = {
    permissions: {query: async ({name}) => {
      assert.equal(name, 'microphone');
      return {state: 'prompt'};
    }},
    mediaDevices: {getUserMedia: constraints => new Promise((resolve, reject) => {
      requests.push({constraints, grant: () => resolve(stream), deny: reject});
    })}
  };
  f.window.AudioContext = class {
    constructor() { contexts.push(this); }
    createMediaStreamSource(input) {
      assert.equal(input, stream);
      return {
        connect: destination => assert.equal(destination, this.analyser),
        disconnect() {}
      };
    }
    createAnalyser() {
      return this.analyser = {fftSize: 2048, getFloatTimeDomainData: data => { data[0] = -0.5; }};
    }
    async close() { this.closed = true; }
  };
  return {tracks, requests, contexts};
}

function assertVisitor(frame, camera, visitor) {
  const {message, origin} = frame.messages.at(-1);
  assert.deepEqual({...message}, {type: 'reolink-intercom', camera, visitor});
  assert.equal(origin, 'https://ha.test');
}

test('registers a visual editor with a native camera selector and clears to multi-camera mode', async t => {
  const f = fixture(t);
  assert.equal(f.window.customCards[0].type, cardType);
  const editor = await f.Card.getConfigElement();
  editor.setConfig({type: 'custom:' + cardType, entity: 'camera.gate', grid_options: {columns: 6}});
  editor.hass = f.hass;
  const [selector] = editor.shadowRoot.all('ha-selector');
  assert.equal(selector.hass, f.hass);
  assert.equal(selector.selector.entity.filter[0].domain, 'camera');
  assert.equal(selector.required, false);
  assert.equal(selector.value, 'camera.gate');
  assert.equal(selector.label, 'カメラ');

  const changes = [];
  editor.addEventListener('config-changed', event => changes.push(event));
  const choose = value => selector.dispatchEvent(new CustomEvent('value-changed', {
    detail: {value}, bubbles: true, composed: true
  }));
  choose('light.gate');
  assert.equal(changes.length, 0);
  choose('camera.garage');
  assert.equal(changes[0].detail.config.entity, 'camera.garage');
  assert.equal(changes[0].detail.config.grid_options.columns, 6);
  assert.equal(changes[0].bubbles, true);
  assert.equal(changes[0].composed, true);
  choose(undefined);
  assert.equal(Object.hasOwn(changes[1].detail.config, 'entity'), false);
});

test('uses Supervisor ingress and reflects visitor changes without reloading the iframe', async t => {
  const f = fixture(t, 'https://ha.test/intercom-home/doors?camera=garage');
  const card = f.mount({entity: 'camera.gate'});
  await flush();
  assert.deepEqual(f.requests, [
    {type: 'supervisor/ingress/info', slug: 'local_reolink_intercom'},
    {type: 'supervisor/ingress/session', slug: 'local_reolink_intercom'}
  ]);
  assert.deepEqual(f.cookies, ['ingress_session=test-session;path=/api/hassio_ingress/;SameSite=Strict;Secure']);
  const [frame] = frames(card);
  assert.equal(frame.src, '/api/hassio_ingress/fixture/?compact=1&camera=gate');
  assert.equal(frame.attributes.allow, 'microphone; fullscreen');
  assert.equal(frame.allowFullscreen, true);
  assert.equal(frame.messages.length, 0);
  assert.equal(card.shadowRoot.all('ha-card').length, 1);
  frame.dispatchEvent(new Event('load'));
  assertVisitor(frame, 'gate', false);

  const statuses = () => card.shadowRoot.all('span').map(element => element.textContent);
  assert.ok(!statuses().includes('来客あり'));
  f.states['binary_sensor.gate_calling'].state = 'on';
  card.hass = {...f.hass};
  assert.equal(frame.messages.length, 1);

  f.states['binary_sensor.gate_visitor'].state = 'on';
  card.hass = {...f.hass};
  assert.ok(statuses().includes('来客あり'));
  assert.equal(frames(card)[0], frame);
  assertVisitor(frame, 'gate', true);
  assert.equal(frame.messages.length, 2);
  card.hass = {...f.hass};
  assert.equal(frame.messages.length, 2);
  f.states['binary_sensor.gate_visitor'].state = 'off';
  card.hass = {...f.hass};
  assertVisitor(frame, 'gate', false);
  assert.equal(f.requests.length, 2);
});

test('multi-camera shows all tiles by default and selects a mapped camera on dashboard navigation', async t => {
  const f = fixture(t);
  const card = f.mount();
  await flush();
  const [gate, garage] = frames(card);
  assert.equal(gate.src, '/api/hassio_ingress/fixture/?compact=1&camera=gate');
  assert.equal(garage.src, '/api/hassio_ingress/fixture/?compact=1&camera=garage');
  f.states['binary_sensor.garage_visitor'].state = 'on';
  card.hass = {...f.hass};
  f.location.search = '?camera=garage';
  f.window.dispatchEvent(new Event('location-changed'));
  assert.deepEqual(frames(card), [garage]);
  garage.dispatchEvent(new Event('load'));
  assertVisitor(garage, 'garage', true);

  f.location.search = '?camera=https%3A%2F%2Foutside.test';
  f.window.dispatchEvent(new Event('popstate'));
  await flush();
  const all = frames(card);
  assert.equal(all.length, 2);
  assert.ok(all.includes(garage));
  assert.ok(all.every(frame => frame.src.startsWith('/api/hassio_ingress/fixture/?compact=1&camera=')));
  assert.equal(f.requests.length, 2);
});

test('non-admins and unmapped cameras never call Supervisor', t => {
  const f = fixture(t);
  const restricted = f.mount({}, {...f.hass, user: {is_admin: false}});
  const unmapped = f.mount({entity: 'camera.missing'});
  assert.equal(frames(restricted).length, 0);
  assert.equal(frames(unmapped).length, 0);
  assert.deepEqual(f.requests, []);
  assert.throws(() => f.mount({entity: 'https://outside.test'}), /カメラ/);
});

test('ignores a late ingress result after disconnect and rejects off-origin ingress URLs', async t => {
  const f = fixture(t);
  let resolveInfo;
  const disconnected = f.mount({entity: 'camera.gate'}, {
    ...f.hass,
    callWS: () => new Promise(resolve => { resolveInfo = resolve; })
  });
  disconnected.disconnectedCallback();
  resolveInfo({ingress_url: '/api/hassio_ingress/fixture'});
  const unsafe = f.mount({entity: 'camera.gate'}, {
    ...f.hass,
    callWS: async request => {
      f.requests.push({...request});
      return {ingress_url: 'https://outside.test/api/hassio_ingress/fixture'};
    }
  });
  await flush();
  assert.equal(frames(disconnected).length, 0);
  assert.equal(frames(unsafe).length, 0);
  assert.deepEqual(f.cookies, []);
  assert.equal(f.requests.length, 1);
});

test('uses the admin session API if the dedicated command is unavailable', async t => {
  const f = fixture(t, 'http://ha.test/intercom-home/doors');
  const callWS = async request => {
    if (request.type === 'supervisor/ingress/session') {
      f.requests.push({...request});
      throw {code: 'unknown_command'};
    }
    return f.hass.callWS(request);
  };
  const card = f.mount({entity: 'camera.gate'}, {...f.hass, callWS});
  await flush();
  assert.deepEqual(f.requests.at(-1), {
    type: 'supervisor/api', endpoint: '/ingress/session', method: 'post'
  });
  assert.deepEqual(f.cookies, ['ingress_session=test-session;path=/api/hassio_ingress/;SameSite=Strict']);
  assert.equal(frames(card).length, 1);
});

test('keeps the session alive and stops refreshing after disconnect', async t => {
  const f = fixture(t);
  const card = f.mount({entity: 'camera.gate'});
  await flush();
  const [frame] = frames(card);
  const [refresh] = f.timers.values();
  await refresh();
  assert.deepEqual(f.requests.at(-1), {
    type: 'supervisor/ingress/validate_session', session: 'test-session'
  });
  assert.equal(frames(card)[0], frame);
  card.disconnectedCallback();
  assert.equal(f.timers.size, 0);
});

test('renews an expired cookie without interrupting the live iframe', async t => {
  const f = fixture(t);
  const hass = {...f.hass, async callWS(request) {
    if (request.type === 'supervisor/ingress/validate_session') {
      throw {code: 'unknown_error'};
    }
    if (request.type === 'supervisor/ingress/session' && f.cookies.length) {
      return {session: 'renewed-session'};
    }
    return f.hass.callWS(request);
  }};
  const card = f.mount({entity: 'camera.gate'}, hass);
  await flush();
  const [frame] = frames(card);
  const [refresh] = f.timers.values();
  await refresh();
  assert.match(f.cookies.at(-1), /^ingress_session=renewed-session;/);
  assert.equal(frames(card)[0], frame);
});

test('switching to editor preview releases the live iframe', async t => {
  const f = fixture(t);
  const card = f.mount({entity: 'camera.gate'});
  await flush();
  assert.equal(frames(card).length, 1);
  card.preview = true;
  assert.equal(frames(card).length, 0);
  assert.equal(f.timers.size, 0);
  await flush();
  assert.equal(f.requests.length, 2);
});

test('shows Japanese setup checks for configured cameras only on the opt-in doors route', async t => {
  const f = fixture(t);
  const card = f.mount();
  await flush();
  const original = frames(card);
  const checks = () => card.shadowRoot.all('details');
  assert.equal(checks().length, 0);

  f.location.search = '?setup=1&camera=garage';
  f.window.dispatchEvent(new Event('location-changed'));
  const gate = openCheck(card);
  assert.equal(checks().length, 2);
  assert.deepEqual(frames(card), original);
  assert.ok(gate.parentNode.children.indexOf(original[0]) < gate.parentNode.children.indexOf(gate));
  const guidance = gate.all('p').map(element => element.textContent).join(' ');
  assert.match(guidance, /ライブ表示.*通話開始.*通話終了/);
  assert.match(guidance, /Reolink Intercom の来訪通知.*来訪センサー.*呼び出しセンサー.*Companion App/);

  f.location.pathname = '/other/doors';
  f.window.dispatchEvent(new Event('popstate'));
  assert.equal(checks().length, 0);

  f.location.pathname = '/intercom-home/doors';
  const configured = f.mount({entity: 'camera.garage'});
  assert.equal(configured.shadowRoot.all('details').length, 1);
  configured.preview = true;
  assert.equal(configured.shadowRoot.all('details').length, 0);
});

test('reads actual decoded dimensions and live inbound track metadata from the iframe', async t => {
  const f = fixture(t, setupURL);
  const card = f.mount({entity: 'camera.gate'});
  await flush();
  const [frame] = frames(card);
  const check = openCheck(card);
  const [videoStatus, audioStatus, secureStatus, permissionStatus] = check.all('dd');
  assert.match(videoStatus.textContent, /確認できません/);
  assert.equal(secureStatus.textContent, '安全なコンテキスト');
  await flush();
  assert.match(permissionStatus.textContent, /取得できません/);

  const track = {readyState: 'live', muted: true, stop() { assert.fail('remote track must stay untouched'); }};
  const video = {
    readyState: 1, videoWidth: 2560, videoHeight: 1920,
    srcObject: {getAudioTracks: () => [track]}
  };
  frame.contentDocument = {querySelector: selector => {
    assert.equal(selector, 'video#video');
    return video;
  }};
  const refresh = [...f.timers.values()].at(-1);
  refresh();
  assert.match(videoStatus.textContent, /ライブ表示待ち/);
  assert.match(audioStatus.textContent, /あり.*再生音は手動で確認/);

  video.readyState = 2;
  refresh();
  assert.equal(videoStatus.textContent, '2560 × 1920 px');
  video.videoWidth = 1280;
  video.videoHeight = 960;
  track.readyState = 'ended';
  refresh();
  assert.equal(videoStatus.textContent, '1280 × 960 px');
  assert.match(audioStatus.textContent, /^なし/);
  video.srcObject = null;
  refresh();
  assert.match(videoStatus.textContent, /ライブ表示待ち/);
  assert.match(audioStatus.textContent, /ライブ表示待ち/);
  assert.equal(frame.messages.length, 0);

  Object.defineProperty(frame, 'contentDocument', {get() { throw new DOMException('', 'SecurityError'); }});
  refresh();
  assert.equal(videoStatus.textContent, '確認できません');
  assert.equal(audioStatus.textContent, '確認できません');
});

test('reports an insecure context and does not request microphone access there', async t => {
  const f = fixture(t, setupURL.replace('https:', 'http:'));
  const mic = microphone(f);
  const check = openCheck(f.mount({entity: 'camera.gate'}));
  const [, , secure] = check.all('dd');
  assert.match(secure.textContent, /HTTPS/);
  const [start] = check.all('button');
  assert.equal(start.disabled, true);
  start.click();
  assert.equal(mic.requests.length, 0);
});

test('measures microphone level only on explicit click and releases it after five seconds', async t => {
  const f = fixture(t, setupURL);
  const mic = microphone(f);
  const card = f.mount({entity: 'camera.gate'});
  await flush();
  const check = openCheck(card);
  const [start, cancel] = check.all('button');
  const [level] = check.all('meter');
  await flush();
  assert.match(check.all('dd')[3].textContent, /確認を求めます/);
  assert.match(check.all('p').map(element => element.textContent).join(' '), /送信・録音はしません/);
  assert.equal(mic.requests.length, 0);

  start.click();
  assert.equal(mic.requests.length, 1);
  assert.deepEqual({...mic.requests[0].constraints}, {audio: true, video: false});
  assert.equal(cancel.disabled, false);
  mic.requests[0].grant();
  await flush();
  [...f.timers.values()].at(-1)();
  assert.equal(level.value, 50);
  const [timeout] = f.timeouts.values();
  assert.equal(timeout.delay, 5000);
  timeout.callback();
  assert.equal(mic.tracks[0].stops, 1);
  assert.equal(mic.contexts[0].closed, true);
  assert.equal(f.timeouts.size, 0);
  assert.equal(cancel.disabled, true);
  assert.equal(start.disabled, false);
  assert.equal(frames(card)[0].messages.length, 0);
});

test('reports denied microphone permission and releases the unused audio context', async t => {
  const f = fixture(t, setupURL);
  const mic = microphone(f);
  const check = openCheck(f.mount({entity: 'camera.gate'}));
  const [start, cancel] = check.all('button');
  start.click();
  f.window.navigator.permissions.query = async () => ({state: 'denied'});
  mic.requests[0].deny(new DOMException('', 'NotAllowedError'));
  await flush();
  assert.match(check.all('dd')[3].textContent, /ブロック中/);
  assert.match(check.all('div').find(element => element.attributes.role === 'status').textContent,
    /マイクを使用できません/);
  assert.equal(mic.contexts[0].closed, true);
  assert.equal(start.disabled, false);
  assert.equal(cancel.disabled, true);
  assert.equal(f.timeouts.size, 0);
});

for (const [label, stop, whilePending] of [
  ['cancel before browser permission resolves', (_f, _card, check) => check.all('button')[1].click(), true],
  ['document hidden', f => {
    f.document.hidden = true;
    f.document.dispatchEvent(new Event('visibilitychange'));
  }, false],
  ['page hidden', f => f.window.dispatchEvent(new Event('pagehide')), false],
  ['card disconnected', (_f, card) => card.disconnectedCallback(), false],
  ['setup check closed', (_f, _card, check) => {
    check.open = false;
    check.dispatchEvent(new Event('toggle'));
  }, false],
  ['leaving setup mode', f => {
    f.location.search = '';
    f.window.dispatchEvent(new Event('location-changed'));
  }, true]
]) {
  test(`releases the microphone on ${label}`, async t => {
    const f = fixture(t, setupURL);
    const mic = microphone(f);
    const card = f.mount({entity: 'camera.gate'});
    await flush();
    const check = openCheck(card);
    check.all('button')[0].click();
    if (!whilePending) {
      mic.requests[0].grant();
      await flush();
      assert.equal(f.timeouts.size, 1);
    }
    stop(f, card, check);
    if (whilePending) {
      mic.requests[0].grant();
      await flush();
    }
    assert.equal(mic.tracks[0].stops, 1);
    assert.equal(mic.contexts[0].closed, true);
    assert.equal(f.timeouts.size, 0);
  });
}
