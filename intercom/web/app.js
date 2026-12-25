'use strict';

function hasTalkBackchannel(sdp) {
  const [session, audio, extra] = sdp.split(/(?=^m=)/m);
  if (extra !== undefined || !/^m=audio [1-9]\d*[ \t]/.test(audio ?? '')) return false;
  const direction = /^a=(sendrecv|sendonly|recvonly|inactive)\r?$/m;
  return (direction.exec(audio) ?? direction.exec(session))?.[1] === 'recvonly';
}

const UI_IDS = ['app', 'pill', 'poster', 'video', 'label', 'close', 'view', 'status', 'talk', 'talk-cap', 'mic', 'mic-cap', 'speaker', 'speaker-cap', 'cameras', 'tile'];
const THEME_VARS = ['primary-color', 'text-primary-color', 'primary-background-color', 'secondary-background-color', 'card-background-color', 'ha-card-background', 'primary-text-color', 'secondary-text-color', 'divider-color', 'error-color', 'success-color', 'warning-color', 'ha-card-border-radius', 'ha-card-box-shadow', 'ha-font-family-body'];
const STATE_LABELS = {idle: '待機中', connecting: '接続中', live: 'ライブ', calling: '発信中', talking: '通話中'};
const snapshotURL = id => `./api/cameras/${encodeURIComponent(id)}/snapshot.jpg`;
const SNAPSHOT_RETRY_MS = 1000;

function loadSnapshot(img, id, setFailed) {
  const url = snapshotURL(id);
  let timer, retried = false;
  const onError = img.onerror = () => {
    if (img.onerror !== onError) return;
    setFailed(true);
    if (retried) return;
    retried = true;
    timer = setTimeout(() => { img.src = url; }, SNAPSHOT_RETRY_MS);
  };
  img.onload = () => {
    if (img.onerror !== onError) return;
    clearTimeout(timer);
    setFailed(false);
  };
  img.src = url;
  return () => {
    clearTimeout(timer);
    img.onload = img.onerror = null;
  };
}

function createIntercom(env, ui) {
  let view = null, talk = null;
  let cameras = [], selected = null, posterFailed = false, cancelPoster;
  const tiles = new Map(), ringing = new Set();
  const root = env.document.documentElement;
  const {origin, searchParams} = new URL(env.location.href);
  const compact = searchParams.get('compact') === '1';
  const requested = searchParams.get('camera');
  const locked = compact && requested !== null;
  const sameOriginParent = () => {
    try { return env.parent && env.parent !== env && env.parent.location.origin === origin; } catch { return false; }
  };
  const live = attempt => view === attempt;
  const talking = attempt => talk === attempt && live(attempt.view);
  const stopTracks = stream => stream?.getTracks().forEach(track => track.stop());
  function close(attempt) {
    if (!attempt) return;
    clearTimeout(attempt.timer);
    stopTracks(attempt.stream);
    attempt.ws?.close();
    attempt.pc?.close();
  }
  function endTalk(message, tone) {
    const old = talk; talk = null; close(old);
    render(message, tone);
  }
  function stopView(message, tone) {
    const oldTalk = talk, oldView = view;
    talk = null; view = null;
    close(oldTalk); close(oldView);
    ui.video.srcObject = null;
    render(locked && !selected ? undefined : message, tone);
  }
  function render(message, tone = '') {
    if (message) { ui.status.textContent = message; ui.status.dataset.tone = tone; }
    const state = talk?.ready ? 'talking' : talk ? 'calling' : view?.ready ? 'live' : view ? 'connecting' : 'idle';
    ui.app.dataset.state = state;
    ui.app.classList.toggle('open', !!view);
    ui.app.classList.toggle('ringing', ringing.has(selected));
    ui.pill.textContent = STATE_LABELS[state];
    ui.view.disabled = !selected || !!view;
    ui.close.hidden = !view;
    ui.poster.hidden = !selected || posterFailed || !!view?.ready;
    ui.talk.disabled = !view?.ready;
    ui.talkCap.textContent = talk ? '通話終了' : '通話開始';
    ui.talk.classList.toggle('end', !!talk);
    ui.mic.disabled = !talk?.ready;
    ui.speaker.disabled = !view?.ready;
    const muted = !!talk?.track && !talk.track.enabled;
    ui.micCap.textContent = muted ? 'ミュート中' : 'マイク';
    ui.mic.setAttribute('aria-pressed', String(muted));
    ui.speakerCap.textContent = ui.video.muted ? 'ミュート中' : 'スピーカー';
    ui.speaker.setAttribute('aria-pressed', String(ui.video.muted));
    for (const [id, tile] of tiles) {
      tile.setAttribute('aria-pressed', String(id === selected));
      tile.disabled = !!talk && id !== selected;
      tile.classList.toggle('ringing', ringing.has(id));
      tile.querySelector('.badge').hidden = !ringing.has(id);
    }
  }
  function playView(attempt) {
    ui.video.play()?.catch(() => {
      if (live(attempt)) render('再生できません。スピーカーを押して再生してください。');
    });
  }
  function connect(attempt, mode) {
    const valid = () => mode === 'view' ? live(attempt) : talking(attempt);
    const fail = () => { if (valid()) mode === 'view' ? stopView('ライブ接続に失敗しました。', 'error') : endTalk('通話接続に失敗しました。', 'error'); };
    const transportEnded = () => {
      if (!valid()) return;
      if (mode === 'talk' && attempt.ready) endTalk('通話が終了しました。');
      else fail();
    };
    if (mode === 'talk' && attempt.track?.readyState !== 'live') {
      fail();
      return;
    }
    attempt.timer = setTimeout(fail, 10000);
    const pc = attempt.pc = new env.RTCPeerConnection({iceServers: []});
    const camera = mode === 'view' ? attempt.camera : attempt.view.camera;
    const url = new URL(`./api/cameras/${encodeURIComponent(camera)}/webrtc?mode=${mode}`, env.location.href);
    url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = attempt.ws = new env.WebSocket(url.href);
    let answer = false, mid = null, local = [], remote = [], queue = Promise.resolve();
    const send = (type, value) => ws.send(JSON.stringify({type, value}));
    const maybeReady = () => {
      if (!valid() || !answer || pc.connectionState !== 'connected' || attempt.ready) return;
      if (mode === 'talk' && attempt.track.readyState !== 'live') {
        fail();
        return;
      }
      attempt.ready = true;
      clearTimeout(attempt.timer);
      if (mode === 'talk') {
        attempt.track.enabled = true;
        send('intercom/ready', 'connected');
      }
      render(mode === 'view' ? 'ライブ表示中です。' : '通話中です。');
    };
    pc.onicecandidate = event => {
      const candidate = event.candidate?.candidate;
      if (!valid() || !candidate) return;
      if (answer) send('webrtc/candidate', candidate);
      else local.push(candidate);
    };
    pc.onconnectionstatechange = () => {
      if (!valid()) return;
      if (['failed', 'disconnected', 'closed'].includes(pc.connectionState)) transportEnded();
      else maybeReady();
    };
    pc.ontrack = event => {
      if (!valid() || mode !== 'view') return;
      if (!attempt.media) attempt.media = new env.MediaStream();
      attempt.media.addTrack(event.track);
      ui.video.srcObject = attempt.media;
      playView(attempt);
    };
    if (mode === 'view') {
      pc.addTransceiver('video', {direction: 'recvonly'});
      pc.addTransceiver('audio', {direction: 'recvonly'});
    } else {
      attempt.track.addEventListener('ended', fail, {once: true});
      pc.addTransceiver(attempt.track, {direction: 'sendonly'});
    }
    ws.onopen = async () => {
      if (!valid()) return;
      try {
        const offer = await pc.createOffer(); if (!valid()) return;
        await pc.setLocalDescription(offer); if (!valid()) return;
        send('webrtc/offer', pc.localDescription.sdp);
      } catch { fail(); }
    };
    ws.onmessage = event => {
      queue = queue.then(async () => {
        if (!valid()) return;
        const msg = JSON.parse(event.data);
        if (msg.type === 'error') throw new Error();
        if (msg.type === 'webrtc/answer' && !answer) {
          if (typeof msg.value !== 'string') throw new Error();
          const match = /^a=group:BUNDLE[ \t]+(\S+)/m.exec(msg.value);
          if (!match || (mode === 'talk' && !hasTalkBackchannel(msg.value))) throw new Error();
          mid = match[1];
          await pc.setRemoteDescription({type: 'answer', sdp: msg.value});
          if (!valid()) return;
          answer = true;
          for (const candidate of local) send('webrtc/candidate', candidate);
          local = [];
          for (const candidate of remote) { await pc.addIceCandidate({candidate, sdpMid: mid}); if (!valid()) return; }
          remote = [];
          maybeReady();
        } else if (msg.type === 'webrtc/candidate') {
          if (!answer) remote.push(msg.value);
          else await pc.addIceCandidate({candidate: msg.value, sdpMid: mid});
        } else throw new Error();
      }).catch(fail);
    };
    ws.onerror = transportEnded; ws.onclose = transportEnded;
  }
  async function startView() {
    if (view || !selected) return;
    const attempt = view = {ready: false, camera: selected};
    ui.video.muted = true;
    render('ライブに接続中です。');
    try { connect(attempt, 'view'); } catch { if (live(attempt)) stopView('ライブ接続に失敗しました。', 'error'); }
  }
  async function startTalk() {
    if (!view?.ready || talk) return;
    const attempt = talk = {view, ready: false};
    render('マイクの許可を確認中です。');
    let stream;
    try { stream = await env.navigator.mediaDevices.getUserMedia({audio: true, video: false}); }
    catch { if (talking(attempt)) endTalk('マイクを使用できません。許可設定を確認してください。', 'error'); return; }
    if (!talking(attempt)) { stopTracks(stream); return; }
    attempt.stream = stream;
    const tracks = stream.getAudioTracks();
    tracks.forEach(track => { track.enabled = false; });
    attempt.track = tracks[0];
    render('通話に接続中です。');
    try { connect(attempt, 'talk'); } catch { if (talking(attempt)) endTalk('通話接続に失敗しました。', 'error'); }
  }
  function select(id) {
    if (id === selected) return;
    const camera = cameras.find(c => c.id === id);
    if (view) stopView();
    cancelPoster?.();
    selected = id;
    posterFailed = false;
    cancelPoster = loadSnapshot(ui.poster, id, failed => { posterFailed = failed; render(); });
    ui.label.textContent = camera.label;
    render();
  }
  function addTile(camera) {
    const tile = ui.tile.content.firstElementChild.cloneNode(true);
    const img = tile.querySelector('img');
    loadSnapshot(img, camera.id, failed => tile.classList.toggle('noimg', failed));
    tile.querySelector('.name').textContent = camera.label;
    tile.onclick = () => {
      if (talk) return;
      select(camera.id);
      startView();
    };
    tiles.set(camera.id, tile);
    ui.cameras.appendChild(tile);
  }
  function applyTheme() {
    if (!sameOriginParent()) return;
    try {
      const style = env.getComputedStyle(env.parent.document.documentElement);
      for (const name of THEME_VARS) {
        const value = style.getPropertyValue(`--${name}`).trim();
        if (value && value.length <= 200 && !/[;{}<>\\]|url\(|expression/i.test(value)) root.style.setProperty(`--${name}`, value);
      }
      if (/^(light|dark)$/.test(style.colorScheme)) root.style.setProperty('color-scheme', style.colorScheme);
    } catch {}
  }
  env.addEventListener('message', event => {
    const data = event.data;
    if (event.origin !== origin || event.source !== env.parent || !sameOriginParent()) return;
    if (data?.type !== 'reolink-intercom' || typeof data.visitor !== 'boolean' || !tiles.has(data.camera)) return;
    if (data.visitor) ringing.add(data.camera); else ringing.delete(data.camera);
    const label = cameras.find(c => c.id === data.camera).label;
    render(data.visitor && !view ? `${label}に来客です。` : undefined);
  });
  ui.close.onclick = () => stopView('「ライブ表示」を押してください。');
  ui.view.onclick = startView;
  ui.talk.onclick = () => talk ? endTalk('通話を終了しました。') : startTalk();
  ui.mic.onclick = () => {
    if (!talk?.ready || talk.track.readyState !== 'live') return;
    talk.track.enabled = !talk.track.enabled;
    render();
  };
  ui.speaker.onclick = () => {
    const attempt = view;
    if (!attempt?.ready) return;
    ui.video.muted = !ui.video.muted;
    render();
    playView(attempt);
  };
  env.document.addEventListener('visibilitychange', () => { if (env.document.hidden) stopView('「ライブ表示」を押してください。'); });
  env.addEventListener('pagehide', () => stopView('「ライブ表示」を押してください。'));
  if (env.IntersectionObserver) new env.IntersectionObserver(entries => { if (entries.some(entry => !entry.isIntersecting)) stopView('「ライブ表示」を押してください。'); }).observe(ui.app);
  async function init() {
    root.classList.toggle('compact', compact);
    applyTheme();
    let wanted;
    try {
      const response = await env.fetch('./api/cameras');
      if (!response.ok) throw new Error();
      const {cameras: available} = await response.json();
      wanted = available.find(c => c.id === requested);
      if (locked && !wanted) { render('指定されたカメラを利用できません。', 'error'); return; }
      cameras = locked ? [wanted] : available;
      cameras.forEach(addTile);
    } catch { render('カメラ一覧を読み込めませんでした。', 'error'); return; }
    if (!cameras.length) { render('Home Assistant のアプリ設定でカメラを登録してください。'); return; }
    select((wanted ?? cameras[0]).id);
    render('「ライブ表示」を押してください。');
    if (wanted) startView();
  }
  return {init, startView, startTalk, stopView, endTalk};
}
if (typeof module !== 'undefined') module.exports = {createIntercom, UI_IDS};
if (typeof document !== 'undefined') {
  const ui = Object.fromEntries(UI_IDS.map(id => [id.replace(/-(\w)/g, (_, c) => c.toUpperCase()), document.getElementById(id)]));
  createIntercom(window, ui).init();
}
