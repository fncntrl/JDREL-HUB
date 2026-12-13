// Gravação da tela: miniatura, modal de vídeo e qualidade da gravação.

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
