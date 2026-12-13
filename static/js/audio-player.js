// Player de áudio com forma de onda (nível ao vivo durante a captura; gravação ao encerrar).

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
