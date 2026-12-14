// Captura do atendimento: iniciar, enviar trechos de áudio, quadros da tela, transcrição e encerrar.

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
  state.articles = []; state.centralTerms = []; state.analyzedNotes = ''; state.analysisPromise = null; state.serverAiPromise = null; state.autoSgdFresh = false;
  state.capturedFrames = [];
  state.lastFramePixels = null;
  state.lastFrameSecond = 0;
  state.fullRecorders = {};
  Object.values(audioPlayers).forEach((player) => player.reset());
  ['cliente', 'tecnico'].forEach((source) => updatePill(AUDIO_SOURCES[source].pill, 'INATIVO', false));
  state.frameIndex = 0;
  $('technicianNotes').value = '';
  $('sgdOutput').value = '';
  state.generating = null; $('sgdOutput').readOnly = false; $('sgdOutput').placeholder = SGD_PLACEHOLDER;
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

const SHORT_CAPTURE_SECONDS = 30;
async function discardShortCapture(seconds) {
  try {
    await Promise.all(state.chunkers.map((chunker) => chunker.stop()));
    await Promise.all(Object.values(state.liveTranscribers || {}).map((live) => live.stop()));
  } catch (_) { /* o atendimento vai ser apagado de qualquer forma */ }
  state.chunkers = [];
  state.liveTranscribers = {};
  try {
    await api(`/api/attendances/${state.attendanceId}/discard`, { method: 'POST' });
  } catch (error) {
    toast(`Não foi possível descartar a gravação curta (${error.message}). Ela será salva normalmente.`, 'error');
    return false;
  }
  state.attendanceId = null;
  state.transcripts = []; state.interim = {}; state.pendingAudio = 0;
  state.capturedFrames = []; state.analysis = null; state.articles = [];
  renderTranscript();
  Object.values(audioPlayers).forEach((player) => player.reset());
  ['cliente', 'tecnico'].forEach((source) => updatePill(AUDIO_SOURCES[source].pill, 'INATIVO', false));
  resetScreenThumb();
  state.displayStream?.getTracks().forEach((track) => track.stop());
  state.micStream?.getTracks().forEach((track) => track.stop());
  state.displayStream = null; state.micStream = null;
  $('screenVideo').srcObject = null;
  $('screenVideo').classList.add('hidden');
  $('screenPreview').querySelector('.preview-placeholder')?.classList.remove('hidden');
  $('screenSourceLabel').textContent = 'Aguardando compartilhamento';
  $('timer').textContent = fmtDuration(0);
  setStatus('systemStatus', 'systemDot', 'INATIVO', false);
  setStatus('micStatus', 'micDot', 'INATIVO', false);
  setStatus('screenStatus', 'screenDot', 'INATIVA', false);
  setStatus('recordStatus', 'recordDot', 'DESCARTADA', false);
  $('analysisResult').innerHTML = '<div class="empty-state compact"><span>◌</span><b>Gravação descartada</b><small>Atendimentos com menos de 30 segundos não são salvos.</small></div>';
  $('transcriptionStatus').textContent = 'Gravação curta descartada';
  $('captureState').className = 'state-pill state-idle';
  $('captureState').innerHTML = '<i></i> Gravação descartada';
  $('aiState').className = 'state-pill state-idle';
  $('aiState').innerHTML = '<i></i> Aguardando dados';
  $('startBtn').disabled = false;
  $('stopBtn').disabled = true;
  $('analyzeBtn').disabled = true;
  $('generateBtn').disabled = true;
  setVideoOptionsLocked(false);
  state.stopping = false;
  refreshStatus();
  toast(`Gravação de ${Math.round(seconds)} s descartada: atendimentos com menos de ${SHORT_CAPTURE_SECONDS} segundos não são salvos.`, '');
  return true;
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
  // Gravação curta demais (clique sem querer, teste): é descartada e não vai
  // para a Base de Procedimentos. Se o servidor recusar, encerra normalmente.
  if (captureSeconds < SHORT_CAPTURE_SECONDS && await discardShortCapture(captureSeconds)) return;
  try {
    await Promise.all(state.chunkers.map((chunker) => chunker.stop()));
    state.chunkers = [];
    // Depois dos trechos: a cobertura do ao vivo já foi informada em cada envio.
    await Promise.all(Object.values(state.liveTranscribers || {}).map((live) => live.stop()));
    state.liveTranscribers = {};
    await saveCapturedFrames();
    await api(`/api/attendances/${state.attendanceId}/finish`, { method: 'POST' });
    refreshStatus(); // o atendimento entrou na Base de Procedimentos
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
  // Encerramento concluído: libera excluir este atendimento no Histórico e
  // habilitar o Gerar ao digitar as notas.
  state.stopping = false;
  const hasContent = Boolean(state.transcripts.length || state.pendingAudio || $('technicianNotes').value.trim());
  $('analyzeBtn').disabled = !hasContent;
  $('generateBtn').disabled = !hasContent;
  $('transcriptionStatus').textContent = state.transcripts.length
    ? `${state.transcripts.length} falas transcritas${state.pendingAudio ? ` · ${state.pendingAudio} trecho(s) não transcritos (Gerar registro SGD tenta de novo)` : ''}`
    : state.pendingAudio ? `${state.pendingAudio} trecho(s) não transcritos · clique em Gerar registro SGD para tentar de novo` : 'Nenhuma fala reconhecida · confira se o áudio foi compartilhado e a chave do Gemini';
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
