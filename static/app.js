const $ = (id) => document.getElementById(id);
const state = {
  user: null, view: 'support', attendanceId: null, startedAt: 0, timer: null,
  displayStream: null, micStream: null, chunkers: [], videoRecorder: null, maxVideoMb: 500,
  capturedFrames: [], lastFramePixels: null, lastFrameSecond: 0,
  frameTimer: null, stopping: false, transcripts: [], analysis: null, articles: [],
  fullRecorders: {}, frameIndex: 0, liveTranscribers: {}, interim: {},
};

async function api(url, options = {}) {
  const opts = { credentials: 'same-origin', ...options };
  if (opts.body && !(opts.body instanceof FormData) && typeof opts.body !== 'string') {
    opts.headers = { ...(opts.headers || {}), 'Content-Type': 'application/json' };
    opts.body = JSON.stringify(opts.body);
  }
  const response = await fetch(url, opts);
  const contentType = response.headers.get('content-type') || '';
  const data = contentType.includes('application/json') ? await response.json() : await response.text();
  if (!response.ok) {
    if (response.status === 401 && state.user) {
      state.user = null;
      showLogin();
    }
    throw new Error(data?.detail || data?.message || `Erro ${response.status}`);
  }
  return data;
}

function toast(message, type = '') {
  const node = document.createElement('div');
  node.className = `toast ${type}`;
  node.textContent = message;
  $('toastHost').appendChild(node);
  setTimeout(() => node.remove(), 5200);
}

function showLogin() {
  stopPresence();
  stopAdminRefresh();
  $('appView').classList.add('hidden');
  $('loginView').classList.remove('hidden');
}
function showApp() {
  $('loginView').classList.add('hidden');
  $('appView').classList.remove('hidden');
  $('sidebarUser').textContent = state.user.username;
  $('userAvatar').textContent = state.user.username.slice(0, 2).toUpperCase();
  $('sidebarRole').textContent = (state.user.profile_name || (state.user.role === 'admin' ? 'Administrador' : 'Técnico')).toUpperCase();
  document.querySelectorAll('.admin-only').forEach((el) => el.classList.toggle('hidden', state.user.role !== 'admin'));
  refreshStatus();
  startPresence();
  showView('support');
}

function setViewTitle(view) {
  const titles = {
    support: ['Suporte IA Web', 'Capture tela/áudio, gere registros padronizados SGD e acompanhe seu histórico'],
    history: ['Histórico de atendimentos', 'Consulte atendimentos salvos e registros SGD anteriores'],
    admin: ['Painel do Administrador', 'Usuários, status online, filas, integrações e base de procedimentos'],
    knowledge: ['Base de Procedimentos', 'Consulte os artigos reais importados para o mecanismo de busca'],
    macros: ['Macros da Equipe', 'Modelos padronizados para acelerar respostas do suporte'],
    guide: ['Manual & Guia', 'Orientações de uso, captura e limitações técnicas'],
  };
  $('pageTitle').textContent = titles[view][0];
  $('pageSubtitle').textContent = titles[view][1];
}
function showView(view) {
  if (view === 'admin' && state.user.role !== 'admin') {
    toast('Somente administradores podem acessar o Painel do Administrador.', 'error');
    return;
  }
  state.view = view;
  const sections = ['support', 'history', 'admin', 'knowledge', 'macros', 'guide'];
  sections.forEach((name) => $(name + 'View').classList.toggle('hidden', name !== view));
  setViewTitle(view);
  document.querySelectorAll('.nav-item').forEach((el) => el.classList.toggle('active', el.dataset.view === view));
  $('sidebar').classList.remove('open');
  if (view === 'history') loadHistory();
  if (view === 'admin') openAdmin(); else stopAdminRefresh();
  if (view === 'knowledge') loadKnowledgePage();
}

async function refreshStatus() {
  try {
    const data = await api('/api/status');
    $('geminiBadge').classList.toggle('ok', data.gemini_configured);
    $('geminiBadge').innerHTML = `<i></i> GEMINI · ${data.gemini_configured ? 'ATIVO' : 'não configurado'}`;
    $('knowledgeCount').textContent = data.knowledge_count || 0;
    if (data.max_video_mb) { state.maxVideoMb = data.max_video_mb; updateVideoEstimate(); }
    $('settingsKnowledgeCount').textContent = `${data.knowledge_count || 0} artigos`;
  } catch (_) { /* status visual permanece em modo não configurado */ }
}

$('loginForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  $('loginError').classList.add('hidden');
  const button = $('loginForm').querySelector('button[type=submit]');
  button.disabled = true;
  try {
    const result = await api('/api/login', { method: 'POST', body: { username: $('loginUser').value, password: $('loginPassword').value } });
    state.user = result.user;
    $('loginPassword').value = '';
    showApp();
  } catch (error) {
    $('loginError').textContent = error.message;
    $('loginError').classList.remove('hidden');
  } finally { button.disabled = false; }
});

$('logoutBtn').addEventListener('click', async () => {
  try { await api('/api/logout', { method: 'POST' }); } catch (_) {}
  state.user = null;
  showLogin();
});

document.querySelectorAll('[data-view]').forEach((el) => el.addEventListener('click', () => {
  if (el.dataset.adminTab) state.adminTab = el.dataset.adminTab;
  showView(el.dataset.view);
}));
$('mobileMenuBtn').addEventListener('click', () => $('sidebar').classList.toggle('open'));

function updatePill(id, text, active) {
  const el = $(id);
  el.textContent = text;
  el.classList.toggle('active-pill', !!active);
  el.classList.toggle('muted-pill', !active);
}
function setStatus(id, dotId, text, active) {
  $(id).textContent = text;
  $(id).classList.toggle('status-on', !!active);
  $(id).classList.toggle('status-off', !active);
  $(dotId).classList.toggle('on', !!active);
}
function fmtDuration(seconds) {
  const value = Math.max(0, Math.floor(seconds));
  const h = String(Math.floor(value / 3600)).padStart(2, '0');
  const m = String(Math.floor((value % 3600) / 60)).padStart(2, '0');
  const s = String(value % 60).padStart(2, '0');
  return `${h}:${m}:${s}`;
}
function fmtTranscriptTime(seconds) {
  const value = Math.max(0, Math.floor(Number(seconds) || 0));
  return `${String(Math.floor(value / 60)).padStart(2, '0')}:${String(value % 60).padStart(2, '0')}`;
}
function chooseMime(candidates, fallback) {
  if (!window.MediaRecorder) return '';
  return candidates.find((candidate) => MediaRecorder.isTypeSupported(candidate)) || fallback;
}

async function startCapture() {
  if (!navigator.mediaDevices?.getDisplayMedia) {
    toast('Seu navegador não oferece captura de tela. Use uma versão atual do Chrome ou Edge em HTTPS ou localhost.', 'error');
    return;
  }
  $('startBtn').disabled = true;
  const videoQualityKey = selectedVideoQuality();
  const videoQuality = VIDEO_QUALITY[videoQualityKey];
  let display;
  try {
    // A chamada de compartilhamento ocorre diretamente a partir do clique do usuário.
    display = await navigator.mediaDevices.getDisplayMedia({
      video: { frameRate: { ideal: videoQuality.fps, max: videoQuality.fps }, width: { ideal: 1920 }, height: { ideal: 1080 } },
      audio: true,
    });
  } catch (error) {
    $('startBtn').disabled = false;
    if (error.name !== 'NotAllowedError') toast(`Não foi possível iniciar o compartilhamento: ${error.message}`, 'error');
    return;
  }
  state.displayStream = display;
  // 'detail' prioriza nitidez (textos, mensagens de erro); 'motion' (perfil Fluida), quadros por segundo.
  const displayVideoTrack = display.getVideoTracks()[0];
  if (displayVideoTrack && 'contentHint' in displayVideoTrack) displayVideoTrack.contentHint = videoQuality.hint;
  const deliveredFps = Math.round(displayVideoTrack?.getSettings?.().frameRate || 0);
  let mic = null;
  try {
    mic = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
  } catch (error) {
    toast('Microfone não autorizado ou indisponível. O atendimento continuará com as fontes restantes.', 'error');
  }
  state.micStream = mic;
  try {
    const created = await api('/api/attendances', { method: 'POST' });
    state.attendanceId = created.id;
  } catch (error) {
    display.getTracks().forEach((track) => track.stop());
    mic?.getTracks().forEach((track) => track.stop());
    state.displayStream = null; state.micStream = null;
    $('startBtn').disabled = false;
    toast(`Não foi possível criar o atendimento: ${error.message}`, 'error');
    return;
  }

  state.startedAt = Date.now();
  state.videoRecorder = null;
  resetScreenThumb();
  state.stopping = false;
  state.transcripts = [];
  state.pendingAudio = 0;
  state.pendingWarned = false;
  state.transcribeErrorShown = false;
  state.liveTranscribers = {};
  state.interim = {};
  state.analysis = null;
  state.articles = []; state.centralTerms = []; state.analyzedNotes = ''; state.analysisPromise = null; state.autoSgdFresh = false;
  state.capturedFrames = [];
  state.lastFramePixels = null;
  state.lastFrameSecond = 0;
  state.fullRecorders = {};
  Object.values(audioPlayers).forEach((player) => player.reset());
  ['cliente', 'tecnico'].forEach((source) => updatePill(AUDIO_SOURCES[source].pill, 'INATIVO', false));
  state.frameIndex = 0;
  $('technicianNotes').value = '';
  $('sgdOutput').value = '';
  renderSgdSummary({});
  $('copyBtn').disabled = true; $('shortBtn').disabled = true; $('didacticBtn').disabled = true; $('validateBtn').disabled = true; $('versionsBtn').disabled = true; $('versionsPanel').classList.add('hidden');
  $('sgdState').className = 'state-pill state-idle'; $('sgdState').innerHTML = '<i></i> Não gerado';
  $('analysisResult').innerHTML = '<div class="empty-state compact"><span>◌</span><b>Atendimento sendo capturado</b><small>A transcrição aparecerá progressivamente conforme os trechos forem enviados.</small></div>';
  $('validationResult').classList.add('hidden');
  $('screenPreview').querySelector('.preview-placeholder')?.classList.add('hidden');
  $('screenVideo').classList.remove('hidden');
  $('screenVideo').srcObject = display;
  $('screenVideo').play().catch(() => {});
  $('screenSourceLabel').textContent = 'Compartilhamento ativo';
  $('captureState').className = 'state-pill state-live';
  $('captureState').innerHTML = '<i></i> Capturando';
  $('aiState').className = 'state-pill state-live';
  $('aiState').innerHTML = '<i></i> Coletando dados';
  $('transcriptionStatus').textContent = 'Transcrição em processamento';
  $('startBtn').disabled = true;
  $('stopBtn').disabled = false;
  $('analyzeBtn').disabled = true;
  $('generateBtn').disabled = true;
  $('systemStatus');

  const systemTrack = display.getAudioTracks()[0];
  if (systemTrack) {
    setStatus('systemStatus', 'systemDot', 'ATIVO', true);
    updatePill('clientAudioPill', 'ATIVO', true);
    $('clientAudioInfo').textContent = 'Áudio capturado do compartilhamento de tela';
    const clientStream = new MediaStream([systemTrack]);
    state.liveTranscribers.cliente = createLiveTranscriber(clientStream, 'cliente');
    state.chunkers.push(createAudioChunker(clientStream, 'cliente'));
    state.fullRecorders.cliente = startFullRecorder(clientStream);
    audioPlayers.cliente.startLive(clientStream);
  } else {
    setStatus('systemStatus', 'systemDot', 'INDISPONÍVEL', false);
    updatePill('clientAudioPill', 'INDISPONÍVEL', false);
    $('clientAudioInfo').textContent = 'Sem áudio do cliente: compartilhe uma guia do Chrome e marque "Compartilhar áudio da guia" (ou tela inteira com "Compartilhar áudio do sistema").';
    toast('O compartilhamento veio sem áudio, então a fala do cliente não será transcrita. Para capturar o áudio, encerre e compartilhe uma guia do Chrome marcando "Compartilhar áudio da guia", ou a tela inteira com "Compartilhar áudio do sistema". Compartilhar só uma janela não envia áudio.', 'error');
  }
  if (mic?.getAudioTracks().length) {
    setStatus('micStatus', 'micDot', 'ATIVO', true);
    updatePill('techAudioPill', 'ATIVO', true);
    $('techAudioInfo').textContent = 'Microfone do técnico capturado separadamente';
    const techStream = new MediaStream([mic.getAudioTracks()[0]]);
    state.liveTranscribers.tecnico = createLiveTranscriber(techStream, 'tecnico');
    state.chunkers.push(createAudioChunker(techStream, 'tecnico'));
    state.fullRecorders.tecnico = startFullRecorder(techStream);
    audioPlayers.tecnico.startLive(techStream);
  } else {
    setStatus('micStatus', 'micDot', 'INDISPONÍVEL', false);
    updatePill('techAudioPill', 'INDISPONÍVEL', false);
    $('techAudioInfo').textContent = 'Microfone não autorizado ou indisponível';
  }
  setStatus('screenStatus', 'screenDot', 'ATIVA', true);
  setStatus('recordStatus', 'recordDot', 'EM ANDAMENTO', true);
  if ($('saveScreenVideo').checked) {
    state.videoRecorder = startScreenRecorder(display.getVideoTracks()[0], videoQualityKey);
    if (state.videoRecorder && deliveredFps) {
      const size = displayVideoTrack.getSettings();
      const capped = deliveredFps < videoQuality.fps ? ` (o navegador limitou; pedido: ${videoQuality.fps} fps)` : '';
      toast(`Gravando a tela em ${size.width}×${size.height} a ${deliveredFps} fps${capped}.`, '');
    }
  }
  setVideoOptionsLocked(true);

  state.timer = setInterval(() => { $('timer').textContent = fmtDuration((Date.now() - state.startedAt) / 1000); }, 1000);
  captureFrameIfRelevant();
  state.frameTimer = setInterval(captureFrameIfRelevant, 12000);
  state.transcribeTimer = setInterval(() => transcribePending(), 30000);
  state.liveLastCount = 0;
  state.centralLiveTimer = setInterval(centralLivePreview, 60000);
  display.getVideoTracks()[0].addEventListener('ended', () => { if (!state.stopping) stopCapture(); }, { once: true });
  toast('Atendimento iniciado. A transcrição ao vivo começa em instantes: as falas aparecem enquanto são ditas.', 'success');
}

// ============================================================
// PLAYER DE ÁUDIO COM FORMA DE ONDA
// Durante a captura mostra o nível do áudio ao vivo; ao encerrar,
// vira um player da gravação completa (local e salva no servidor).
// ============================================================
const AUDIO_SOURCES = {
  cliente: { card: 'clientAudioCard', audio: 'clientAudioPreview', info: 'clientAudioInfo', pill: 'clientAudioPill' },
  tecnico: { card: 'techAudioCard', audio: 'techAudioPreview', info: 'techAudioInfo', pill: 'techAudioPill' },
};
const audioPlayers = {};
let sharedAudioCtx = null;

function fmtClock(seconds) {
  const total = Number.isFinite(seconds) && seconds > 0 ? Math.floor(seconds) : 0;
  const h = Math.floor(total / 3600);
  const mm = String(Math.floor((total % 3600) / 60)).padStart(2, '0');
  const ss = String(total % 60).padStart(2, '0');
  return h ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
}

function fmtBytes(bytes) {
  if (!bytes) return '0 KB';
  return bytes >= 1024 * 1024 ? `${(bytes / 1024 / 1024).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

// Reamostra amplitudes para `count` barras (máximo de cada faixa; estica se houver poucas).
function resamplePeaks(peaks, count) {
  const n = peaks.length;
  if (!n || count <= 0) return [];
  const out = new Array(count);
  for (let i = 0; i < count; i += 1) {
    const start = Math.floor((i * n) / count);
    const end = Math.max(start + 1, Math.floor(((i + 1) * n) / count));
    let max = 0;
    for (let j = start; j < end && j < n; j += 1) if (peaks[j] > max) max = peaks[j];
    out[i] = max;
  }
  return out;
}

function createAudioPlayer(source) {
  const cfg = AUDIO_SOURCES[source];
  const card = $(cfg.card);
  const audio = $(cfg.audio);
  const root = card.querySelector('.ap');
  const playBtn = root.querySelector('.ap-play');
  const wave = root.querySelector('.ap-wave');
  const canvas = wave.querySelector('canvas');
  const timeEl = root.querySelector('.ap-time');
  const download = root.querySelector('.ap-download');

  let peaks = [];
  let livePeaks = [];
  let knownDuration = 0;
  let objectUrl = null;
  let liveCleanup = null;
  let liveStartedAt = 0;
  let raf = 0;
  let fixingDuration = false;
  let dragging = false;

  const stateOf = () => root.dataset.state;
  const duration = () => (Number.isFinite(audio.duration) && audio.duration > 0 ? audio.duration : knownDuration);

  function setState(next) {
    root.dataset.state = next;
    card.classList.toggle('is-live', next === 'live');
    card.classList.toggle('is-ready', next === 'ready');
    playBtn.disabled = next !== 'ready';
    wave.tabIndex = next === 'ready' ? 0 : -1;
    if (next !== 'ready') root.classList.remove('is-playing');
  }

  function updateTime() {
    if (stateOf() === 'live') { timeEl.textContent = fmtClock((Date.now() - liveStartedAt) / 1000); return; }
    if (stateOf() !== 'ready') { timeEl.textContent = '00:00'; return; }
    const total = duration();
    const current = fixingDuration ? 0 : audio.currentTime;
    timeEl.textContent = `${fmtClock(current)} / ${fmtClock(total)}`;
    wave.setAttribute('aria-valuenow', String(total ? Math.round((current / total) * 100) : 0));
  }

  function draw() {
    const width = wave.clientWidth;
    const height = wave.clientHeight;
    if (!width || !height) return;
    const dpr = window.devicePixelRatio || 1;
    if (canvas.width !== Math.round(width * dpr) || canvas.height !== Math.round(height * dpr)) {
      canvas.width = Math.round(width * dpr);
      canvas.height = Math.round(height * dpr);
    }
    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);

    const current = stateOf();
    if (current === 'idle') return;

    const accent = getComputedStyle(card).getPropertyValue('--accent').trim() || '#4cd5a4';
    const barWidth = 2;
    const step = 4;
    const padding = 6;
    const count = Math.max(1, Math.floor((width - padding * 2) / step));
    const mid = height / 2;
    const maxBar = height - 12;

    let bars;
    let startX = padding;
    if (current === 'live') {
      bars = livePeaks.slice(-count);
      startX = padding + (count - bars.length) * step; // cresce da direita para a esquerda
    } else {
      bars = peaks.length ? resamplePeaks(peaks, count) : new Array(count).fill(0.1);
    }

    const total = duration();
    const progress = current === 'ready' && total ? Math.min(1, (fixingDuration ? 0 : audio.currentTime) / total) : 0;
    const playedUntil = startX + progress * bars.length * step;

    // linha de base
    ctx.fillStyle = 'rgba(170,180,193,.12)';
    ctx.fillRect(padding, mid - 0.5, width - padding * 2, 1);

    for (let i = 0; i < bars.length; i += 1) {
      const x = startX + i * step;
      const barHeight = Math.max(2, Math.min(1, bars[i]) * maxBar);
      if (current === 'live') {
        ctx.globalAlpha = 0.25 + 0.75 * ((i + 1) / bars.length);
        ctx.fillStyle = accent;
      } else {
        ctx.globalAlpha = 1;
        ctx.fillStyle = x + barWidth <= playedUntil ? accent : 'rgba(170,180,193,.30)';
      }
      ctx.beginPath();
      if (ctx.roundRect) ctx.roundRect(x, mid - barHeight / 2, barWidth, barHeight, 1);
      else ctx.rect(x, mid - barHeight / 2, barWidth, barHeight);
      ctx.fill();
    }
    ctx.globalAlpha = 1;

    if (current === 'ready' && progress > 0) {
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(Math.min(width - padding, playedUntil), 5, 1.5, height - 10);
    }
  }

  function renderLoop() {
    updateTime();
    draw();
    if (!audio.paused) raf = requestAnimationFrame(renderLoop);
  }

  // Gravações WebM do MediaRecorder não informam a duração; força o navegador a calculá-la.
  audio.addEventListener('loadedmetadata', () => {
    if (!Number.isFinite(audio.duration)) {
      fixingDuration = true;
      audio.currentTime = 1e101;
    }
    updateTime(); draw();
  });
  audio.addEventListener('durationchange', () => {
    if (fixingDuration && Number.isFinite(audio.duration)) {
      fixingDuration = false;
      audio.currentTime = 0;
    }
    updateTime(); draw();
  });
  audio.addEventListener('play', () => {
    Object.values(audioPlayers).forEach((other) => { if (other.audio !== audio) other.pause(); });
    root.classList.add('is-playing');
    playBtn.setAttribute('aria-label', 'Pausar');
    cancelAnimationFrame(raf); renderLoop();
  });
  audio.addEventListener('pause', () => {
    root.classList.remove('is-playing');
    playBtn.setAttribute('aria-label', 'Reproduzir');
    cancelAnimationFrame(raf); updateTime(); draw();
  });
  audio.addEventListener('ended', () => { audio.currentTime = 0; updateTime(); draw(); });
  audio.addEventListener('timeupdate', () => { if (audio.paused) { updateTime(); draw(); } });
  audio.addEventListener('error', () => {
    if (stateOf() === 'ready' || stateOf() === 'loading') {
      toast(`Não foi possível carregar a gravação de ${source}.`, 'error');
    }
  });

  playBtn.addEventListener('click', () => {
    if (stateOf() !== 'ready') return;
    if (audio.paused) audio.play().catch((error) => toast(`Falha ao reproduzir: ${error.message}`, 'error'));
    else audio.pause();
  });

  const seekFromEvent = (event) => {
    const total = duration();
    if (stateOf() !== 'ready' || !total || fixingDuration) return;
    const rect = wave.getBoundingClientRect();
    const ratio = Math.min(1, Math.max(0, (event.clientX - rect.left - 6) / Math.max(1, rect.width - 12)));
    audio.currentTime = ratio * total;
    updateTime(); draw();
  };
  wave.addEventListener('pointerdown', (event) => {
    if (stateOf() !== 'ready') return;
    dragging = true; wave.setPointerCapture(event.pointerId); seekFromEvent(event);
  });
  wave.addEventListener('pointermove', (event) => { if (dragging) seekFromEvent(event); });
  wave.addEventListener('pointerup', () => { dragging = false; });
  wave.addEventListener('pointercancel', () => { dragging = false; });
  wave.addEventListener('keydown', (event) => {
    if (stateOf() !== 'ready') return;
    const total = duration();
    if (event.key === 'ArrowRight' && total) { audio.currentTime = Math.min(total, audio.currentTime + 5); event.preventDefault(); }
    else if (event.key === 'ArrowLeft') { audio.currentTime = Math.max(0, audio.currentTime - 5); event.preventDefault(); }
    else if (event.key === ' ' || event.key === 'Enter') { playBtn.click(); event.preventDefault(); }
  });

  if (window.ResizeObserver) new ResizeObserver(() => draw()).observe(wave);

  function releaseSource() {
    audio.pause();
    if (objectUrl) { URL.revokeObjectURL(objectUrl); objectUrl = null; }
    audio.removeAttribute('src');
    audio.load();
    download.classList.add('hidden');
    download.removeAttribute('href');
    fixingDuration = false;
  }

  return {
    audio,
    pause: () => audio.pause(),

    reset() {
      liveCleanup?.(); liveCleanup = null;
      releaseSource();
      peaks = []; livePeaks = []; knownDuration = 0;
      setState('idle'); updateTime(); draw();
    },

    // Mostra o nível do áudio ao vivo enquanto grava.
    startLive(stream) {
      this.reset();
      liveStartedAt = Date.now();
      setState('live');
      let analyser = null;
      let node = null;
      try {
        sharedAudioCtx = sharedAudioCtx || new (window.AudioContext || window.webkitAudioContext)();
        sharedAudioCtx.resume().catch(() => {});
        node = sharedAudioCtx.createMediaStreamSource(stream);
        analyser = sharedAudioCtx.createAnalyser();
        analyser.fftSize = 1024;
        node.connect(analyser); // não conecta à saída: nada é reproduzido nos alto-falantes
      } catch (_) { analyser = null; }
      const buffer = analyser ? new Float32Array(analyser.fftSize) : null;
      const interval = setInterval(() => {
        let level = 0;
        if (analyser) {
          analyser.getFloatTimeDomainData(buffer);
          let sum = 0;
          for (let i = 0; i < buffer.length; i += 1) sum += buffer[i] * buffer[i];
          level = Math.min(1, Math.sqrt(Math.sqrt(sum / buffer.length)) * 1.5);
        }
        livePeaks.push(level);
        updateTime(); draw();
      }, 100);
      liveCleanup = () => { clearInterval(interval); try { node?.disconnect(); } catch (_) { /* já desconectado */ } };
    },

    // Encerra o modo ao vivo e devolve as amplitudes compactadas (para salvar no servidor).
    stopLive() {
      liveCleanup?.(); liveCleanup = null;
      peaks = livePeaks.slice();
      knownDuration = (Date.now() - liveStartedAt) / 1000;
      setState('loading'); updateTime(); draw();
      return resamplePeaks(peaks, 600).map((value) => Math.round(value * 1000) / 1000);
    },

    isLive: () => stateOf() === 'live',

    // Carrega uma gravação (URL local de Blob ou do servidor) no player.
    setRecording({ url, peaks: newPeaks, duration: newDuration, name, isObjectUrl = false }) {
      releaseSource();
      if (isObjectUrl) objectUrl = url;
      if (Array.isArray(newPeaks) && newPeaks.length) peaks = newPeaks;
      knownDuration = Number(newDuration) || knownDuration;
      audio.src = url;
      download.href = url;
      download.download = name || `${source}.webm`;
      download.classList.remove('hidden');
      setState('ready'); updateTime(); draw();
    },
  };
}

// Grava a fonte inteira, sem cortes, para a prévia completa ao encerrar.
function startFullRecorder(stream) {
  if (!window.MediaRecorder) return null;
  const mimeType = chooseMime(['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4'], '');
  let rec;
  try { rec = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream); }
  catch (_) { return null; }
  const chunks = [];
  rec.ondataavailable = (event) => { if (event.data?.size) chunks.push(event.data); };
  const done = new Promise((resolve) => {
    rec.onstop = () => resolve(new Blob(chunks, { type: rec.mimeType || 'audio/webm' }));
  });
  rec.start(5000);
  return { stop: () => { if (rec.state !== 'inactive') rec.stop(); return done; } };
}

function setAudioInfo(source, text) { $(AUDIO_SOURCES[source].info).textContent = text; }

async function finalizeAudioPreview(source, blob, peaks, durationSeconds) {
  const player = audioPlayers[source];
  if (!blob || blob.size < 500) {
    player.reset();
    setAudioInfo(source, 'Nenhum áudio foi gravado nesta fonte');
    return;
  }
  const extension = blob.type.includes('mp4') ? 'mp4' : 'webm';
  const name = `${source}-${(state.attendanceId || 'atendimento').slice(0, 8)}.${extension}`;
  player.setRecording({ url: URL.createObjectURL(blob), peaks, duration: durationSeconds, name, isObjectUrl: true });
  setAudioInfo(source, `Gravação completa · ${fmtBytes(blob.size)} · enviando ao servidor…`);
  try {
    const form = new FormData();
    form.append('file', blob, name);
    form.append('peaks', JSON.stringify(peaks));
    form.append('duration', String(durationSeconds));
    await api(`/api/attendances/${state.attendanceId}/files/audio_${source}`, { method: 'POST', body: form });
    setAudioInfo(source, `Gravação completa salva · ${fmtBytes(blob.size)}`);
    updatePill(AUDIO_SOURCES[source].pill, 'SALVO', true);
  } catch (error) {
    setAudioInfo(source, `Prévia disponível só neste navegador · falha ao salvar: ${error.message}`);
    updatePill(AUDIO_SOURCES[source].pill, 'NÃO SALVO', false);
  }
}

// ============================================================
// GRAVAÇÃO DA TELA — MINIATURA E MODAL
// Ao encerrar, a gravação aparece em miniatura na área de pré-visualização;
// fica salva no servidor e volta a aparecer ao abrir o atendimento no histórico.
// ============================================================
const screenRec = { url: '', objectUrl: '', duration: 0, bytes: 0, name: '' };

// Gravações WebM do MediaRecorder não informam a duração: força o navegador a calculá-la.
function ensureMediaDuration(media, onReady) {
  const done = () => onReady?.(Number.isFinite(media.duration) ? media.duration : 0);
  const onMeta = () => {
    if (Number.isFinite(media.duration)) { done(); return; }
    const onChange = () => {
      if (!Number.isFinite(media.duration)) return;
      media.removeEventListener('durationchange', onChange);
      media.currentTime = 0;
      done();
    };
    media.addEventListener('durationchange', onChange);
    media.currentTime = 1e101;
  };
  media.addEventListener('loadedmetadata', onMeta, { once: true });
}

function setScreenRecStatus(text, kind = '') {
  const el = $('screenRecStatus');
  el.textContent = text;
  el.className = `rec-thumb-status ${kind}`;
}

function updateScreenRecMeta() {
  $('screenRecDuration').textContent = fmtClock(screenRec.duration);
  $('screenRecMeta').textContent = `${fmtClock(screenRec.duration)} · ${fmtBytes(screenRec.bytes)}`;
}

function resetScreenThumb() {
  closeVideoModal();
  const modalPlayer = $('videoModalPlayer');
  modalPlayer.removeAttribute('src');
  modalPlayer.load();
  const thumbVideo = $('screenRecVideo');
  thumbVideo.removeAttribute('src');
  thumbVideo.removeAttribute('poster');
  thumbVideo.load();
  if (screenRec.objectUrl) URL.revokeObjectURL(screenRec.objectUrl);
  Object.assign(screenRec, { url: '', objectUrl: '', duration: 0, bytes: 0, name: '' });
  $('screenRecThumb').classList.add('hidden');
}

function showScreenThumb({ url, isObjectUrl = false, duration = 0, bytes = 0, poster = '', name = 'gravacao-tela.webm', status = '', statusKind = '' }) {
  resetScreenThumb();
  Object.assign(screenRec, { url, objectUrl: isObjectUrl ? url : '', duration: Number(duration) || 0, bytes: Number(bytes) || 0, name });

  const thumbVideo = $('screenRecVideo');
  if (poster) thumbVideo.poster = poster;
  ensureMediaDuration(thumbVideo, (realDuration) => {
    if (realDuration) { screenRec.duration = realDuration; updateScreenRecMeta(); }
    // Sem pôster: mostra um quadro do início do vídeo como miniatura.
    if (!poster && realDuration) thumbVideo.currentTime = Math.min(1, realDuration / 10);
  });
  thumbVideo.src = url;

  const download = $('screenRecDownload');
  download.href = url;
  download.download = name;

  updateScreenRecMeta();
  setScreenRecStatus(status, statusKind);
  $('screenVideo').classList.add('hidden');
  $('screenPreview').querySelector('.preview-placeholder')?.classList.add('hidden');
  $('screenRecThumb').classList.remove('hidden');
}

let videoModalReturnFocus = null;

function openVideoModal() {
  if (!screenRec.url) return;
  const player = $('videoModalPlayer');
  videoModalReturnFocus = document.activeElement;
  $('videoModalInfo').textContent = `${fmtClock(screenRec.duration)} · ${fmtBytes(screenRec.bytes)}`;
  player.poster = $('screenRecVideo').getAttribute('poster') || '';
  if (player.getAttribute('src') !== screenRec.url) {
    ensureMediaDuration(player, () => player.play().catch(() => {}));
    player.src = screenRec.url;
  } else {
    player.play().catch(() => {});
  }
  $('videoModal').classList.remove('hidden');
  $('videoModalClose').focus();
}

function closeVideoModal() {
  const modal = $('videoModal');
  if (modal.classList.contains('hidden')) return;
  const player = $('videoModalPlayer');
  player.pause();
  modal.classList.add('hidden');
  videoModalReturnFocus?.focus?.();
}

$('screenRecOpen').addEventListener('click', openVideoModal);
$('screenRecWatch').addEventListener('click', openVideoModal);
$('videoModalClose').addEventListener('click', closeVideoModal);
$('videoModal').addEventListener('click', (event) => { if (event.target === $('videoModal')) closeVideoModal(); });
document.addEventListener('keydown', (event) => { if (event.key === 'Escape') closeVideoModal(); });

// Perfis de qualidade da gravação da tela: quadros por segundo, bitrate alvo
// e dica ao codificador ('detail' prioriza texto nítido; 'motion', fluidez).
const VIDEO_QUALITY = {
  economy: { label: 'Econômica', fps: 10, bitsPerSecond: 600000, hint: 'detail' },
  high: { label: 'Alta', fps: 30, bitsPerSecond: 2500000, hint: 'detail' },
  max: { label: 'Fluida', fps: 60, bitsPerSecond: 6000000, hint: 'motion' },
};
const VIDEO_QUALITY_KEY = 'jdrel.screenVideoQuality';

function selectedVideoQuality() {
  const value = $('screenVideoQuality').value;
  return VIDEO_QUALITY[value] ? value : 'high';
}

// Mostra quanto ocupa por minuto e quantos minutos cabem no limite do servidor.
function updateVideoEstimate() {
  const enabled = $('saveScreenVideo').checked;
  $('screenVideoQuality').closest('.video-options').classList.toggle('is-off', !enabled);
  const { bitsPerSecond, fps } = VIDEO_QUALITY[selectedVideoQuality()];
  const mbPerMinute = (bitsPerSecond * 60) / 8 / (1024 * 1024);
  const minutes = Math.floor((state.maxVideoMb || 500) / mbPerMinute);
  const fit = minutes >= 60 ? `${Math.floor(minutes / 60)}h${String(minutes % 60).padStart(2, '0')}` : `${minutes} min`;
  $('screenVideoEstimate').textContent = enabled ? `${fps} fps · até ~${mbPerMinute.toFixed(1)} MB/min · cabe ~${fit}` : 'Vídeo da tela não será salvo';
}

function setVideoOptionsLocked(locked) {
  $('saveScreenVideo').disabled = locked;
  $('screenVideoQuality').disabled = locked;
}

try {
  const saved = localStorage.getItem(VIDEO_QUALITY_KEY);
  if (saved && VIDEO_QUALITY[saved]) $('screenVideoQuality').value = saved;
} catch (_) { /* armazenamento local indisponível */ }
$('screenVideoQuality').addEventListener('change', () => {
  try { localStorage.setItem(VIDEO_QUALITY_KEY, selectedVideoQuality()); } catch (_) { /* ignora */ }
  updateVideoEstimate();
});
$('saveScreenVideo').addEventListener('change', updateVideoEstimate);
updateVideoEstimate();

// Grava a tela durante o atendimento. Retorna { stop(): Promise<Blob> }.
function startScreenRecorder(videoTrack, qualityKey = 'high') {
  if (!videoTrack || !window.MediaRecorder) return null;
  const quality = VIDEO_QUALITY[qualityKey] || VIDEO_QUALITY.high;
  // AV1 comprime melhor, mas exige mais processador: só nas qualidades altas e em máquinas com 8+ núcleos.
  const allowAv1 = qualityKey !== 'economy' && (navigator.hardwareConcurrency || 0) >= 8;
  // 60 fps: H.264 primeiro, que costuma usar a placa de vídeo e não sobrecarrega o processador.
  const fluid = quality.fps >= 60;
  const candidates = [
    ...(fluid ? ['video/webm;codecs=h264'] : []),
    ...(allowAv1 && !fluid ? ['video/webm;codecs=av01'] : []),
    'video/webm;codecs=vp9', 'video/webm;codecs=vp8', 'video/webm',
  ].filter((type) => MediaRecorder.isTypeSupported(type));
  const stream = new MediaStream([videoTrack]);
  const chunks = [];
  let rec = null;
  let lastError = null;
  for (const mimeType of [...candidates, '']) {
    try {
      const options = { videoBitsPerSecond: quality.bitsPerSecond };
      if (mimeType) options.mimeType = mimeType;
      rec = new MediaRecorder(stream, options);
      break;
    } catch (error) { lastError = error; }
  }
  if (!rec) {
    toast(`A gravação de vídeo não pôde iniciar: ${lastError?.message || 'formato não suportado'}`, 'error');
    return null;
  }
  rec.ondataavailable = (event) => { if (event.data?.size) chunks.push(event.data); };
  const done = new Promise((resolve) => {
    rec.onstop = () => resolve(new Blob(chunks, { type: rec.mimeType || 'video/webm' }));
  });
  rec.start(5000);
  return { stop: () => { if (rec.state !== 'inactive') rec.stop(); return done; } };
}

async function finalizeScreenPreview(blob, durationSeconds, poster) {
  if (!blob || !blob.size) return;
  const name = `tela-${(state.attendanceId || 'atendimento').slice(0, 8)}.webm`;
  showScreenThumb({
    url: URL.createObjectURL(blob), isObjectUrl: true, duration: durationSeconds, bytes: blob.size,
    poster, name, status: 'Enviando ao servidor…', statusKind: 'busy',
  });
  const limitBytes = (state.maxVideoMb || 500) * 1024 * 1024;
  if (blob.size > limitBytes) {
    setScreenRecStatus(`Maior que o limite de ${state.maxVideoMb || 500} MB · não foi salva no servidor; use "Baixar" para guardar`, 'warn');
    return;
  }
  try {
    const form = new FormData();
    form.append('file', blob, name);
    form.append('duration', String(durationSeconds));
    await api(`/api/attendances/${state.attendanceId}/files/screen_recording`, { method: 'POST', body: form });
    setScreenRecStatus('Salva no servidor', 'ok');
  } catch (error) {
    setScreenRecStatus(`Só neste navegador · falha ao salvar: ${error.message}`, 'warn');
  }
}

// ============================================================
// TRANSCRIÇÃO AO VIVO (Gemini Live)
// ============================================================
// Cada fonte (cliente e técnico) abre uma sessão WebSocket com o Gemini Live.
// O áudio vai em blocos de 100 ms (PCM 16 kHz) e o texto volta enquanto a
// pessoa fala: rascunhos (interim) e a frase final a cada pausa. A chave fica
// no servidor; o navegador usa um token temporário de uso único.
// Se o ao vivo falhar, os trechos de 10 s ficam pendentes e a transcrição em
// lote (transcribePending) cobre a lacuna.
const PCM_WORKLET = `class PcmTap extends AudioWorkletProcessor{constructor(){super();this.buf=new Int16Array(1600);this.n=0}process(inputs){const ch=inputs[0]&&inputs[0][0];if(ch){for(let i=0;i<ch.length;i++){const s=Math.max(-1,Math.min(1,ch[i]));this.buf[this.n++]=s<0?s*32768:s*32767;if(this.n===1600){this.port.postMessage(this.buf.buffer,[this.buf.buffer]);this.buf=new Int16Array(1600);this.n=0}}}return true}}registerProcessor('pcm-tap',PcmTap);`;
const LIVE_SESSION_MS = 9 * 60 * 1000; // a sessão do Gemini dura no máximo 10 min
const LIVE_MAX_QUEUE = 600;             // até 60 s de áudio guardados durante reconexões
let liveAudioCtxPromise = null;

function getLiveAudioContext() {
  if (!liveAudioCtxPromise) {
    liveAudioCtxPromise = (async () => {
      const ctx = new AudioContext({ sampleRate: 16000 });
      const url = URL.createObjectURL(new Blob([PCM_WORKLET], { type: 'application/javascript' }));
      try { await ctx.audioWorklet.addModule(url); } finally { URL.revokeObjectURL(url); }
      return ctx;
    })().catch((error) => { liveAudioCtxPromise = null; throw error; });
  }
  return liveAudioCtxPromise.then(async (ctx) => { if (ctx.state === 'suspended') await ctx.resume(); return ctx; });
}

function bufferToBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  let binary = '';
  for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  return btoa(binary);
}

function createLiveTranscriber(stream, source) {
  const attendanceId = state.attendanceId;
  const createdAt = Date.now();
  const baseOffset = (createdAt - state.startedAt) / 1000;
  const queue = [];
  let ws = null;
  let ready = false;
  let stopped = false;
  let gaveUp = false;
  let everReady = false; // só cobre trechos depois que a sessão abriu de fato
  let failures = 0;
  let coveredSince = createdAt; // null: o ao vivo não cobre o áudio atual
  let framesSeen = 0;           // blocos de 100 ms desde o início (relógio do áudio)
  let sessionStartFrame = 0;
  let activityStart = null;
  let rotateTimer = null;
  let finalWaiter = null;
  let audioNodes = [];
  let unsaved = [];
  let saveTimer = null;

  const now = () => (Date.now() - state.startedAt) / 1000;
  const round2 = (value) => Math.round(value * 100) / 100;

  const saveNow = async () => {
    clearTimeout(saveTimer); saveTimer = null;
    if (!unsaved.length) return;
    const batch = unsaved.splice(0, 50);
    try { await api(`/api/attendances/${attendanceId}/live-segments`, { method: 'POST', body: { segments: batch } }); }
    catch (_) { unsaved.unshift(...batch); }
    if (unsaved.length && !saveTimer) saveTimer = setTimeout(saveNow, 3000);
  };
  const scheduleSave = () => { if (!saveTimer) saveTimer = setTimeout(saveNow, 1500); };

  const giveUp = (reason) => {
    if (gaveUp) return;
    gaveUp = true; coveredSince = null; ready = false;
    try { ws?.close(); } catch (_) { /* já fechado */ }
    state.interim[source] = ''; renderTranscript();
    toast(`Transcrição ao vivo do ${source} indisponível${reason ? ` (${reason})` : ''}. O áudio continua salvo e será transcrito em lote.`, 'error');
  };

  const flush = () => {
    while (ready && ws && ws.readyState === WebSocket.OPEN && queue.length) {
      ws.send(JSON.stringify({ realtimeInput: { audio: { data: bufferToBase64(queue.shift()), mimeType: 'audio/pcm;rate=16000' } } }));
    }
  };

  const onFrame = (buffer) => {
    if (stopped || gaveUp) return;
    framesSeen++;
    queue.push(buffer);
    if (queue.length > LIVE_MAX_QUEUE) { queue.shift(); coveredSince = null; } // áudio perdido: o lote cobre
    flush();
  };

  const handleMessage = async (socket, event) => {
    let msg;
    try { msg = JSON.parse(typeof event.data === 'string' ? event.data : await event.data.text()); } catch (_) { return; }
    if (socket !== ws && !finalWaiter) return;
    if (msg.setupComplete) {
      ready = true; everReady = true; failures = 0;
      sessionStartFrame = framesSeen - queue.length; // primeiro bloco desta sessão
      if (coveredSince === null && !gaveUp) coveredSince = Date.now();
      flush();
      return;
    }
    if (msg.voiceActivity?.type === 'ACTIVITY_START') {
      const offset = parseFloat(msg.voiceActivity.audioOffset) || 0;
      activityStart = baseOffset + sessionStartFrame * 0.1 + offset;
    }
    const content = msg.serverContent;
    if (!content) return;
    if (content.interimInputTranscription?.text) {
      state.interim[source] = content.interimInputTranscription.text;
      if (attendanceId === state.attendanceId) renderTranscript();
    }
    const text = content.inputTranscription?.text?.trim();
    if (text) {
      const end = now();
      const segment = { source, start: round2(Math.max(0, activityStart ?? end - 3)), end: round2(end), text: text.slice(0, 5000) };
      activityStart = null;
      state.interim[source] = '';
      if (attendanceId === state.attendanceId) {
        state.transcripts.push(segment);
        state.transcripts.sort((a, b) => a.start - b.start);
        renderTranscript();
        $('transcriptionStatus').textContent = `${state.transcripts.length} fala(s) · transcrição ao vivo`;
      }
      unsaved.push(segment); scheduleSave();
      if (finalWaiter) finalWaiter();
    }
  };

  // Encerra uma sessão sem perder a última frase: avisa o fim do áudio e
  // espera a frase final (até 3 s) antes de fechar.
  const endSession = (socket) => new Promise((resolve) => {
    if (!socket || socket.readyState !== WebSocket.OPEN) { resolve(); return; }
    const done = () => { finalWaiter = null; clearTimeout(timer); try { socket.close(); } catch (_) { /* ok */ } resolve(); };
    const timer = setTimeout(done, 3000);
    finalWaiter = state.interim[source] ? done : null;
    if (!finalWaiter) setTimeout(done, 600);
    try { socket.send(JSON.stringify({ realtimeInput: { audioStreamEnd: true } })); } catch (_) { done(); }
  });

  const retry = (reason) => {
    if (stopped || gaveUp) return;
    failures++;
    if (failures > 3) { giveUp(reason); return; }
    setTimeout(connect, 1000 * failures);
  };

  const connect = async () => {
    if (stopped || gaveUp) return;
    ready = false;
    let info;
    try { info = await api(`/api/attendances/${attendanceId}/live-token`, { method: 'POST' }); }
    catch (error) { retry(error.message); return; }
    if (stopped || gaveUp) return;
    const socket = new WebSocket(`${info.ws_url}?access_token=${encodeURIComponent(info.token)}`);
    ws = socket;
    socket.onopen = () => socket.send(JSON.stringify({ setup: info.setup }));
    socket.onmessage = (event) => handleMessage(socket, event);
    socket.onclose = (event) => {
      if (socket !== ws) return; // sessão antiga, trocada de propósito
      ready = false;
      if (!stopped) retry(event.reason || `conexão encerrada (${event.code})`);
    };
    clearTimeout(rotateTimer);
    rotateTimer = setTimeout(rotate, LIVE_SESSION_MS);
  };

  const rotate = async () => {
    if (stopped || gaveUp) return;
    const old = ws;
    ready = false;  // os blocos novos esperam na fila
    ws = null;
    await endSession(old);
    connect();
  };

  (async () => {
    try {
      const ctx = await getLiveAudioContext();
      const input = ctx.createMediaStreamSource(stream);
      const tap = new AudioWorkletNode(ctx, 'pcm-tap');
      const mute = ctx.createGain();
      mute.gain.value = 0;
      tap.port.onmessage = (event) => onFrame(event.data);
      input.connect(tap); tap.connect(mute); mute.connect(ctx.destination);
      audioNodes = [input, tap, mute];
    } catch (error) { giveUp(error.message); return; }
    connect();
  })();

  return {
    // O trecho de 10 s que começou em chunkStartMs já está coberto pelo ao vivo?
    covers: (chunkStartMs) => everReady && coveredSince !== null && coveredSince <= chunkStartMs,
    stop: async () => {
      stopped = true;
      clearTimeout(rotateTimer);
      audioNodes.forEach((node) => { try { node.disconnect(); } catch (_) { /* ok */ } });
      if (ready && ws) { flush(); await endSession(ws); } else { try { ws?.close(); } catch (_) { /* ok */ } }
      state.interim[source] = '';
      if (attendanceId === state.attendanceId) renderTranscript();
      await saveNow();
    },
  };
}

// Grava o áudio em trechos de ~10 s SEM interrupção: o próximo gravador começa
// antes de o anterior parar, e o envio/transcrição roda numa fila separada.
// (Antes, a gravação ficava parada enquanto o trecho anterior era transcrito,
// e as falas desse intervalo se perdiam.)
function createAudioChunker(stream, source) {
  const mimeType = chooseMime(['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4'], '');
  const CHUNK_MS = 10000;
  let running = true;
  let current = null;
  let timer = null;
  let part = 0;
  let uploadQueue = Promise.resolve();
  const pendingStops = new Set();

  const enqueueUpload = (blob, offset) => {
    const index = part++;
    uploadQueue = uploadQueue
      .then(() => uploadAudioChunk(blob, source, offset, index))
      .catch((error) => toast(`Falha ao processar áudio ${source}: ${error.message}`, 'error'));
  };

  const startRecorder = () => {
    let rec;
    try { rec = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream); }
    catch (error) { toast(`Falha ao iniciar gravação de ${source}: ${error.message}`, 'error'); running = false; return null; }
    const blobs = [];
    const offset = (Date.now() - state.startedAt) / 1000;
    const done = new Promise((resolve) => {
      rec.ondataavailable = (event) => { if (event.data?.size) blobs.push(event.data); };
      rec.onstop = () => {
        const blob = new Blob(blobs, { type: rec.mimeType || 'audio/webm' });
        if (blob.size > 500) {
          enqueueUpload(blob, offset);
        }
        resolve();
      };
    });
    rec.start();
    return { rec, done };
  };

  const stopRecorder = (entry) => {
    if (!entry) return;
    pendingStops.add(entry.done);
    entry.done.then(() => pendingStops.delete(entry.done));
    if (entry.rec.state !== 'inactive') entry.rec.stop();
  };

  const rotate = () => {
    if (!running) return;
    const previous = current;
    current = startRecorder(); // inicia o próximo antes de parar o anterior: sem lacuna
    stopRecorder(previous);
    if (current) timer = setTimeout(rotate, CHUNK_MS);
  };

  current = startRecorder();
  if (current) timer = setTimeout(rotate, CHUNK_MS);

  return {
    stop: async () => {
      running = false;
      clearTimeout(timer);
      stopRecorder(current);
      current = null;
      await Promise.all([...pendingStops]);
      await uploadQueue;
    },
  };
}

async function uploadAudioChunk(blob, source, offset, part) {
  const form = new FormData();
  form.append('source', source);
  form.append('offset_seconds', String(offset));
  form.append('chunk_index', String(part));
  // Trecho já coberto pela transcrição ao vivo: o servidor não o transcreve de novo.
  const live = state.liveTranscribers?.[source]?.covers(state.startedAt + offset * 1000);
  form.append('live', live ? '1' : '0');
  const extension = blob.type.includes('mp4') ? 'mp4' : blob.type.includes('ogg') ? 'ogg' : 'webm';
  form.append('audio', blob, `${source}-${part}.${extension}`);
  const result = await api(`/api/attendances/${state.attendanceId}/transcribe`, { method: 'POST', body: form });
  if (result.live) return;
  if (result.transcribed && result.segments?.length) {
    state.transcripts.push(...result.segments);
    state.transcripts.sort((a, b) => a.start - b.start);
    renderTranscript();
    $('transcriptionStatus').textContent = `${state.transcripts.length} falas reconhecidas`;
    $('analyzeBtn').disabled = !!state.displayStream && !state.stopping;
  } else if (result.pending) {
    state.pendingAudio = (state.pendingAudio || 0) + 1;
    $('transcriptionStatus').textContent = `${state.transcripts.length} fala(s) transcrita(s) · ${state.pendingAudio} trecho(s) aguardando a próxima transcrição automática`;
    if (result.message && !state.pendingWarned) { state.pendingWarned = true; toast(result.message, ''); }
    return;
  }
  if (result.message && !result.transcribed) toast(result.message, '');
}

// Junta a lista do servidor com falas locais que ainda não chegaram a ele
// (frases ao vivo aguardando o salvamento), sem duplicar.
function mergeTranscripts(serverSegments, localSegments) {
  const key = (item) => `${item.source}|${String(item.text || '').trim()}`;
  const known = new Set(serverSegments.map(key));
  const merged = [...serverSegments, ...localSegments.filter((item) => !known.has(key(item)))];
  return merged.sort((a, b) => a.start - b.start);
}

// Transcrição automática pelo Gemini: a cada 30 s durante a gravação e ao encerrar.
// Só uma chamada por vez; a chamada final espera a que estiver em andamento.
async function transcribePending({ final = false } = {}) {
  if (state.transcribingPromise) {
    if (!final) return;
    await state.transcribingPromise.catch(() => {});
  }
  const attendanceId = state.attendanceId;
  if (!attendanceId || (!final && !state.pendingAudio)) return;
  if (final && state.pendingAudio) $('transcriptionStatus').textContent = 'Transcrevendo o áudio com o Gemini…';
  state.transcribingPromise = (async () => {
    const result = await api(`/api/attendances/${attendanceId}/transcribe-pending`, { method: 'POST' });
    if (attendanceId !== state.attendanceId) return;
    state.pendingAudio = result.pending || 0;
    if (Array.isArray(result.segments) && result.segments.length) {
      state.transcripts = mergeTranscripts(result.segments, state.transcripts);
      renderTranscript();
    }
    if (!final && !state.stopping) {
      $('transcriptionStatus').textContent = `${state.transcripts.length} fala(s) transcrita(s) pelo Gemini${state.pendingAudio ? ` · ${state.pendingAudio} trecho(s) aguardando` : ''}`;
    }
    if (result.error && !state.transcribeErrorShown) {
      state.transcribeErrorShown = true;
      toast(result.error, 'error');
    }
  })();
  try { await state.transcribingPromise; }
  catch (error) {
    if (!state.transcribeErrorShown) { state.transcribeErrorShown = true; toast(`Falha na transcrição automática: ${error.message}`, 'error'); }
  } finally { state.transcribingPromise = null; }
}

function captureFrameIfRelevant() {
  if (!state.displayStream || state.stopping || state.capturedFrames.length >= 12) return;
  const video = $('screenVideo');
  if (video.readyState < 2 || !video.videoWidth || !video.videoHeight) return;
  const canvas = document.createElement('canvas');
  const scale = Math.min(1, 960 / video.videoWidth);
  canvas.width = Math.round(video.videoWidth * scale);
  canvas.height = Math.round(video.videoHeight * scale);
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
  const sample = document.createElement('canvas'); sample.width = 32; sample.height = 18;
  const sampleCtx = sample.getContext('2d', { willReadFrequently: true });
  sampleCtx.drawImage(canvas, 0, 0, 32, 18);
  const pixels = sampleCtx.getImageData(0, 0, 32, 18).data;
  let difference = 1;
  if (state.lastFramePixels) {
    let total = 0;
    for (let i = 0; i < pixels.length; i += 4) {
      total += Math.abs(pixels[i] - state.lastFramePixels[i]) + Math.abs(pixels[i + 1] - state.lastFramePixels[i + 1]) + Math.abs(pixels[i + 2] - state.lastFramePixels[i + 2]);
    }
    difference = total / (32 * 18 * 3 * 255);
  }
  const second = (Date.now() - state.startedAt) / 1000;
  if (!state.lastFramePixels || difference > 0.035 || second - state.lastFrameSecond > 60) {
    state.capturedFrames.push({ second, data_url: canvas.toDataURL('image/jpeg', 0.68) });
    state.lastFramePixels = new Uint8ClampedArray(pixels);
    state.lastFrameSecond = second;
    $('frameCount').textContent = state.capturedFrames.length;
  }
}

function renderTranscript() {
  const container = $('transcriptList');
  const interim = Object.entries(state.interim || {}).filter(([, text]) => text);
  if (!state.transcripts.length && !interim.length) {
    container.innerHTML = '<div class="empty-state"><span>✎</span><b>A transcrição aparecerá aqui</b><small>As falas do cliente e do técnico serão identificadas pela origem do áudio.</small></div>';
    return;
  }
  container.innerHTML = state.transcripts.map((item) => {
    const client = item.source === 'cliente';
    const source = client ? 'CLIENTE · ÁUDIO DO SISTEMA' : 'TÉCNICO · MICROFONE';
    return `<div class="transcript-line"><span class="transcript-time">${fmtTranscriptTime(item.start)}</span><div class="transcript-content"><span class="speaker ${client ? 'client' : 'tech'}">${source}</span><div class="transcript-text">${escapeHtml(item.text || '')}</div></div></div>`;
  }).join('') + interim.map(([source, text]) => {
    const client = source === 'cliente';
    return `<div class="transcript-line transcript-interim"><span class="transcript-time">agora</span><div class="transcript-content"><span class="speaker ${client ? 'client' : 'tech'}">${client ? 'CLIENTE' : 'TÉCNICO'} · FALANDO…</span><div class="transcript-text">${escapeHtml(text)}</div></div></div>`;
  }).join('');
  container.scrollTop = container.scrollHeight;
}

function safeHttpUrl(value) {
  try { const parsed = new URL(String(value)); return ['http:', 'https:'].includes(parsed.protocol) ? parsed.href : ''; } catch (_) { return ''; }
}

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char]));
}

async function stopCapture() {
  if (state.stopping || !state.attendanceId) return;
  state.stopping = true;
  $('stopBtn').disabled = true;
  $('captureState').className = 'state-pill state-warn';
  $('captureState').innerHTML = '<i></i> Finalizando';
  $('transcriptionStatus').textContent = 'Enviando os últimos trechos…';
  clearInterval(state.timer); clearInterval(state.frameTimer); clearInterval(state.transcribeTimer); clearInterval(state.centralLiveTimer);
  $('timer').textContent = fmtDuration((Date.now() - state.startedAt) / 1000);
  const captureSeconds = (Date.now() - state.startedAt) / 1000;
  // Para as gravações completas junto com os trechos, para a prévia cobrir tudo.
  const fullRecordings = Object.entries(state.fullRecorders)
    .filter(([, recorder]) => recorder)
    .map(([source, recorder]) => ({ source, peaks: audioPlayers[source].stopLive(), blob: recorder.stop() }));
  state.fullRecorders = {};
  // A gravação da tela para junto com o áudio; o primeiro quadro capturado vira a capa da miniatura.
  const screenBlob = state.videoRecorder ? state.videoRecorder.stop() : null;
  const screenPoster = state.capturedFrames[0]?.data_url || '';
  state.videoRecorder = null;
  // Fonte com medidor ao vivo mas sem gravação completa (navegador recusou): volta ao estado inicial.
  Object.values(audioPlayers).forEach((player) => { if (player.isLive()) { player.stopLive(); player.reset(); } });
  try {
    await Promise.all(state.chunkers.map((chunker) => chunker.stop()));
    state.chunkers = [];
    // Depois dos trechos: a cobertura do ao vivo já foi informada em cada envio.
    await Promise.all(Object.values(state.liveTranscribers || {}).map((live) => live.stop()));
    state.liveTranscribers = {};
    await saveCapturedFrames();
    await api(`/api/attendances/${state.attendanceId}/finish`, { method: 'POST' });
  } catch (error) { toast(`Ocorreu um erro ao finalizar: ${error.message}`, 'error'); }
  // Transcreve o restante já ao encerrar, em paralelo com o envio das prévias.
  const finalTranscription = transcribePending({ final: true });

  // Prévias da gravação completa (áudio de cada fonte e tela), salvas no servidor.
  await Promise.all([
    ...fullRecordings.map(async ({ source, peaks, blob }) => {
      try { await finalizeAudioPreview(source, await blob, peaks, captureSeconds); }
      catch (error) { toast(`Falha ao preparar a prévia de ${source}: ${error.message}`, 'error'); }
    }),
    (async () => {
      if (!screenBlob) return;
      try { await finalizeScreenPreview(await screenBlob, captureSeconds, screenPoster); }
      catch (error) { toast(`Falha ao preparar a prévia da tela: ${error.message}`, 'error'); }
    })(),
  ]);
  state.displayStream?.getTracks().forEach((track) => track.stop());
  state.micStream?.getTracks().forEach((track) => track.stop());
  state.displayStream = null; state.micStream = null;
  $('screenVideo').srcObject = null;
  $('screenVideo').classList.add('hidden');
  const hasScreenThumb = !$('screenRecThumb').classList.contains('hidden');
  $('screenPreview').querySelector('.preview-placeholder')?.classList.toggle('hidden', hasScreenThumb);
  $('screenSourceLabel').textContent = hasScreenThumb ? 'Captura encerrada · gravação da tela salva' : 'Captura encerrada';
  setStatus('systemStatus', 'systemDot', 'ENCERRADO', false);
  setStatus('micStatus', 'micDot', 'ENCERRADO', false);
  setStatus('screenStatus', 'screenDot', 'INATIVA', false);
  setStatus('recordStatus', 'recordDot', 'SALVA / ENCERRADA', false);
  await finalTranscription;
  $('captureState').className = 'state-pill state-idle';
  $('captureState').innerHTML = '<i></i> Atendimento encerrado';
  $('aiState').className = 'state-pill state-warn';
  $('aiState').innerHTML = '<i></i> Aguardando análise';
  $('startBtn').disabled = false;
  setVideoOptionsLocked(false);
  $('stopBtn').disabled = true;
  const hasContent = Boolean(state.transcripts.length || state.pendingAudio || $('technicianNotes').value.trim());
  $('analyzeBtn').disabled = !hasContent;
  $('generateBtn').disabled = !hasContent;
  $('transcriptionStatus').textContent = state.transcripts.length
    ? `${state.transcripts.length} falas transcritas${state.pendingAudio ? ` · ${state.pendingAudio} trecho(s) não transcritos (Analisar tenta de novo)` : ''}`
    : state.pendingAudio ? `${state.pendingAudio} trecho(s) não transcritos · clique em Analisar para tentar de novo` : 'Nenhuma fala reconhecida · confira se o áudio foi compartilhado e a chave do Gemini';
  if (hasContent) {
    toast('Atendimento encerrado. A IA já está analisando; você pode clicar em Gerar registro SGD.', 'success');
    runAnalysis({ auto: true, withSgd: !$('sgdOutput').value.trim() });
  } else {
    toast('Atendimento encerrado, mas nenhuma fala foi transcrita. Escreva as notas do técnico para gerar o SGD.', 'error');
  }
}

async function saveCapturedFrames() {
  if (!state.capturedFrames.length || !state.attendanceId) return;
  try {
    const result = await api(`/api/attendances/${state.attendanceId}/frames`, {
      method: 'POST', body: { frames: state.capturedFrames.map((frame) => ({ second: frame.second, data_url: frame.data_url })) },
    });
    $('frameCount').textContent = result.saved.length;
  } catch (error) { toast(`Não foi possível salvar os quadros: ${error.message}`, 'error'); }
}

$('startBtn').addEventListener('click', startCapture);
$('stopBtn').addEventListener('click', stopCapture);
$('technicianNotes').addEventListener('input', () => {
  const blocked = !!state.displayStream && !state.stopping || (!state.attendanceId && !state.transcripts.length);
  $('analyzeBtn').disabled = blocked || !!state.analysisPromise;
  if (!blocked && state.attendanceId && !state.stopping) $('generateBtn').disabled = false;
});

// Análise do atendimento. Roda sozinha ao encerrar e antes de gerar o SGD;
// o botão "Reanalisar" permite refazer. Nunca roda duas vezes ao mesmo tempo.
function runAnalysis({ auto = false, withSgd = false } = {}) {
  if (!state.attendanceId) { toast('Inicie um atendimento antes de analisar.', 'error'); return Promise.resolve(false); }
  if (state.analysisPromise) return state.analysisPromise;
  const attendanceId = state.attendanceId;
  const notes = $('technicianNotes').value;
  $('analyzeBtn').disabled = true;
  $('aiState').className = 'state-pill state-warn';
  $('aiState').innerHTML = `<i></i> ${auto ? 'Analisando automaticamente' : 'Analisando'}`;
  $('analysisResult').innerHTML = `<div class="empty-state compact"><span>◌</span><b>Gemini analisando o atendimento…</b><small>${state.pendingAudio ? 'Transcrevendo o áudio salvo e depois cruzando' : 'Cruzando'} transcrição, notas e quadros de tela, e buscando o artigo correspondente na Central de Soluções. Você já pode clicar em Gerar registro SGD.</small></div>`;
  const token = {};
  state.analysisToken = token;
  state.analysisPromise = (async () => {
    try {
      const result = await api(`/api/attendances/${attendanceId}/analyze`, { method: 'POST', body: { notes, with_sgd: withSgd } });
      if (state.attendanceId !== attendanceId) return false; // outro atendimento foi aberto
      state.analysis = result.analysis;
      state.analyzedNotes = notes;
      state.articles = result.articles || [];
      if (Array.isArray(result.segments)) {
        state.transcripts = result.segments;
        state.pendingAudio = 0;
        renderTranscript();
        $('transcriptionStatus').textContent = `${state.transcripts.length} falas transcritas${result.gemini_transcribed_chunks ? ' (Gemini)' : ''}`;
      }
      if (result.transcription_warning) toast(result.transcription_warning, 'error');
      state.centralTerms = result.central_terms || [];
      if (result.central_warning) toast(`${result.central_warning} Usando só a base local.`, 'error');
      renderAnalysis(state.analysis);
      $('aiState').className = 'state-pill state-live';
      $('aiState').innerHTML = '<i></i> Análise concluída';
      if (!$('sgdOutput').value.trim()) {
        $('sgdState').className = 'state-pill state-warn';
        $('sgdState').innerHTML = '<i></i> Pronto para gerar';
      }
      const found = state.articles.filter((item) => item.source === 'Central de Soluções' || item.origem).length;
      if (result.sgd?.registro) {
        state.autoSgdFresh = true;
        await applySgdResult(result.sgd, `${auto ? 'Atendimento analisado e registro SGD gerado automaticamente' : 'Análise e registro SGD prontos'}${found ? ` · ${found} artigo(s) da Central` : ''}. Revise antes de copiar.`);
      } else {
        if (withSgd && result.sgd_error) toast(result.sgd_error, 'error');
        toast(`Análise concluída${found ? ` · ${found} artigo(s) da Central encontrado(s)` : ''}.`, 'success');
      }
      return true;
    } catch (error) {
      if (state.attendanceId !== attendanceId) return false;
      $('analysisResult').innerHTML = `<div class="empty-state compact"><b>Não foi possível concluir a análise</b><small>${escapeHtml(error.message)}</small></div>`;
      $('aiState').className = 'state-pill state-warn';
      $('aiState').innerHTML = '<i></i> Verifique integração';
      toast(error.message, 'error');
      return false;
    } finally {
      if (state.analysisToken === token) state.analysisPromise = null;
      if (state.attendanceId === attendanceId) $('analyzeBtn').disabled = false;
    }
  })();
  return state.analysisPromise;
}
$('analyzeBtn').addEventListener('click', () => runAnalysis());

// Artigos da Central que a análise apontou como correspondentes (só leitura).
function centralRefsHtml() {
  const articles = (state.articles || []).slice().sort((a, b) => (b.relevance || 0) - (a.relevance || 0));
  const terms = state.centralTerms || [];
  if (!articles.length && !terms.length) return '';
  const list = articles.length
    ? articles.map((item) => `<div class="central-ref"><div class="central-ref-main">${item.module ? `<span class="module-tag">${escapeHtml(item.module)}</span>` : ''}<b title="${escapeHtml(item.title)}">${escapeHtml(item.title)}</b></div><div class="central-ref-meta"><span class="relevance">${Math.round((item.relevance || 0) * 100)}%</span>${safeHttpUrl(item.url) ? `<a href="${escapeHtml(safeHttpUrl(item.url))}" target="_blank" rel="noopener noreferrer">Abrir ↗</a>` : ''}</div>${item.match_reason ? `<small>${escapeHtml(item.match_reason)}</small>` : ''}</div>`).join('')
    : '<small class="central-ref-empty">Nenhum artigo da Central correspondeu a este atendimento.</small>';
  const searched = terms.length ? `<small class="central-ref-terms">Pesquisado na Central: ${terms.map((t) => `“${escapeHtml(t)}”`).join(', ')}</small>` : '';
  return `<div class="central-refs"><div class="central-refs-head"><b>ARTIGOS DA CENTRAL USADOS COMO REFERÊNCIA</b><span class="source-count">${articles.length}</span></div>${searched}${list}</div>`;
}
function renderAnalysis(data) {
  const sections = [
    ['Problema identificado', data.problema], ['Módulo / funcionalidade', data.modulo],
    ['Mensagens de erro', data.mensagens_erro], ['Evidências visuais', data.evidencias_visuais],
    ['Verificações e ações observadas', data.verificacoes_e_acoes_observadas],
    ['Orientações faladas', data.orientacoes_faladas], ['Resultado', data.resultado],
    ['Pendências', data.pendencias], ['Procedimentos recomendados', data.procedimentos_recomendados],
    ['Observações de confiança', data.observacoes_de_confianca],
  ];
  $('analysisResult').innerHTML = centralRefsHtml() + `<div class="analysis-block">${sections.filter(([, value]) => value !== undefined && value !== null && value !== '' && !(Array.isArray(value) && !value.length)).map(([title, value]) => `<div class="analysis-field"><b>${escapeHtml(title)}</b>${Array.isArray(value) ? `<ul>${value.map((item) => `<li>${escapeHtml(typeof item === 'string' ? item : JSON.stringify(item))}</li>`).join('')}</ul>` : `<p>${escapeHtml(typeof value === 'string' ? value : JSON.stringify(value))}</p>`}</div>`).join('')}</div>`;
}

// Mostra um registro SGD (gerado agora ou automaticamente ao encerrar).
async function applySgdResult(result, message) {
  $('sgdOutput').value = result.registro || '';
  renderSgdSummary({ module: result.modulo, subject: result.assunto, question: result.duvida });
  $('sgdState').className = 'state-pill state-live';
  $('sgdState').innerHTML = '<i></i> Registro gerado';
  $('copyBtn').disabled = !result.registro;
  $('shortBtn').disabled = false; $('didacticBtn').disabled = false;
  $('validateBtn').disabled = !result.registro;
  $('versionsBtn').disabled = false;
  await loadVersions(false);
  if (message) toast(message, 'success');
}
function notesChangedSinceAnalysis() {
  const notes = $('technicianNotes').value;
  return Boolean(notes.trim()) && notes !== (state.analyzedNotes ?? '');
}
async function generateRegister(mode = 'normal') {
  if (!state.attendanceId) return;
  $('generateBtn').disabled = true;
  $('shortBtn').disabled = true; $('didacticBtn').disabled = true;
  try {
    // 1) Análise em andamento (ex.: automática ao encerrar): espera.
    if (state.analysisPromise) {
      $('sgdState').className = 'state-pill state-warn';
      $('sgdState').innerHTML = '<i></i> Aguardando a análise';
      if (!$('sgdOutput').value.trim()) $('sgdOutput').value = 'Aguardando a análise do atendimento terminar (o registro sai junto)…';
      await state.analysisPromise;
    }
    const hasAnalysis = state.analysis && Object.keys(state.analysis).length;
    // 2) O registro automático já está na tela e nada mudou: não gera de novo.
    if (mode === 'normal' && state.autoSgdFresh && !notesChangedSinceAnalysis() && $('sgdOutput').value.trim()) {
      state.autoSgdFresh = false; // um segundo clique gera uma nova versão
      toast('O registro já foi gerado automaticamente ao encerrar. Clique de novo em Gerar para criar outra versão, ou use Mais curto / Mais didático.', 'success');
      return;
    }
    // 3) Sem análise, ou notas novas: analisa (e no modo normal já sai o SGD).
    if (!hasAnalysis || notesChangedSinceAnalysis()) {
      $('sgdState').className = 'state-pill state-warn';
      $('sgdState').innerHTML = '<i></i> Analisando';
      $('sgdOutput').value = 'Analisando o atendimento, buscando o artigo na Central e gerando o registro…';
      const ok = await runAnalysis({ withSgd: mode === 'normal' });
      if (ok && mode === 'normal' && state.autoSgdFresh) { state.autoSgdFresh = false; return; }
      if (!ok) toast('A análise falhou; gerando o registro direto da transcrição.', 'error');
    }
    // 4) Geração dedicada (também é o plano B quando a análise falha).
    $('sgdState').className = 'state-pill state-warn';
    $('sgdState').innerHTML = '<i></i> Gerando';
    $('sgdOutput').value = 'Gerando registro SGD…';
    const result = await api(`/api/attendances/${state.attendanceId}/generate`, { method: 'POST', body: { mode, notes: $('technicianNotes').value } });
    state.autoSgdFresh = false;
    await applySgdResult(result, 'Registro SGD gerado. Revise antes de copiar.');
  } catch (error) {
    $('sgdOutput').value = '';
    $('sgdState').className = 'state-pill state-warn';
    $('sgdState').innerHTML = '<i></i> Falha na geração';
    toast(error.message, 'error');
  } finally {
    $('generateBtn').disabled = false;
    if ($('sgdOutput').value.trim()) { $('shortBtn').disabled = false; $('didacticBtn').disabled = false; }
  }
}

// Prévia durante o atendimento: busca na Central pelas palavras-chave da
// transcrição (sem IA), a cada minuto, para os artigos já estarem prontos.
async function centralLivePreview() {
  if (!state.attendanceId || !state.displayStream || state.stopping) return;
  const count = state.transcripts.length;
  if (!count || count === state.liveLastCount) return;
  state.liveLastCount = count;
  try {
    const data = await api(`/api/attendances/${state.attendanceId}/central-live`, { method: 'POST' });
    if (!data.enabled || !data.articles?.length || (state.analysis && Object.keys(state.analysis).length)) return;
    state.livePreview = data;
    $('analysisResult').innerHTML = `<div class="central-refs"><div class="central-refs-head"><b>PRÉVIA · POSSÍVEIS ARTIGOS DA CENTRAL</b><span class="source-count">${data.articles.length}</span></div>${data.terms?.length ? `<small class="central-ref-terms">Pelas palavras da conversa: ${data.terms.map((t) => `“${escapeHtml(t)}”`).join(', ')}</small>` : ''}${data.articles.map((item) => `<div class="central-ref"><div class="central-ref-main">${item.module ? `<span class="module-tag">${escapeHtml(item.module)}</span>` : ''}<b title="${escapeHtml(item.title)}">${escapeHtml(item.title)}</b></div><div class="central-ref-meta">${safeHttpUrl(item.url) ? `<a href="${escapeHtml(safeHttpUrl(item.url))}" target="_blank" rel="noopener noreferrer">Abrir ↗</a>` : ''}</div></div>`).join('')}<small class="central-ref-terms">Ao encerrar, a IA confirma qual artigo corresponde ao atendimento.</small></div>`;
  } catch (_) { /* prévia é opcional */ }
}
// Assunto e interpretação da dúvida: gerados junto com o SGD, editáveis e copiáveis.
function renderSgdSummary({ module = '', subject = '', question = '' } = {}) {
  const has = Boolean(subject || question);
  $('sgdSummary').classList.toggle('hidden', !has);
  $('sgdModule').textContent = module || 'Geral';
  $('sgdSubject').value = subject || '';
  $('sgdQuestion').value = question || '';
  $('sgdTopicTitle').textContent = subject || '';
}

let sgdSummaryTimer = null;
function saveSgdSummarySoon() {
  $('sgdTopicTitle').textContent = $('sgdSubject').value;
  clearTimeout(sgdSummaryTimer);
  sgdSummaryTimer = setTimeout(async () => {
    if (!state.attendanceId) return;
    try {
      await api(`/api/attendances/${state.attendanceId}/sgd-summary`, {
        method: 'PUT', body: { module: $('sgdModule').textContent, subject: $('sgdSubject').value, question: $('sgdQuestion').value },
      });
    } catch (error) { toast(`Não foi possível salvar o assunto: ${error.message}`, 'error'); }
  }, 800);
}
$('sgdSubject').addEventListener('input', saveSgdSummarySoon);
$('sgdQuestion').addEventListener('input', saveSgdSummarySoon);

async function copyField(id, label) {
  const field = $(id);
  const text = field.value.trim();
  if (!text) return;
  try { await navigator.clipboard.writeText(text); toast(`${label} copiado.`, 'success'); }
  catch (_) { field.select(); document.execCommand('copy'); toast(`${label} copiado.`, 'success'); }
}
$('copySubjectBtn').addEventListener('click', () => copyField('sgdSubject', 'Assunto'));
$('copyQuestionBtn').addEventListener('click', () => copyField('sgdQuestion', 'Interpretação da dúvida'));

$('generateBtn').addEventListener('click', () => generateRegister('normal'));
$('shortBtn').addEventListener('click', () => generateRegister('short'));
$('didacticBtn').addEventListener('click', () => generateRegister('didactic'));
$('sgdOutput').addEventListener('input', () => {
  $('sgdState').className = 'state-pill state-warn';
  $('sgdState').innerHTML = '<i></i> Edição pendente';
  $('copyBtn').disabled = !$('sgdOutput').value.trim();
});
$('copyBtn').addEventListener('click', async () => {
  const text = $('sgdOutput').value;
  if (!text.trim()) return;
  try {
    await navigator.clipboard.writeText(text);
    if (state.attendanceId) await api(`/api/attendances/${state.attendanceId}/sgd`, { method: 'PUT', body: { sgd_text: text } });
    toast('Registro copiado e versão editada salva no histórico.', 'success');
  } catch (error) {
    try { $('sgdOutput').select(); document.execCommand('copy'); toast('Texto copiado. Não foi possível confirmar o salvamento: ' + error.message, ''); }
    catch (_) { toast('Não foi possível copiar automaticamente. Selecione o texto e copie manualmente.', 'error'); }
  }
});
$('validateBtn').addEventListener('click', async () => {
  const text = $('sgdOutput').value.trim();
  if (!text) return;
  $('validateBtn').disabled = true;
  $('validationResult').classList.remove('hidden');
  $('validationResult').textContent = 'Validando registro…';
  try {
    const result = await api(`/api/attendances/${state.attendanceId}/validate`, { method: 'POST', body: { sgd_text: text } });
    const data = result.validation;
    const status = data.status || 'sem_base_suficiente';
    $('validationResult').className = `validation-result ${status === 'coerente' ? '' : 'warn'}`;
    $('validationResult').innerHTML = `<b>${escapeHtml(status.replaceAll('_', ' ').toUpperCase())}</b><br>${escapeHtml(data.recomendacao || data.resposta_textual || 'Verifique os pontos retornados pela validação.')}${Array.isArray(data.pontos_sem_evidencia) && data.pontos_sem_evidencia.length ? `<br><br><b>Sem evidência:</b> ${escapeHtml(data.pontos_sem_evidencia.join('; '))}` : ''}${Array.isArray(data.divergencias_dos_artigos) && data.divergencias_dos_artigos.length ? `<br><br><b>Divergências:</b> ${escapeHtml(data.divergencias_dos_artigos.join('; '))}` : ''}`;
  } catch (error) {
    $('validationResult').className = 'validation-result warn';
    $('validationResult').textContent = error.message;
  } finally { $('validateBtn').disabled = false; }
});

async function loadVersions(showPanel = true) {
  if (!state.attendanceId) return;
  try {
    const data = await api(`/api/attendances/${state.attendanceId}/versions`);
    $('versionsBtn').disabled = !data.items.length;
    $('versionsPanel').innerHTML = data.items.length ? data.items.map((item) => `<div class="version-item"><div class="version-item-head"><b>${escapeHtml(item.label)}</b><span>${new Date(item.created_at).toLocaleString('pt-BR')}</span></div><pre>${escapeHtml(item.content.slice(0, 1800))}${item.content.length > 1800 ? '…' : ''}</pre><button type="button" data-restore-version="${item.id}">Restaurar esta versão</button></div>`).join('') : '<div class="muted">Nenhuma versão gravada.</div>';
    document.querySelectorAll('[data-restore-version]').forEach((button) => button.addEventListener('click', () => {
      const version = data.items.find((item) => item.id === button.dataset.restoreVersion);
      if (version) { $('sgdOutput').value = version.content; $('sgdState').className = 'state-pill state-warn'; $('sgdState').innerHTML = '<i></i> Versão restaurada'; $('copyBtn').disabled = false; }
    }));
    if (showPanel) $('versionsPanel').classList.toggle('hidden');
  } catch (error) { toast(error.message, 'error'); }
}
$('versionsBtn').addEventListener('click', () => loadVersions(true));
$('sgdOutput').addEventListener('blur', async () => {
  if (!state.attendanceId || !$('sgdOutput').value.trim()) return;
  try { await api(`/api/attendances/${state.attendanceId}/sgd`, { method: 'PUT', body: { sgd_text: $('sgdOutput').value } }); await loadVersions(false); }
  catch (error) { toast(`Não foi possível salvar a edição: ${error.message}`, 'error'); }
});

const historyState = { items: [], total: 0, selected: new Set() };
async function loadHistory() {
  $('historyTable').innerHTML = '<div class="loading-line">Carregando histórico…</div>';
  historyState.selected.clear();
  try {
    const data = await api('/api/attendances');
    historyState.items = data.items;
    historyState.total = data.total ?? data.items.length;
    renderHistory();
  } catch (error) {
    $('historyBulkBar').classList.add('hidden');
    $('historyTable').innerHTML = `<div class="loading-line">${escapeHtml(error.message)}</div>`;
  }
}
function historyLabel(item) { return new Date(item.started_at).toLocaleString('pt-BR'); }
function renderHistory() {
  const items = historyState.items;
  $('historyBulkBar').classList.toggle('hidden', !items.length);
  if (!items.length) { $('historyTable').innerHTML = '<div class="loading-line">Nenhum atendimento salvo ainda.</div>'; return; }
  $('historyTable').innerHTML = `<div class="history-row history-head"><label class="history-check" title="Selecionar todos"><input type="checkbox" id="historySelectAll"/></label><span>INÍCIO</span><span>RESPONSÁVEL</span><span>DURAÇÃO</span><span>STATUS</span><span>AÇÃO</span></div>${items.map((item) => `<div class="history-row ${historyState.selected.has(item.id) ? 'is-selected' : ''}"><label class="history-check"><input type="checkbox" data-select-attendance="${item.id}" ${historyState.selected.has(item.id) ? 'checked' : ''}/></label><b>${historyLabel(item)}</b><span>${escapeHtml(item.username || state.user.username)}</span><span>${fmtDuration(item.duration_seconds || 0)}</span><span>${item.status === 'finalizado' ? 'Finalizado' : 'Em andamento'}</span><span class="history-actions"><button class="history-open" data-open-attendance="${item.id}">Abrir registro</button><button class="history-open history-delete" data-delete-attendance="${item.id}" title="Excluir registro">Excluir</button></span></div>`).join('')}`;
  updateHistoryBulk();
}
function updateHistoryBulk() {
  const count = historyState.selected.size;
  const items = historyState.items;
  $('historySelectedCount').textContent = count ? `${count} selecionado${count === 1 ? '' : 's'}` : 'Nenhum selecionado';
  $('historyDeleteSelected').disabled = !count;
  $('historyDeleteSelected').textContent = count ? `Excluir selecionados (${count})` : 'Excluir selecionados';
  $('historyDeleteAll').textContent = `Excluir todos (${historyState.total})`;
  const all = $('historySelectAll');
  if (all) {
    all.checked = count > 0 && count === items.length;
    all.indeterminate = count > 0 && count < items.length;
  }
  document.querySelectorAll('[data-select-attendance]').forEach((box) => box.closest('.history-row').classList.toggle('is-selected', box.checked));
}
$('historyTable').addEventListener('change', (event) => {
  if (event.target.id === 'historySelectAll') {
    const on = event.target.checked;
    historyState.selected = new Set(on ? historyState.items.map((item) => item.id) : []);
    document.querySelectorAll('[data-select-attendance]').forEach((box) => { box.checked = on; });
  } else if (event.target.dataset.selectAttendance) {
    const id = event.target.dataset.selectAttendance;
    if (event.target.checked) historyState.selected.add(id); else historyState.selected.delete(id);
  }
  updateHistoryBulk();
});
$('historyTable').addEventListener('click', (event) => {
  const open = event.target.closest('[data-open-attendance]');
  const del = event.target.closest('[data-delete-attendance]');
  if (open) openAttendance(open.dataset.openAttendance);
  if (del) {
    const item = historyState.items.find((x) => x.id === del.dataset.deleteAttendance);
    if (item) deleteAttendance(item.id, historyLabel(item));
  }
});
// O atendimento que está sendo gravado agora não pode ser apagado.
function capturingId() { return (state.displayStream || state.stopping) ? state.attendanceId : null; }
function afterAttendancesDeleted(ids) {
  if (state.attendanceId && ids.includes(state.attendanceId)) {
    // O atendimento aberto no Suporte IA Web deixou de existir.
    state.attendanceId = null;
    ['analyzeBtn', 'generateBtn', 'copyBtn', 'shortBtn', 'didacticBtn', 'validateBtn', 'versionsBtn'].forEach((btnId) => { $(btnId).disabled = true; });
    $('captureState').className = 'state-pill state-idle';
    $('captureState').innerHTML = '<i></i> Registro excluído';
  }
}
$('historyDeleteSelected').addEventListener('click', async () => {
  let ids = [...historyState.selected];
  const live = capturingId();
  if (live && ids.includes(live)) {
    ids = ids.filter((id) => id !== live);
    toast('O atendimento em andamento foi deixado de fora: encerre-o antes de excluí-lo.', 'error');
  }
  if (!ids.length) return;
  if (!confirm(`Excluir ${ids.length} atendimento${ids.length === 1 ? '' : 's'} selecionado${ids.length === 1 ? '' : 's'}?\n\nSerão apagados a transcrição, as gravações de áudio e tela e o registro SGD de cada um. Essa ação não pode ser desfeita.`)) return;
  try {
    const result = await api('/api/attendances/bulk-delete', { method: 'POST', body: { ids } });
    afterAttendancesDeleted(ids);
    toast(`${result.deleted} atendimento(s) excluído(s).`, 'success');
  } catch (error) { toast(error.message, 'error'); }
  await loadHistory();
});
$('historyDeleteAll').addEventListener('click', async () => {
  const total = historyState.total;
  if (!total) return;
  const scope = state.user.role === 'admin' ? 'de TODA a equipe (todos os usuários)' : 'do seu usuário';
  const typed = prompt(`Você vai excluir TODOS os ${total} atendimentos ${scope}, com transcrições, gravações e registros SGD.\nEssa ação não pode ser desfeita.\n\nPara confirmar, digite EXCLUIR:`);
  if (typed === null) return;
  if (typed.trim().toUpperCase() !== 'EXCLUIR') { toast('Exclusão cancelada: a confirmação não confere.', 'error'); return; }
  const live = capturingId();
  try {
    const result = await api('/api/attendances/bulk-delete', { method: 'POST', body: { all: true, exclude_ids: live ? [live] : [] } });
    afterAttendancesDeleted(historyState.items.map((item) => item.id).filter((id) => id !== live));
    if (live) toast('O atendimento em andamento foi mantido.', 'error');
    toast(`${result.deleted} atendimento(s) excluído(s).`, 'success');
  } catch (error) { toast(error.message, 'error'); }
  await loadHistory();
});
$('refreshHistory').addEventListener('click', loadHistory);
async function deleteAttendance(id, label) {
  if (id === capturingId()) {
    toast('Encerre o atendimento em andamento antes de excluí-lo.', 'error');
    return;
  }
  if (!confirm(`Excluir o atendimento de ${label}?\n\nSerão apagados a transcrição, as gravações de áudio e tela e o registro SGD. Essa ação não pode ser desfeita.`)) return;
  try {
    await api(`/api/attendances/${encodeURIComponent(id)}`, { method: 'DELETE' });
    afterAttendancesDeleted([id]);
    toast('Atendimento excluído.', 'success');
  } catch (error) { toast(error.message, 'error'); }
  await loadHistory();
}
async function openAttendance(id) {
  try {
    const data = await api(`/api/attendances/${id}`);
    state.attendanceId = data.id;
    state.transcripts = data.transcript || [];
    state.analysis = data.analysis || {};
    state.articles = data.articles || [];
    state.centralTerms = [];
    state.analysisPromise = null;
    state.autoSgdFresh = false;
    state.analyzedNotes = data.notes || '';
    $('technicianNotes').value = data.notes || '';
    $('sgdOutput').value = data.sgd_text || '';
    renderSgdSummary({ module: data.sgd_module, subject: data.sgd_subject, question: data.sgd_question });
    renderTranscript();
    ['cliente', 'tecnico'].forEach((source) => {
      const media = data.media?.[source];
      const player = audioPlayers[source];
      if (media) {
        player.setRecording({ url: media.url, peaks: media.peaks || [], duration: media.duration || data.duration_seconds || 0, name: `${source}-${data.id.slice(0, 8)}.webm` });
        setAudioInfo(source, `Gravação completa salva · ${fmtBytes(media.bytes)}`);
        updatePill(AUDIO_SOURCES[source].pill, 'SALVO', true);
      } else {
        player.reset();
        setAudioInfo(source, 'Nenhuma gravação completa salva neste atendimento');
        updatePill(AUDIO_SOURCES[source].pill, 'SEM ÁUDIO', false);
      }
    });
    if (Object.keys(state.analysis).length) renderAnalysis(state.analysis);
    else $('analysisResult').innerHTML = '<div class="knowledge-empty">Sem análise salva.</div>';
    $('generateBtn').disabled = false;
    $('copyBtn').disabled = !data.sgd_text;
    $('shortBtn').disabled = !data.sgd_text;
    $('didacticBtn').disabled = !data.sgd_text;
    $('validateBtn').disabled = !data.sgd_text;
    $('versionsBtn').disabled = !data.sgd_text;
    $('versionsPanel').classList.add('hidden');
    await loadVersions(false);
    $('analyzeBtn').disabled = true;
    $('captureState').className = 'state-pill state-idle';
    $('captureState').innerHTML = '<i></i> Histórico carregado';
    $('timer').textContent = fmtDuration(data.duration_seconds || 0);
    if (data.media?.screen) {
      showScreenThumb({
        url: data.media.screen.url, duration: data.media.screen.duration || data.duration_seconds || 0,
        bytes: data.media.screen.bytes, name: `tela-${data.id.slice(0, 8)}.webm`, status: 'Salva no servidor', statusKind: 'ok',
      });
      $('screenSourceLabel').textContent = 'Atendimento salvo · gravação da tela disponível';
    } else {
      resetScreenThumb();
      $('screenVideo').classList.add('hidden');
      $('screenPreview').querySelector('.preview-placeholder')?.classList.remove('hidden');
      $('screenSourceLabel').textContent = 'Atendimento salvo · sem gravação da tela';
    }
    showView('support');
  } catch (error) { toast(error.message, 'error'); }
}

async function loadSettings() {
  try {
    const data = await api('/api/admin/settings');
    $('geminiConfigured').textContent = data.gemini_configured ? 'Chave cadastrada no backend' : 'Não configurada';
    $('geminiModel').value = data.gemini_model;
    $('centralUrl').value = data.central_url;
    $('centralAutoSearch').checked = data.central_auto_search !== false;
    $('settingsKnowledgeCount').textContent = `${data.knowledge_count} artigos`;
    $('knowledgeCount').textContent = data.knowledge_count;
  } catch (error) { toast(error.message, 'error'); }
}
$('settingsForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  $('settingsMessage').textContent = 'Salvando…';
  try {
    const data = await api('/api/admin/settings', {
      method: 'POST', body: {
        gemini_api_key: $('geminiKey').value,
        gemini_model: $('geminiModel').value,
        central_url: $('centralUrl').value,
        central_auto_search: $('centralAutoSearch').checked,
      },
    });
    $('geminiKey').value = '';
    $('geminiConfigured').textContent = data.gemini_configured ? 'Chave cadastrada no backend' : 'Não configurada';
    const checks = Object.values(data.checks || {}).map((msg) => `Gemini: ${msg}`);
    $('settingsMessage').textContent = ['Configurações salvas.', ...checks].join(' · ');
    await refreshStatus();
    toast('Integrações atualizadas com armazenamento protegido no backend.', 'success');
  } catch (error) { $('settingsMessage').textContent = error.message; toast(error.message, 'error'); }
});
async function testApiKey(provider) {
  const input = $('geminiKey');
  const help = $('geminiConfigured');
  help.textContent = 'Testando…';
  try {
    const result = await api('/api/admin/settings/test', {
      method: 'POST', body: { provider, api_key: input.value, model: provider === 'gemini' ? $('geminiModel').value : '' },
    });
    help.textContent = (result.status === 'ok' ? '✓ ' : '⚠ ') + result.message;
    toast(result.message, result.status === 'ok' ? 'success' : 'error');
  } catch (error) { help.textContent = error.message; toast(error.message, 'error'); }
}
$('testGeminiBtn').addEventListener('click', () => testApiKey('gemini'));
$('centralImportForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  const urls = $('centralImportUrls').value.trim();
  if (!urls) return;
  $('centralImportBtn').disabled = true;
  $('centralImportMessage').textContent = 'Lendo os artigos na Central (1 por segundo)…';
  $('centralImportResults').innerHTML = '';
  try {
    const data = await api('/api/admin/knowledge/central', { method: 'POST', body: { urls } });
    $('centralImportResults').innerHTML = data.results.map((item) => item.ok
      ? `<span class="ok">✓ ${escapeHtml(item.title)}</span>`
      : `<span class="fail">✕ ${escapeHtml(String(item.code))}: ${escapeHtml(item.error)}</span>`).join('');
    $('centralImportMessage').textContent = `${data.imported} de ${data.results.length} artigo(s) importados · ${data.total} na base.`;
    if (data.imported) $('centralImportUrls').value = '';
    await refreshStatus(); await loadSettings();
  } catch (error) { $('centralImportMessage').textContent = error.message; toast(error.message, 'error'); }
  finally { $('centralImportBtn').disabled = false; }
});
$('articleForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  $('articleMessage').textContent = 'Salvando…';
  try {
    const data = await api('/api/admin/knowledge/add', {
      method: 'POST', body: { title: $('articleTitle').value, url: $('articleUrl').value, body: $('articleBody').value },
    });
    $('articleTitle').value = ''; $('articleUrl').value = ''; $('articleBody').value = '';
    $('articleMessage').textContent = `Artigo adicionado · ${data.total} artigo(s) na base.`;
    await refreshStatus(); await loadSettings();
    toast('Artigo adicionado à base da Central.', 'success');
  } catch (error) { $('articleMessage').textContent = error.message; toast(error.message, 'error'); }
});
$('knowledgeForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  const file = $('knowledgeFile').files[0]; if (!file) return;
  const form = new FormData(); form.append('file', file);
  $('importMessage').textContent = 'Importando…';
  try {
    const data = await api('/api/admin/knowledge/import', { method: 'POST', body: form });
    $('importMessage').textContent = `${data.imported} artigo(s) importados.`;
    $('knowledgeFile').value = '';
    await refreshStatus(); await loadSettings();
    toast(`${data.imported} artigos importados para a busca local.`, 'success');
  } catch (error) { $('importMessage').textContent = error.message; toast(error.message, 'error'); }
});
// ============================================================
// Presença: avisa o servidor que este usuário está com o site aberto
// ============================================================
const presence = {
  tabId: (crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(36).slice(2)}`).replace(/[^A-Za-z0-9_-]/g, ''),
  timer: null,
};
function sendPresence(online = true) {
  if (!state.user) return;
  const body = JSON.stringify({ tab_id: presence.tabId, online });
  // keepalive permite que o aviso de saída chegue mesmo com a aba fechando.
  fetch('/api/presence', { method: 'POST', credentials: 'same-origin', keepalive: true, headers: { 'Content-Type': 'application/json' }, body })
    .then((r) => (r.ok ? r.json() : null))
    .then((data) => { if (data && typeof data.online_count === 'number') setNavOnline(data.online_count); })
    .catch(() => {});
}
function startPresence() {
  stopPresence();
  sendPresence(true);
  presence.timer = setInterval(() => sendPresence(true), 25000);
}
function stopPresence() {
  if (presence.timer) clearInterval(presence.timer);
  presence.timer = null;
}
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible' && presence.timer) sendPresence(true); });
window.addEventListener('pagehide', () => { if (presence.timer) sendPresence(false); });
window.addEventListener('pageshow', (event) => { if (event.persisted && presence.timer) sendPresence(true); });
function setNavOnline(count) { $('navOnlineCount').textContent = count; }

// ============================================================
// Painel do Administrador
// ============================================================
Object.assign(state, { adminTab: 'users', adminUsers: [], adminQueues: [], adminProfiles: [], userFilter: 'all', adminTimer: null, editingUserId: null });

function stopAdminRefresh() {
  if (state.adminTimer) clearInterval(state.adminTimer);
  state.adminTimer = null;
}
function openAdmin() {
  setAdminTab(state.adminTab || 'users');
  loadAdminData();
  stopAdminRefresh();
  state.adminTimer = setInterval(() => { if (document.visibilityState === 'visible') loadAdminUsers(true); }, 15000);
}
function setAdminTab(tab) {
  state.adminTab = tab;
  document.querySelectorAll('.admin-tab').forEach((el) => el.classList.toggle('active', el.dataset.adminTab === tab));
  document.querySelectorAll('.admin-pane').forEach((el) => el.classList.toggle('hidden', el.dataset.adminPane !== tab));
  if (tab === 'integrations' || tab === 'knowledge') loadSettings();
  if (tab === 'knowledge') loadCentralModules();
}
document.querySelectorAll('.admin-tab').forEach((el) => el.addEventListener('click', () => setAdminTab(el.dataset.adminTab)));

async function loadAdminData() {
  await Promise.all([loadAdminQueues(), loadAdminProfiles()]);
  await loadAdminUsers();
}
async function loadAdminProfiles() {
  try {
    const data = await api('/api/admin/profiles');
    state.adminProfiles = data.items;
    renderProfileOptions('newProfile', $('newProfile').value || 'tecnico');
    if (state.editingUserId) renderProfileOptions('editProfile', $('editProfile').value);
    renderProfiles();
  } catch (error) { toast(error.message, 'error'); }
}
function accessLabel(access) { return access === 'admin' ? 'acesso de administrador' : 'acesso de técnico'; }
function renderProfileOptions(selectId, selected, adminOnly = false) {
  const select = $(selectId);
  select.innerHTML = state.adminProfiles.map((p) => `<option value="${escapeHtml(p.id)}" ${adminOnly && p.access !== 'admin' ? 'disabled' : ''}>${escapeHtml(p.name)}${p.builtin ? '' : ` (${accessLabel(p.access)})`}</option>`).join('');
  if (selected && state.adminProfiles.some((p) => p.id === selected)) select.value = selected;
}
function renderProfiles() {
  $('profilesList').innerHTML = state.adminProfiles.map((p) => {
    const members = state.adminUsers.filter((u) => u.profile_id === p.id);
    const names = members.map((u) => `<span class="queue-member ${u.online ? 'is-online' : ''}"><i></i>${escapeHtml(u.full_name || u.username)}</span>`).join('');
    const access = `<select class="plain-select" data-profile-access="${escapeHtml(p.id)}" ${p.builtin ? 'disabled title="O nível dos perfis padrão é fixo"' : ''}><option value="tecnico" ${p.access === 'tecnico' ? 'selected' : ''}>Acesso de técnico</option><option value="admin" ${p.access === 'admin' ? 'selected' : ''}>Acesso de administrador</option></select>`;
    const actions = p.builtin
      ? '<span class="me-tag">padrão</span>'
      : `<button type="button" class="btn btn-quiet btn-mini" data-rename-profile="${escapeHtml(p.id)}">Renomear</button><button type="button" class="btn btn-quiet btn-mini btn-danger-quiet" data-delete-profile="${escapeHtml(p.id)}">Excluir</button>`;
    return `<div class="queue-row"><div class="queue-row-head"><span class="role-tag ${p.access === 'admin' ? 'role-admin' : ''}">${escapeHtml(p.name)}</span>${access}<span class="source-count">${p.member_count} usuário${p.member_count === 1 ? '' : 's'}</span><span class="queue-actions">${actions}</span></div><div class="queue-members">${names || '<span class="muted">Nenhum usuário com este perfil.</span>'}</div></div>`;
  }).join('');
}
async function saveProfile(profile, changes) {
  try {
    await api(`/api/admin/profiles/${encodeURIComponent(profile.id)}`, { method: 'PUT', body: { name: profile.name, access: profile.access, ...changes } });
    toast('Perfil atualizado.', 'success');
  } catch (error) { toast(error.message, 'error'); }
  await loadAdminData();
}
$('profilesList').addEventListener('change', (event) => {
  const select = event.target.closest('[data-profile-access]');
  const profile = state.adminProfiles.find((p) => p.id === select?.dataset.profileAccess);
  if (!profile) return;
  if (profile.member_count && !confirm(`Mudar "${profile.name}" para ${accessLabel(select.value)}? Isso vale para os ${profile.member_count} usuário(s) com este perfil.`)) { select.value = profile.access; return; }
  saveProfile(profile, { access: select.value });
});
$('profilesList').addEventListener('click', async (event) => {
  const renameBtn = event.target.closest('[data-rename-profile]');
  const deleteBtn = event.target.closest('[data-delete-profile]');
  const id = renameBtn?.dataset.renameProfile || deleteBtn?.dataset.deleteProfile;
  const profile = state.adminProfiles.find((p) => p.id === id);
  if (!profile) return;
  if (renameBtn) {
    const name = prompt('Novo nome do perfil:', profile.name);
    if (name && name.trim() !== profile.name) saveProfile(profile, { name });
    return;
  }
  const base = profile.access === 'admin' ? 'Administrador' : 'Técnico';
  const warn = profile.member_count ? ` ${profile.member_count} usuário(s) passarão para o perfil ${base}.` : '';
  if (!confirm(`Excluir o perfil "${profile.name}"?${warn}`)) return;
  try {
    await api(`/api/admin/profiles/${encodeURIComponent(id)}`, { method: 'DELETE' });
    toast('Perfil excluído.', 'success');
  } catch (error) { toast(error.message, 'error'); }
  await loadAdminData();
});
$('profileForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  $('profileMessage').textContent = '';
  try {
    const result = await api('/api/admin/profiles', { method: 'POST', body: { name: $('profileName').value, access: $('profileAccess').value } });
    $('profileName').value = '';
    await loadAdminData();
    toast(`Perfil ${result.name} criado.`, 'success');
  } catch (error) { $('profileMessage').textContent = error.message; toast(error.message, 'error'); }
});

// Criação rápida de fila/perfil dentro dos formulários de usuário
document.addEventListener('click', (event) => {
  const toggle = event.target.closest('[data-toggle-create]');
  if (!toggle) return;
  const box = $(toggle.dataset.toggleCreate);
  box.classList.toggle('hidden');
  if (!box.classList.contains('hidden')) box.querySelector('input').focus();
  else box.querySelector('input').value = '';
});
async function inlineCreate(box) {
  const input = box.querySelector('input');
  const name = input.value.trim();
  if (!name) { input.focus(); return; }
  const button = box.querySelector('[data-inline-create]');
  button.disabled = true;
  try {
    if (box.dataset.create === 'queue') {
      const keep = { newQueues: checkedQueues('newQueues'), editQueues: checkedQueues('editQueues') };
      const result = await api('/api/admin/queues', { method: 'POST', body: { name } });
      keep[box.dataset.target].push(result.id);
      await loadAdminQueues();
      renderQueueChecks('newQueues', keep.newQueues);
      if (state.editingUserId) renderQueueChecks('editQueues', keep.editQueues);
      toast(`Fila ${result.name} criada e marcada.`, 'success');
    } else {
      const access = box.querySelector('[data-access]').value;
      const result = await api('/api/admin/profiles', { method: 'POST', body: { name, access } });
      const keepNew = $('newProfile').value;
      const keepEdit = $('editProfile').value;
      await loadAdminProfiles();
      renderProfileOptions('newProfile', box.dataset.target === 'newProfile' ? result.id : keepNew);
      const me = state.adminUsers.find((u) => u.id === state.editingUserId)?.is_me;
      if (state.editingUserId) renderProfileOptions('editProfile', box.dataset.target === 'editProfile' ? result.id : keepEdit, me);
      box.classList.add('hidden');
      toast(`Perfil ${result.name} criado e selecionado.`, 'success');
    }
    input.value = '';
    renderAdminStats();
  } catch (error) { toast(error.message, 'error'); }
  finally { button.disabled = false; }
}
document.querySelectorAll('.inline-create').forEach((box) => {
  box.querySelector('[data-inline-create]').addEventListener('click', () => inlineCreate(box));
  // Enter cria a fila/perfil em vez de enviar o formulário do usuário.
  box.querySelector('input').addEventListener('keydown', (event) => {
    if (event.key === 'Enter') { event.preventDefault(); inlineCreate(box); }
  });
});
async function loadAdminUsers(silent = false) {
  try {
    const data = await api('/api/admin/users');
    state.adminUsers = data.items;
    renderAdminStats();
    renderUsersTable();
    renderQueues();
    renderProfiles();
    setNavOnline(data.online_count);
    $('usersUpdated').textContent = `Atualizado às ${new Date().toLocaleTimeString('pt-BR', { hour: '2-digit', minute: '2-digit', second: '2-digit' })}`;
  } catch (error) { if (!silent) toast(error.message, 'error'); }
}
async function loadAdminQueues() {
  try {
    const data = await api('/api/admin/queues');
    state.adminQueues = data.items;
    renderQueues();
    renderQueueFilter();
    renderQueueChecks('newQueues', checkedQueues('newQueues'));
    renderAdminStats();
  } catch (error) { toast(error.message, 'error'); }
}

function renderAdminStats() {
  const users = state.adminUsers;
  const active = users.filter((u) => u.active);
  $('statUsers').textContent = users.length;
  $('statUsersDetail').textContent = users.length - active.length ? `${active.length} ativos · ${users.length - active.length} desativados` : 'todos ativos';
  $('statOnline').textContent = users.filter((u) => u.online).length;
  $('statTechs').textContent = active.filter((u) => u.role === 'tecnico').length;
  const admins = active.filter((u) => u.role === 'admin').length;
  $('statAdmins').textContent = `${admins} administrador${admins === 1 ? '' : 'es'}`;
  $('statQueues').textContent = state.adminQueues.length;
}

function fmtRelative(iso) {
  if (!iso) return 'nunca acessou';
  const diff = (Date.now() - new Date(iso).getTime()) / 1000;
  if (diff < 90) return 'visto agora há pouco';
  if (diff < 3600) return `visto há ${Math.round(diff / 60)} min`;
  if (diff < 86400) return `visto há ${Math.round(diff / 3600)} h`;
  if (diff < 172800) return 'visto ontem';
  return `visto em ${new Date(iso).toLocaleDateString('pt-BR')}`;
}
function fmtDate(iso) { return iso ? new Date(iso).toLocaleDateString('pt-BR') : '—'; }
function initials(user) {
  const base = (user.full_name || user.username).trim();
  const parts = base.split(/\s+/);
  return ((parts[0]?.[0] || '') + (parts.length > 1 ? parts[parts.length - 1][0] : (parts[0]?.[1] || ''))).toUpperCase();
}

function renderQueueFilter() {
  const select = $('userQueueFilter');
  const current = select.value;
  select.innerHTML = '<option value="">Todas as filas</option><option value="__none">Sem fila</option>'
    + state.adminQueues.map((q) => `<option value="${escapeHtml(q.id)}">Fila: ${escapeHtml(q.name)}</option>`).join('');
  select.value = [...select.options].some((o) => o.value === current) ? current : '';
}
$('userQueueFilter').addEventListener('change', renderUsersTable);
function renderUsersTable() {
  const term = $('userSearch').value.trim().toLowerCase();
  const filter = state.userFilter;
  const queueFilter = $('userQueueFilter').value;
  const rows = state.adminUsers.filter((u) => {
    if (queueFilter === '__none' && u.queues.length) return false;
    if (queueFilter && queueFilter !== '__none' && !u.queues.some((q) => q.id === queueFilter)) return false;
    if (term && !`${u.username} ${u.full_name} ${u.profile_name}`.toLowerCase().includes(term)) return false;
    if (filter === 'online') return u.online;
    if (filter === 'offline') return u.active && !u.online;
    if (filter === 'inactive') return !u.active;
    if (filter === 'tecnico' || filter === 'admin') return u.role === filter;
    return true;
  });
  if (!rows.length) {
    $('usersTableBody').innerHTML = '<tr><td colspan="7" class="users-empty">Nenhum usuário encontrado com esse filtro.</td></tr>';
    return;
  }
  $('usersTableBody').innerHTML = rows.map((u) => {
    const status = !u.active
      ? '<span class="presence presence-off-account"><i></i>Desativado</span>'
      : u.online
        ? '<span class="presence presence-on"><i></i>Online</span>'
        : `<span class="presence presence-off"><i></i>Offline</span><small>${escapeHtml(fmtRelative(u.last_seen_at))}</small>`;
    const queues = u.queues.length
      ? u.queues.map((q) => `<span class="queue-chip">${escapeHtml(q.name)}</span>`).join('')
      : '<span class="muted">Nenhuma fila</span>';
    return `<tr class="${u.active ? '' : 'row-inactive'}">
      <td class="status-cell">${status}</td>
      <td><div class="user-cell"><span class="user-avatar small">${escapeHtml(initials(u))}</span><div><b>${escapeHtml(u.full_name || u.username)}${u.is_me ? ' <span class="me-tag">você</span>' : ''}</b><small>@${escapeHtml(u.username)}</small></div></div></td>
      <td><span class="role-tag ${u.role === 'admin' ? 'role-admin' : ''}" title="${u.role === 'admin' ? 'Acesso de administrador' : 'Acesso de técnico'}">${escapeHtml(u.profile_name)}</span></td>
      <td><div class="queue-chips">${queues}</div></td>
      <td class="num">${u.attendance_count}</td>
      <td>${fmtDate(u.created_at)}</td>
      <td class="actions"><button type="button" class="btn btn-quiet btn-mini" data-edit-user="${escapeHtml(u.id)}">Editar</button></td>
    </tr>`;
  }).join('');
}
$('usersTableBody').addEventListener('click', (event) => {
  const btn = event.target.closest('[data-edit-user]');
  if (btn) openUserModal(btn.dataset.editUser);
});
$('userSearch').addEventListener('input', renderUsersTable);
$('userFilter').addEventListener('click', (event) => {
  const chip = event.target.closest('[data-filter]');
  if (!chip) return;
  state.userFilter = chip.dataset.filter;
  document.querySelectorAll('#userFilter .filter-chip').forEach((el) => el.classList.toggle('active', el === chip));
  renderUsersTable();
});

function checkedQueues(containerId) {
  return [...$(containerId).querySelectorAll('input[type=checkbox]:checked')].map((el) => el.value);
}
function renderQueueChecks(containerId, selected = []) {
  if (!state.adminQueues.length) {
    $(containerId).innerHTML = '<span class="muted">Nenhuma fila cadastrada. Crie as filas na aba <b>Filas</b>.</span>';
    return;
  }
  $(containerId).innerHTML = state.adminQueues.map((q) => `<label class="queue-check"><input type="checkbox" value="${escapeHtml(q.id)}" ${selected.includes(q.id) ? 'checked' : ''}/> ${escapeHtml(q.name)}</label>`).join('');
}

// Novo usuário
function toggleNewUser(show) {
  $('userForm').classList.toggle('hidden', !show);
  $('newUserToggle').classList.toggle('hidden', show);
  if (show) { renderQueueChecks('newQueues'); renderProfileOptions('newProfile', 'tecnico'); $('newProfileCreate').classList.add('hidden'); $('userFormMessage').textContent = ''; $('newUsername').focus(); }
}
$('newUserToggle').addEventListener('click', () => toggleNewUser(true));
$('newUserCancel').addEventListener('click', () => { $('userForm').reset(); toggleNewUser(false); });
$('userForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  $('userFormMessage').textContent = 'Criando…';
  try {
    const result = await api('/api/admin/users/create', {
      method: 'POST', body: {
        username: $('newUsername').value, full_name: $('newFullName').value, password: $('newPassword').value,
        profile_id: $('newProfile').value, queue_ids: checkedQueues('newQueues'),
      },
    });
    $('userForm').reset();
    toggleNewUser(false);
    await loadAdminData();
    toast(`Usuário ${result.username} criado.`, 'success');
  } catch (error) { $('userFormMessage').textContent = error.message; toast(error.message, 'error'); }
});

// Edição de usuário
function openUserModal(userId) {
  const user = state.adminUsers.find((u) => u.id === userId);
  if (!user) return;
  state.editingUserId = userId;
  $('userModalTitle').textContent = `Editar ${user.full_name || user.username}`;
  $('userModalInfo').textContent = `@${user.username}`;
  $('editFullName').value = user.full_name || '';
  renderProfileOptions('editProfile', user.profile_id || user.role, user.is_me);
  $('editProfileCreate').classList.add('hidden');
  $('editPassword').value = '';
  $('editActive').checked = user.active;
  $('editActiveLabel').textContent = user.active ? 'Ativa' : 'Desativada';
  // A própria conta não pode perder o perfil de admin nem ser desativada.
  $('editActive').disabled = user.is_me;
  renderQueueChecks('editQueues', user.queues.map((q) => q.id));
  $('userEditError').classList.add('hidden');
  $('userModal').classList.remove('hidden');
  $('editFullName').focus();
}
function closeUserModal() {
  $('userModal').classList.add('hidden');
  state.editingUserId = null;
}
$('editActive').addEventListener('change', () => { $('editActiveLabel').textContent = $('editActive').checked ? 'Ativa' : 'Desativada'; });
$('userModalClose').addEventListener('click', closeUserModal);
$('userModalCancel').addEventListener('click', closeUserModal);
$('userModal').addEventListener('click', (event) => { if (event.target === $('userModal')) closeUserModal(); });
document.addEventListener('keydown', (event) => { if (event.key === 'Escape' && !$('userModal').classList.contains('hidden')) closeUserModal(); });
$('userEditForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  const user = state.adminUsers.find((u) => u.id === state.editingUserId);
  if (!user) return;
  const body = { full_name: $('editFullName').value, queue_ids: checkedQueues('editQueues') };
  body.profile_id = $('editProfile').value;
  if (!user.is_me) body.active = $('editActive').checked;
  if ($('editPassword').value) body.password = $('editPassword').value;
  if (body.active === false && user.active && !confirm(`Desativar ${user.full_name || user.username}? A pessoa será desconectada e não conseguirá entrar até ser reativada.`)) return;
  $('userEditSave').disabled = true;
  try {
    await api(`/api/admin/users/${encodeURIComponent(user.id)}`, { method: 'PATCH', body });
    closeUserModal();
    await loadAdminData();
    toast('Usuário atualizado.', 'success');
  } catch (error) {
    $('userEditError').textContent = error.message;
    $('userEditError').classList.remove('hidden');
  } finally { $('userEditSave').disabled = false; }
});

// Filas
function renderQueues() {
  if (!state.adminQueues.length) {
    $('queuesList').innerHTML = '<div class="knowledge-empty">Nenhuma fila cadastrada ainda.</div>';
    return;
  }
  $('queuesList').innerHTML = state.adminQueues.map((q) => {
    const members = state.adminUsers.filter((u) => u.queues.some((x) => x.id === q.id));
    const names = members.map((u) => `<span class="queue-member ${u.online ? 'is-online' : ''}"><i></i>${escapeHtml(u.full_name || u.username)}</span>`).join('');
    return `<div class="queue-row"><div class="queue-row-head"><b>${escapeHtml(q.name)}</b><span class="source-count">${q.member_count} participante${q.member_count === 1 ? '' : 's'}</span><span class="queue-actions"><button type="button" class="btn btn-quiet btn-mini" data-show-queue="${escapeHtml(q.id)}">Ver usuários</button><button type="button" class="btn btn-quiet btn-mini" data-rename-queue="${escapeHtml(q.id)}">Renomear</button><button type="button" class="btn btn-quiet btn-mini btn-danger-quiet" data-delete-queue="${escapeHtml(q.id)}">Excluir</button></span></div><div class="queue-members">${names || '<span class="muted">Ninguém nesta fila. Edite um usuário para incluí-lo.</span>'}</div></div>`;
  }).join('');
}
$('queuesList').addEventListener('click', async (event) => {
  const showBtn = event.target.closest('[data-show-queue]');
  if (showBtn) {
    $('userQueueFilter').value = showBtn.dataset.showQueue;
    setAdminTab('users');
    renderUsersTable();
    return;
  }
  const renameBtn = event.target.closest('[data-rename-queue]');
  const deleteBtn = event.target.closest('[data-delete-queue]');
  const id = renameBtn?.dataset.renameQueue || deleteBtn?.dataset.deleteQueue;
  const queue = state.adminQueues.find((q) => q.id === id);
  if (!queue) return;
  try {
    if (renameBtn) {
      const name = prompt('Novo nome da fila:', queue.name);
      if (!name || name.trim() === queue.name) return;
      await api(`/api/admin/queues/${encodeURIComponent(id)}`, { method: 'PUT', body: { name } });
      toast('Fila renomeada.', 'success');
    } else {
      const warn = queue.member_count ? ` ${queue.member_count} usuário(s) deixarão de participar dela.` : '';
      if (!confirm(`Excluir a fila "${queue.name}"?${warn}`)) return;
      await api(`/api/admin/queues/${encodeURIComponent(id)}`, { method: 'DELETE' });
      toast('Fila excluída.', 'success');
    }
    await loadAdminData();
  } catch (error) { toast(error.message, 'error'); }
});
$('queueForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  $('queueMessage').textContent = '';
  try {
    const result = await api('/api/admin/queues', { method: 'POST', body: { name: $('queueName').value } });
    $('queueName').value = '';
    await loadAdminData();
    toast(`Fila ${result.name} criada.`, 'success');
  } catch (error) { $('queueMessage').textContent = error.message; toast(error.message, 'error'); }
});

// ---- Base de procedimentos por módulo ----
const KB_MODULE_ICONS = { 14: '🛠', 13: '👥', 2: '🧾', 1: '📊', 23: '🌐', 28: '🗂', 29: '💬', 0: '📁' };
const kbState = { moduleId: null, moduleName: '', page: 1, q: '', modules: [], timer: null };
function fmtCount(n) { return Number(n || 0).toLocaleString('pt-BR'); }
function articleCardHtml(item) {
  const url = safeHttpUrl(item.url);
  const code = item.code ? `<span class="article-code">#${escapeHtml(item.code)}</span>` : '';
  const module = item.module ? `<span class="module-tag">${escapeHtml(item.module)}</span>` : `<span class="article-source">${escapeHtml(item.source_name || '')}</span>`;
  return `<article class="article-card"><div class="article-card-head"><b>${code}${escapeHtml(item.title)}</b>${module}</div>${url ? `<a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">Abrir na Central ↗</a>` : '<span class="article-source">Sem link cadastrado</span>'}</article>`;
}
async function loadKnowledgePage() {
  try {
    const data = await api('/api/knowledge/modules');
    kbState.modules = data.items;
    $('kbTotal').textContent = `${fmtCount(data.total)} artigo${data.total === 1 ? '' : 's'}`;
    $('kbModules').innerHTML = data.items.length ? data.items.map((m) => `<button type="button" class="kb-module-card" data-kb-module="${m.module_id}"><span class="kb-module-icon">${KB_MODULE_ICONS[m.module_id] || '📘'}</span><span class="kb-module-text"><small>${m.module_id ? 'MÓDULO' : 'SEM CLASSIFICAÇÃO'}</small><b>${m.module_id ? `Módulo ${escapeHtml(m.module)}` : escapeHtml(m.module)}</b><span>${fmtCount(m.count)} artigo${m.count === 1 ? '' : 's'}</span></span><span class="kb-module-arrow">›</span></button>`).join('') : '<div class="knowledge-empty">Ainda não existem artigos na base. Um administrador pode importar módulos da Central pelo Painel do Administrador › Base de procedimentos.</div>';
    if (kbState.moduleId !== null || kbState.q) await loadKbArticles(); else showKbModules();
  } catch (error) { $('kbModules').innerHTML = `<div class="knowledge-empty">${escapeHtml(error.message)}</div>`; }
}
function showKbModules() {
  kbState.moduleId = null; kbState.q = ''; kbState.page = 1;
  $('kbSearch').value = '';
  $('kbSearch').placeholder = 'Pesquisar artigos em todos os módulos…';
  $('kbModules').classList.remove('hidden');
  $('kbModuleView').classList.add('hidden');
}
async function loadKbArticles() {
  $('kbModules').classList.add('hidden');
  $('kbModuleView').classList.remove('hidden');
  const inModule = kbState.moduleId !== null;
  $('kbModuleTitle').textContent = inModule ? (kbState.moduleId ? `Módulo ${kbState.moduleName}` : kbState.moduleName) : 'Resultados em todos os módulos';
  $('kbSearch').placeholder = inModule ? `Pesquisar em ${kbState.moduleId ? `Módulo ${kbState.moduleName}` : kbState.moduleName}…` : 'Pesquisar artigos em todos os módulos…';
  const params = new URLSearchParams({ page: String(kbState.page) });
  if (inModule) params.set('module_id', String(kbState.moduleId));
  if (kbState.q) params.set('q', kbState.q);
  $('knowledgePageList').innerHTML = '<div class="loading-line">Carregando artigos…</div>';
  try {
    const data = await api(`/api/knowledge?${params}`);
    const pages = Math.max(1, Math.ceil(data.total / data.per_page));
    $('kbModuleCount').textContent = `${fmtCount(data.total)} artigo${data.total === 1 ? '' : 's'}${kbState.q ? ' encontrados' : ''}`;
    $('knowledgePageList').innerHTML = data.items.length ? data.items.map(articleCardHtml).join('') : `<div class="knowledge-empty">${kbState.q ? 'Nenhum artigo encontrado para essa pesquisa.' : 'Nenhum artigo neste módulo.'}</div>`;
    $('kbPager').classList.toggle('hidden', pages <= 1);
    $('kbPageInfo').textContent = `Página ${kbState.page} de ${pages}`;
    $('kbPrev').disabled = kbState.page <= 1;
    $('kbNext').disabled = kbState.page >= pages;
  } catch (error) { $('knowledgePageList').innerHTML = `<div class="knowledge-empty">${escapeHtml(error.message)}</div>`; }
}
$('kbModules').addEventListener('click', (event) => {
  const card = event.target.closest('[data-kb-module]');
  if (!card) return;
  const id = Number(card.dataset.kbModule);
  const mod = kbState.modules.find((m) => m.module_id === id);
  Object.assign(kbState, { moduleId: id, moduleName: mod ? mod.module : '', page: 1, q: '' });
  $('kbSearch').value = '';
  loadKbArticles();
});
$('kbBack').addEventListener('click', () => { showKbModules(); });
$('kbPrev').addEventListener('click', () => { if (kbState.page > 1) { kbState.page -= 1; loadKbArticles(); } });
$('kbNext').addEventListener('click', () => { kbState.page += 1; loadKbArticles(); });
$('kbSearch').addEventListener('input', () => {
  clearTimeout(kbState.timer);
  kbState.timer = setTimeout(() => {
    kbState.q = $('kbSearch').value.trim();
    kbState.page = 1;
    if (!kbState.q && kbState.moduleId === null) { showKbModules(); return; }
    loadKbArticles();
  }, 350);
});

// ---- Painel do admin: importar módulos da Central ----
const centralModState = { items: [], running: null, timer: null };
function centralModuleRowHtml(m) {
  const running = centralModState.running === m.module_id;
  const pct = m.total ? Math.min(100, Math.round((m.imported / m.total) * 100)) : 0;
  let status = m.local_count ? `${fmtCount(m.local_count)} artigos na base` : 'Ainda não importado';
  if (m.finished_at && m.status === 'done') status += ` · atualizado em ${new Date(m.finished_at).toLocaleString('pt-BR', { dateStyle: 'short', timeStyle: 'short' })}`;
  const progress = running ? `<div class="central-progress"><i style="width:${pct}%"></i></div><small class="central-progress-text">Importando… ${fmtCount(m.imported)} de ${m.total ? fmtCount(m.total) : '?'} artigos</small>` : '';
  const error = !running && m.status === 'error' && m.error ? `<small class="central-module-error">${escapeHtml(m.error)}</small>` : '';
  const label = m.local_count ? 'Atualizar' : 'Importar';
  const remove = m.local_count && !running ? `<button type="button" class="btn btn-quiet btn-mini btn-danger-quiet" data-central-remove="${m.module_id}">Remover</button>` : '';
  return `<div class="central-module-row ${running ? 'is-running' : ''}"><span class="kb-module-icon">${KB_MODULE_ICONS[m.module_id] || '📘'}</span><div class="central-module-info"><b>Módulo ${escapeHtml(m.module)}</b><small>${status}</small>${progress}${error}</div><div class="central-module-actions">${remove}<button type="button" class="btn ${m.local_count ? 'btn-quiet' : 'btn-secondary'} btn-mini" data-central-import="${m.module_id}" ${centralModState.running !== null ? 'disabled' : ''}>${running ? 'Importando…' : label}</button></div></div>`;
}
function renderCentralModules() {
  const shown = centralModState.items.filter((m) => m.featured || m.local_count || centralModState.running === m.module_id);
  $('centralModulesList').innerHTML = shown.map(centralModuleRowHtml).join('');
  const others = centralModState.items.filter((m) => !shown.includes(m));
  $('centralOtherModule').innerHTML = others.length ? `<option value="">Outros módulos…</option>${others.map((m) => `<option value="${m.module_id}">${escapeHtml(m.module)}</option>`).join('')}` : '<option value="">Todos os módulos já aparecem acima</option>';
  $('centralOtherImport').disabled = centralModState.running !== null || !others.length;
  const current = centralModState.items.find((m) => m.module_id === centralModState.running);
  $('centralModulesRunning').textContent = current ? `Importando Módulo ${current.module}…` : '';
}
async function loadCentralModules() {
  clearTimeout(centralModState.timer);
  try {
    const wasRunning = centralModState.running;
    const data = await api('/api/admin/central/modules');
    centralModState.items = data.items;
    centralModState.running = data.running;
    renderCentralModules();
    if (wasRunning !== null && data.running === null) {
      const done = data.items.find((m) => m.module_id === wasRunning);
      if (done?.status === 'done') toast(`Módulo ${done.module} importado: ${fmtCount(done.imported)} artigos.`, 'success');
      else if (done?.status === 'error') toast(`Falha ao importar o módulo ${done.module}: ${done.error}`, 'error');
      loadSettings();
    }
  } catch (error) { $('centralModulesList').innerHTML = `<div class="knowledge-empty">${escapeHtml(error.message)}</div>`; return; }
  const visible = !$('adminView').classList.contains('hidden') && state.adminTab === 'knowledge';
  if (centralModState.running !== null && visible) centralModState.timer = setTimeout(loadCentralModules, 2000);
}
async function startCentralImport(moduleId) {
  const mod = centralModState.items.find((m) => m.module_id === moduleId);
  if (!mod) return;
  try {
    await api(`/api/admin/central/modules/${moduleId}/import`, { method: 'POST' });
    toast(`Importação do Módulo ${mod.module} iniciada. Pode continuar usando o site.`, 'success');
  } catch (error) { toast(error.message, 'error'); }
  await loadCentralModules();
}
$('centralModulesList').addEventListener('click', async (event) => {
  const imp = event.target.closest('[data-central-import]');
  if (imp) { startCentralImport(Number(imp.dataset.centralImport)); return; }
  const rem = event.target.closest('[data-central-remove]');
  if (!rem) return;
  const mod = centralModState.items.find((m) => m.module_id === Number(rem.dataset.centralRemove));
  if (!mod || !confirm(`Remover os ${fmtCount(mod.local_count)} artigos do Módulo ${mod.module} da base local? Eles podem ser importados de novo depois.`)) return;
  try {
    const result = await api(`/api/admin/central/modules/${mod.module_id}/docs`, { method: 'DELETE' });
    toast(`${fmtCount(result.deleted)} artigos removidos.`, 'success');
  } catch (error) { toast(error.message, 'error'); }
  await loadCentralModules();
  loadSettings();
});
$('centralOtherImport').addEventListener('click', () => {
  const id = Number($('centralOtherModule').value);
  if (id) startCentralImport(id);
});

Object.keys(AUDIO_SOURCES).forEach((source) => { audioPlayers[source] = createAudioPlayer(source); });

async function boot() {
  try {
    const data = await api('/api/me');
    state.user = data.user;
    showApp();
  } catch (_) { showLogin(); }
}
boot();
