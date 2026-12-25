const cardTag = 'reolink-intercom-card';
const editorTag = 'reolink-intercom-card-editor';
const cameraEntity = /^camera\.[a-z0-9_]+$/;
const ingressPath = '/api/hassio_ingress/';
const defaultSlug = 'local_reolink_intercom';

function getMappings(hass) {
  const mappings = new Map();
  for (const [sensor, state] of Object.entries(hass.states)) {
    if (!sensor.startsWith('binary_sensor.')) continue;
    const platform = hass.entities?.[sensor]?.platform;
    if (platform && platform !== 'reolink_intercom') continue;
    const {
      camera_entity_id: entity, camera_id: camera,
      visitor_entity_id: visitorEntity, addon_slug: slug = defaultSlug
    } = state.attributes;
    if (typeof entity !== 'string' || !cameraEntity.test(entity) || !hass.states[entity]) continue;
    if (typeof camera !== 'string' || !camera || typeof visitorEntity !== 'string') continue;
    if (typeof slug !== 'string' || !/^[a-z0-9_-]+$/.test(slug)) continue;
    mappings.set(entity, {entity, camera, slug, visitorEntity});
  }
  return mappings;
}

async function fetchIngressPath(hass, slug) {
  const {ingress_url: value} = await hass.callWS({type: 'supervisor/ingress/info', slug});
  if (typeof value !== 'string') throw new Error('Missing ingress URL');
  const url = new URL(value, location.origin);
  const tokenPath = url.pathname.slice(ingressPath.length);
  if (url.origin !== location.origin || !url.pathname.startsWith(ingressPath) ||
      !/^[a-zA-Z0-9_-]+\/?$/.test(tokenPath)) {
    throw new Error('Invalid ingress URL');
  }
  return url.pathname.endsWith('/') ? url.pathname : url.pathname + '/';
}

async function createIngressSession(hass, slug) {
  let result;
  try {
    result = await hass.callWS({type: 'supervisor/ingress/session', slug});
  } catch (error) {
    if (error?.code !== 'unknown_command') throw error;
    result = await hass.callWS({
      type: 'supervisor/api', endpoint: '/ingress/session', method: 'post'
    });
  }
  if (typeof result?.session !== 'string' || !/^[a-zA-Z0-9_-]+$/.test(result.session)) {
    throw new Error('Invalid ingress session');
  }
  return result.session;
}

function writeIngressCookie(session) {
  const secure = location.protocol === 'https:' ? ';Secure' : '';
  document.cookie = 'ingress_session=' + session + ';path=' + ingressPath + ';SameSite=Strict' + secure;
}

function setupText(tag, text) {
  const element = document.createElement(tag);
  element.textContent = text;
  return element;
}

class CameraSetupCheck {
  #getFrame;
  #video;
  #audio;
  #permission;
  #permissionRead = 0;
  #start;
  #cancel;
  #level;
  #micStatus;
  #readTimer;
  #mic;

  constructor(getFrame) {
    this.#getFrame = getFrame;
    this.root = document.createElement('details');
    this.root.className = 'setup';
    const summary = document.createElement('summary');
    const icon = document.createElement('ha-icon');
    icon.setAttribute('icon', 'mdi:clipboard-check-outline');
    icon.setAttribute('aria-hidden', 'true');
    summary.append(icon, setupText('span', 'セットアップ確認'));

    const checks = document.createElement('dl');
    checks.setAttribute('aria-live', 'polite');
    const check = (label, value) => {
      const row = document.createElement('div');
      const result = setupText('dd', value);
      row.append(setupText('dt', label), result);
      checks.append(row);
      return result;
    };
    this.#video = check('ライブ映像の解像度', 'ライブ表示待ち');
    this.#audio = check('受信音声トラック', 'ライブ表示待ち');
    check('接続の安全性', window.isSecureContext ? '安全なコンテキスト' : 'HTTPS で開いてください');
    this.#permission = check('このページのマイク権限', '確認中…');

    const mic = document.createElement('div');
    mic.className = 'setup-mic';
    this.#start = setupText('button', 'マイク入力を測る');
    this.#start.type = 'button';
    this.#start.addEventListener('click', this.#startMic);
    this.#cancel = setupText('button', 'キャンセル');
    this.#cancel.type = 'button';
    this.#cancel.disabled = true;
    this.#cancel.addEventListener('click', () => this.#stopMic('測定を中止しました。'));
    this.#level = document.createElement('meter');
    this.#level.max = 100;
    this.#level.setAttribute('aria-label', 'マイク入力レベル');
    this.#micStatus = setupText('div', '');
    this.#micStatus.setAttribute('role', 'status');
    mic.append(
      setupText('h3', 'マイク入力（任意）'),
      setupText('p', '「マイク入力を測る」を押し、ブラウザーに確認が表示されたら許可してください。最大 5 秒間、この端末で入力レベルだけを測ります。この測定では送信・録音はしません。'),
      this.#start, this.#cancel, this.#level, this.#micStatus
    );

    this.root.append(
      summary,
      setupText('p', '上の画面で「ライブ表示」を押してください。映像と受信音声トラックの状態が更新されます。'),
      checks, mic,
      setupText('h3', '通話の確認'),
      setupText('p', 'ライブ表示中にスピーカーのミュートを解除し、「通話開始」を押します。ドアホン側の人とお互いの声が聞こえるか確認し、「通話終了」を押してください。'),
      setupText('h3', 'スマートフォンの通知'),
      setupText('p', 'Home Assistant の「設定 → オートメーションとシーン → ブループリント」で「Reolink Intercom の来訪通知」からオートメーションを作成します。このカメラの来訪センサー、呼び出しセンサー、通知先の Companion App 端末を選びます。ドアベルを押し、通知をタップしてこのカメラが開くことを確認してください。')
    );
    this.root.addEventListener('toggle', this.sync);
  }

  sync = event => {
    if (!this.root.open || document.hidden || event.type === 'pagehide') {
      this.#pause();
      return;
    }
    if (this.#readTimer !== undefined) return;
    this.#start.disabled = !this.#canMeasure;
    if (!this.#canMeasure) this.#micStatus.textContent = 'この環境ではマイク入力を測れません。';
    this.#checkPermission();
    this.#readLive();
    this.#readTimer = setInterval(this.#readLive, 1000);
  };

  remove() {
    this.root.removeEventListener('toggle', this.sync);
    this.#pause();
    this.root.remove();
  }

  #pause() {
    clearInterval(this.#readTimer);
    this.#readTimer = undefined;
    this.#permissionRead++;
    this.#stopMic('測定を中止しました。');
  }

  #readLive = () => {
    let resolution = 'ライブ表示待ち';
    let audio = 'ライブ表示待ち';
    try {
      const frame = this.#getFrame();
      const frameDocument = frame?.contentDocument;
      if (frame && !frameDocument) resolution = audio = '確認できません';
      const video = frameDocument?.querySelector('video#video');
      const stream = video?.srcObject;
      if (stream) {
        if (video.readyState >= 2 && video.videoWidth > 0 && video.videoHeight > 0) {
          resolution = `${video.videoWidth} × ${video.videoHeight} px`;
        }
        const tracks = stream.getAudioTracks?.();
        audio = tracks?.some(track => track.readyState === 'live')
          ? 'あり（再生音は手動で確認してください）' : 'なし';
      }
    } catch {
      resolution = audio = '確認できません';
    }
    if (this.#video.textContent !== resolution) this.#video.textContent = resolution;
    if (this.#audio.textContent !== audio) this.#audio.textContent = audio;
  };

  async #checkPermission() {
    const read = ++this.#permissionRead;
    let state;
    try {
      state = (await window.navigator.permissions?.query({name: 'microphone'}))?.state;
    } catch {
      // Some browsers can use a microphone without reporting its permission state.
    }
    if (read !== this.#permissionRead) return;
    this.#permission.textContent = {
      granted: '許可済み', denied: 'ブロック中（サイトのマイク設定を確認）',
      prompt: '使用時にブラウザーが確認を求めます'
    }[state] ?? 'ブラウザーから権限の状態を取得できません';
  }

  get #canMeasure() {
    return window.isSecureContext && typeof window.AudioContext === 'function' &&
      typeof window.navigator.mediaDevices?.getUserMedia === 'function';
  }

  #startMic = async () => {
    if (this.#mic || !this.root.open || document.hidden || !this.#canMeasure) return;
    const run = this.#mic = {peak: 0};
    this.#start.disabled = true;
    this.#cancel.disabled = false;
    this.#level.value = 0;
    this.#micStatus.textContent = 'マイクの許可を確認中…';
    const fail = error => {
      if (this.#mic !== run) return;
      this.#stopMic(error?.name === 'NotAllowedError'
        ? 'マイクを使用できません。ブラウザーのマイク許可を確認してください。'
        : 'マイク入力を測れませんでした。');
    };
    try {
      run.context = new window.AudioContext();
      if (run.context.state === 'suspended') run.context.resume().catch(fail);
      const stream = await window.navigator.mediaDevices.getUserMedia({audio: true, video: false});
      if (this.#mic !== run) {
        for (const track of stream.getTracks()) track.stop();
        return;
      }
      run.stream = stream;
      if (!this.root.open || document.hidden) {
        this.#stopMic('測定を中止しました。');
        return;
      }
      run.timeout = setTimeout(() => this.#stopMic(`測定終了（最大 ${run.peak}%）`), 5000);
      run.source = run.context.createMediaStreamSource(stream);
      const analyser = run.context.createAnalyser();
      run.source.connect(analyser);
      const samples = new Float32Array(analyser.fftSize);
      run.timer = setInterval(() => {
        analyser.getFloatTimeDomainData(samples);
        const peak = samples.reduce((max, value) => Math.max(max, Math.abs(value)), 0);
        this.#level.value = Math.min(100, Math.round(peak * 100));
        run.peak = Math.max(run.peak, this.#level.value);
      }, 100);
      this.#micStatus.textContent = '測定中。マイクに向かって話してください。';
      this.#checkPermission();
    } catch (error) {
      fail(error);
    }
  };

  #stopMic(message) {
    const run = this.#mic;
    if (!run) return;
    this.#mic = undefined;
    clearTimeout(run.timeout);
    clearInterval(run.timer);
    for (const track of run.stream?.getTracks() ?? []) track.stop();
    run.source?.disconnect();
    run.context?.close().catch(() => {});
    this.#start.disabled = !this.#canMeasure;
    this.#cancel.disabled = true;
    this.#level.value = run.peak;
    this.#micStatus.textContent = message;
    if (this.#readTimer !== undefined) this.#checkPermission();
  }
}

class ReolinkIntercomCard extends HTMLElement {
  #hass;
  #config;
  #active = false;
  #preview = false;
  #tiles = new Map();
  #ingress;
  #message;
  #grid;

  constructor() {
    super();
    const root = this.attachShadow({mode: 'open'});
    const style = document.createElement('style');
    style.textContent = `
      .heading, .label {
        display: flex;
        align-items: center;
        gap: 8px;
        padding: 12px 16px;
      }
      .heading { font-weight: 600; font-size: 1.2em; }
      .label { justify-content: space-between; font-weight: 500; }
      .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 280px), 1fr)); }
      .tile { min-width: 0; border-top: 1px solid var(--divider-color); container-type: inline-size; }
      .visitor { color: var(--warning-color, var(--primary-color)); }
      .message { padding: 0 16px 12px; color: var(--secondary-text-color); }
      .setup {
        margin: 8px 12px 12px;
        padding: 0 12px;
        border: 1px solid var(--divider-color);
        border-radius: 12px;
        background: var(--secondary-background-color, var(--card-background-color));
        color: var(--primary-text-color);
      }
      .setup summary { padding: 12px 0; cursor: pointer; font-weight: 600; }
      .setup ha-icon { --mdc-icon-size: 20px; margin: 0 6px; vertical-align: middle; color: var(--primary-color); }
      .setup h3 { font-size: 1em; margin: 14px 0 4px; }
      .setup p { margin: 0 0 12px; color: var(--secondary-text-color); }
      .setup dl { margin: 0; }
      .setup dl div {
        display: flex;
        flex-wrap: wrap;
        justify-content: space-between;
        gap: 2px 12px;
        padding: 6px 0;
        border-top: 1px solid var(--divider-color);
      }
      .setup dt { font-weight: 500; }
      .setup dd { margin: 0; }
      .setup-mic { border-block: 1px solid var(--divider-color); padding-bottom: 10px; }
      .setup button {
        font: inherit;
        color: var(--primary-text-color);
        background: var(--card-background-color);
        border: 1px solid var(--primary-color);
        border-radius: 8px;
        padding: 8px 12px;
        margin: 0 6px 6px 0;
        cursor: pointer;
      }
      .setup button:disabled { opacity: .5; cursor: default; }
      .setup :focus-visible { outline: 2px solid var(--primary-color); outline-offset: 2px; }
      .setup meter { display: block; width: 100%; height: 14px; }
      .setup-mic [role=status] { margin-top: 4px; }
      /* The 4:3 stage uses the tile width. Reserve room below for status and controls. */
      iframe { display: block; border: 0; width: 100%; height: calc(75cqw + 168px); }
    `;
    const card = document.createElement('ha-card');
    const heading = document.createElement('div');
    heading.className = 'heading';
    const icon = document.createElement('ha-icon');
    icon.setAttribute('icon', 'mdi:doorbell-video');
    icon.setAttribute('aria-hidden', 'true');
    const title = document.createElement('span');
    title.textContent = 'インターホン';
    heading.append(icon, title);
    this.#message = document.createElement('div');
    this.#message.className = 'message';
    this.#message.setAttribute('role', 'status');
    this.#grid = document.createElement('div');
    this.#grid.className = 'grid';
    card.append(heading, this.#message, this.#grid);
    root.append(style, card);
  }

  static async getConfigElement() {
    if (!customElements.get('ha-selector')) {
      await customElements.get('hui-tile-card')?.getConfigElement?.();
    }
    return document.createElement(editorTag);
  }

  static getStubConfig() {
    return {};
  }

  setConfig(config) {
    if (config.entity !== undefined &&
        (typeof config.entity !== 'string' || !cameraEntity.test(config.entity))) {
      throw new Error('カメラエンティティを選択してください。');
    }
    this.#config = config;
    this.#render();
  }

  set hass(hass) {
    this.#hass = hass;
    this.#render();
  }

  set preview(preview) {
    if (preview && this.#ingress) this.#clearIngress();
    this.#preview = preview;
    this.#render();
  }

  getCardSize() {
    return 7;
  }

  connectedCallback() {
    this.#active = true;
    window.addEventListener('location-changed', this.#render);
    window.addEventListener('popstate', this.#render);
    window.addEventListener('pagehide', this.#syncSetup);
    window.addEventListener('pageshow', this.#syncSetup);
    document.addEventListener('visibilitychange', this.#onVisibility);
    this.#render();
  }

  disconnectedCallback() {
    this.#active = false;
    window.removeEventListener('location-changed', this.#render);
    window.removeEventListener('popstate', this.#render);
    window.removeEventListener('pagehide', this.#syncSetup);
    window.removeEventListener('pageshow', this.#syncSetup);
    document.removeEventListener('visibilitychange', this.#onVisibility);
    this.#clearIngress();
  }

  #render = () => {
    const hass = this.#hass;
    if (!this.#active || !hass?.states || !this.#config) return;
    if (this.#ingress && this.#ingress.userId !== hass.user?.id) this.#clearIngress();

    const mappings = getMappings(hass);
    const entity = this.#config.entity;
    const query = new URLSearchParams(location.search);
    const setup = !this.#preview && location.pathname === '/intercom-home/doors' && query.get('setup') === '1';
    const selected = entity ? [mappings.get(entity)].filter(Boolean) :
      this.#linkedMappings(mappings, setup ? null : query.get('camera'));

    let status = '';
    if (!hass.user?.is_admin) status = 'ライブ表示には Home Assistant の管理者権限が必要です。';
    else if (!selected.length) status = 'Reolink Intercom の連携でカメラを登録してください。';

    if (this.#message.textContent !== status) this.#message.textContent = status;
    this.#message.hidden = !status;
    if (status) {
      this.#clearIngress();
      return;
    }

    const wanted = new Map(selected.map(mapping => [
      JSON.stringify([mapping.entity, mapping.slug, mapping.camera]), mapping
    ]));
    for (const [key, tile] of this.#tiles) {
      if (wanted.has(key)) continue;
      tile.setup?.remove();
      tile.root.remove();
      this.#tiles.delete(key);
    }
    for (const [key, mapping] of wanted) {
      const tile = this.#tiles.get(key) ?? this.#createTile(key);
      const name = hass.states[mapping.entity].attributes.friendly_name || mapping.entity;
      const visitor = hass.states[mapping.visitorEntity]?.state === 'on';
      if (tile.name.textContent !== name) {
        tile.name.textContent = name;
        if (tile.frame) tile.frame.title = name + 'のインターホン';
      }
      if (tile.visitor !== visitor) {
        tile.visitor = visitor;
        tile.badge.textContent = visitor ? '来客あり' : '';
        if (tile.loaded) this.#postVisitor(tile, mapping.camera);
      }

      if (this.#preview) {
        tile.message.textContent = 'ダッシュボードでライブ映像を表示します。';
        tile.message.hidden = false;
        continue;
      }
      if (setup && !tile.setup) {
        tile.setup = new CameraSetupCheck(() => tile.frame);
        tile.root.append(tile.setup.root);
      } else if (!setup && tile.setup) {
        tile.setup.remove();
        tile.setup = undefined;
      }
      if (!tile.started) this.#loadTile(key, tile, mapping);
    }
  };

  #linkedMappings(mappings, hint) {
    const all = [...mappings.values()];
    const match = hint && all.find(mapping => mapping.camera === hint);
    return match ? [match] : all;
  }

  #createTile(key) {
    const root = document.createElement('section');
    root.className = 'tile';
    const label = document.createElement('div');
    label.className = 'label';
    const name = document.createElement('span');
    const badge = document.createElement('span');
    badge.className = 'visitor';
    badge.setAttribute('role', 'status');
    label.append(name, badge);
    const message = document.createElement('div');
    message.className = 'message';
    message.setAttribute('role', 'status');
    root.append(label, message);
    this.#grid.append(root);
    const tile = {root, name, badge, message};
    this.#tiles.set(key, tile);
    return tile;
  }

  async #loadTile(key, tile, {camera, slug}) {
    tile.started = true;
    tile.message.textContent = '接続中…';
    tile.message.hidden = false;
    const ingress = this.#ingress ??= {
      userId: this.#hass.user.id, paths: new Map()
    };
    const current = () => this.#ingress === ingress && this.#tiles.get(key) === tile;
    try {
      if (!ingress.paths.has(slug)) {
        ingress.paths.set(slug, fetchIngressPath(this.#hass, slug));
      }
      const path = await ingress.paths.get(slug);
      if (!current()) return;

      ingress.slug ??= slug;
      const session = await this.#getSession(ingress);
      if (!current()) return;
      writeIngressCookie(session);
      ingress.timer ??= setInterval(this.#refreshSession, 60000);

      const frame = document.createElement('iframe');
      frame.title = tile.name.textContent + 'のインターホン';
      frame.setAttribute('allow', 'microphone; fullscreen');
      frame.allowFullscreen = true;
      frame.addEventListener('load', () => {
        if (!current()) return;
        tile.loaded = true;
        this.#postVisitor(tile, camera);
      });
      frame.src = path + '?' + new URLSearchParams({compact: '1', camera});
      tile.frame = frame;
      tile.message.hidden = true;
      tile.root.insertBefore(frame, tile.setup?.root ?? null);
    } catch {
      if (current()) tile.message.textContent = '接続できません。アドオンと Ingress の設定を確認してください。';
    }
  }

  #postVisitor(tile, camera) {
    tile.frame.contentWindow?.postMessage(
      {type: 'reolink-intercom', camera, visitor: tile.visitor}, location.origin
    );
  }

  #getSession(ingress) {
    ingress.session ??= createIngressSession(this.#hass, ingress.slug).catch(error => {
      ingress.session = undefined;
      throw error;
    });
    return ingress.session;
  }

  #syncSetup = event => {
    for (const tile of this.#tiles.values()) tile.setup?.sync(event);
  };

  #onVisibility = event => {
    this.#syncSetup(event);
    if (!document.hidden) this.#refreshSession();
  };

  #refreshSession = async () => {
    const ingress = this.#ingress;
    if (!ingress?.timer || ingress.refreshing) return;
    ingress.refreshing = true;
    try {
      let session = await this.#getSession(ingress);
      if (this.#ingress !== ingress) return;
      try {
        await this.#hass.callWS({type: 'supervisor/ingress/validate_session', session});
      } catch (error) {
        if (this.#ingress !== ingress) return;
        if (error?.code === 'unknown_command') {
          await this.#hass.callWS({
            type: 'supervisor/api', endpoint: '/ingress/validate_session',
            method: 'post', data: {session}
          });
        } else {
          ingress.session = undefined;
          session = await this.#getSession(ingress);
        }
      }
      if (this.#ingress === ingress) writeIngressCookie(session);
    } catch {
      if (this.#ingress === ingress) ingress.session = undefined;
    } finally {
      ingress.refreshing = false;
    }
  };

  #clearIngress() {
    clearInterval(this.#ingress?.timer);
    this.#ingress = undefined;
    for (const tile of this.#tiles.values()) {
      tile.setup?.remove();
      tile.root.remove();
    }
    this.#tiles.clear();
  }
}

class ReolinkIntercomCardEditor extends HTMLElement {
  #selector;
  #config;

  constructor() {
    super();
    const selector = document.createElement('ha-selector');
    selector.label = 'カメラ';
    selector.helper = '指定しない場合は登録したすべてのカメラを表示します。';
    selector.selector = {entity: {filter: [{domain: 'camera'}]}};
    selector.required = false;
    selector.addEventListener('value-changed', event => {
      event.stopPropagation();
      const value = event.detail.value;
      if (value && (typeof value !== 'string' || !cameraEntity.test(value))) return;
      if (!this.#config || (value || undefined) === this.#config.entity) return;
      const config = {...this.#config};
      if (value) config.entity = value;
      else delete config.entity;
      this.#config = config;
      this.dispatchEvent(new CustomEvent('config-changed', {
        detail: {config}, bubbles: true, composed: true
      }));
    });
    this.#selector = selector;
    this.attachShadow({mode: 'open'}).append(selector);
  }

  setConfig(config) {
    this.#config = config;
    this.#selector.value = config.entity ?? '';
  }

  set hass(hass) {
    this.#selector.hass = hass;
  }
}

if (!customElements.get(cardTag)) {
  customElements.define(editorTag, ReolinkIntercomCardEditor);
  customElements.define(cardTag, ReolinkIntercomCard);
  (window.customCards ??= []).push({
    type: cardTag,
    name: 'Reolink インターホン',
    description: '来客を確認し、ライブ映像を見ながら応答します。'
  });
}
