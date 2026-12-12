const $ = (id) => document.getElementById(id);
const state = {
  user: null, view: 'support', attendanceId: null, startedAt: 0, timer: null,
  displayStream: null, micStream: null, chunkers: [], videoRecorder: null, videoChunks: [],
  videoStopPromise: null, capturedFrames: [], lastFramePixels: null, lastFrameSecond: 0,
  frameTimer: null, stopping: false, transcripts: [], analysis: null, articles: [],
  currentAudioBlobs: { cliente: [], tecnico: [] }, audioUrls: [], frameIndex: 0,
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
  $('appView').classList.add('hidden');
  $('loginView').classList.remove('hidden');
}
function showApp() {
  $('loginView').classList.add('hidden');
  $('appView').classList.remove('hidden');
  $('sidebarUser').textContent = state.user.username;
  $('userAvatar').textContent = state.user.username.slice(0, 2).toUpperCase();
  $('sidebarRole').textContent = state.user.role === 'admin' ? 'ADMINISTRADOR' : 'TÉCNICO';
  document.querySelectorAll('.admin-only').forEach((el) => el.classList.toggle('hidden', state.user.role !== 'admin'));
  refreshStatus();
  showView('support');
}

function setViewTitle(view) {
  const titles = {
    support: ['Suporte IA Web', 'Capture tela/áudio, gere registros padronizados SGD e acompanhe seu histórico'],
    history: ['Histórico de atendimentos', 'Consulte atendimentos salvos e registros SGD anteriores'],
    settings: ['Chaves API & Conta', 'Configure integrações, base de procedimentos e usuários'],
    knowledge: ['Base de Procedimentos', 'Consulte os artigos reais importados para o mecanismo de busca'],
    macros: ['Macros da Equipe', 'Modelos padronizados para acelerar respostas do suporte'],
    guide: ['Manual & Guia', 'Orientações de uso, captura e limitações técnicas'],
  };
  $('pageTitle').textContent = titles[view][0];
  $('pageSubtitle').textContent = titles[view][1];
}
function showView(view) {
  if (view === 'settings' && state.user.role !== 'admin') {
    toast('Somente administradores podem acessar as configurações.', 'error');
    return;
  }
  state.view = view;
  const sections = ['support', 'history', 'settings', 'knowledge', 'macros', 'guide'];
  sections.forEach((name) => $(name + 'View').classList.toggle('hidden', name !== view));
  setViewTitle(view);
  document.querySelectorAll('.nav-item').forEach((el) => el.classList.toggle('active', el.dataset.view === view));
  $('sidebar').classList.remove('open');
  if (view === 'history') loadHistory();
  if (view === 'settings') loadSettings();
  if (view === 'knowledge') loadKnowledgePage();
}

async function refreshStatus() {
  try {
    const data = await api('/api/status');
    $('groqBadge').classList.toggle('ok', data.groq_configured);
    $('geminiBadge').classList.toggle('ok', data.gemini_configured);
    $('groqBadge').innerHTML = `<i></i> GROQ · ${data.groq_configured ? 'ATIVA' : 'não configurada'}`;
    $('geminiBadge').innerHTML = `<i></i> GEMINI · ${data.gemini_configured ? 'ATIVO' : 'não configurado'}`;
    $('knowledgeCount').textContent = data.knowledge_count || 0;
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

document.querySelectorAll('[data-view]').forEach((el) => el.addEventListener('click', () => showView(el.dataset.view)));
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
  let display;
  try {
    // A chamada de compartilhamento ocorre diretamente a partir do clique do usuário.
    display = await navigator.mediaDevices.getDisplayMedia({ video: { frameRate: { ideal: 10, max: 15 } }, audio: true });
  } catch (error) {
    $('startBtn').disabled = false;
    if (error.name !== 'NotAllowedError') toast(`Não foi possível iniciar o compartilhamento: ${error.message}`, 'error');
    return;
  }
  state.displayStream = display;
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
  state.videoStopPromise = null;
  state.stopping = false;
  state.transcripts = [];
  state.analysis = null;
  state.articles = [];
  state.capturedFrames = [];
  state.lastFramePixels = null;
  state.lastFrameSecond = 0;
  state.currentAudioBlobs = { cliente: [], tecnico: [] };
  state.frameIndex = 0;
  $('technicianNotes').value = '';
  $('sgdOutput').value = '';
  $('copyBtn').disabled = true; $('shortBtn').disabled = true; $('didacticBtn').disabled = true; $('validateBtn').disabled = true; $('versionsBtn').disabled = true; $('versionsPanel').classList.add('hidden');
  $('sgdState').className = 'state-pill state-idle'; $('sgdState').innerHTML = '<i></i> Não gerado';
  $('analysisResult').innerHTML = '<div class="empty-state compact"><span>◌</span><b>Atendimento sendo capturado</b><small>A transcrição aparecerá progressivamente conforme os trechos forem enviados.</small></div>';
  $('articleList').innerHTML = '<div class="knowledge-empty">Aguarde a análise para pesquisar na base importada.</div>';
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
    state.chunkers.push(createAudioChunker(new MediaStream([systemTrack]), 'cliente'));
  } else {
    setStatus('systemStatus', 'systemDot', 'INDISPONÍVEL', false);
    updatePill('clientAudioPill', 'INDISPONÍVEL', false);
    $('clientAudioInfo').textContent = 'O navegador/sistema não forneceu áudio. A captura de tela continua ativa.';
  }
  if (mic?.getAudioTracks().length) {
    setStatus('micStatus', 'micDot', 'ATIVO', true);
    updatePill('techAudioPill', 'ATIVO', true);
    $('techAudioInfo').textContent = 'Microfone do técnico capturado separadamente';
    state.chunkers.push(createAudioChunker(new MediaStream([mic.getAudioTracks()[0]]), 'tecnico'));
  } else {
    setStatus('micStatus', 'micDot', 'INDISPONÍVEL', false);
    updatePill('techAudioPill', 'INDISPONÍVEL', false);
    $('techAudioInfo').textContent = 'Microfone não autorizado ou indisponível';
  }
  setStatus('screenStatus', 'screenDot', 'ATIVA', true);
  setStatus('recordStatus', 'recordDot', 'EM ANDAMENTO', true);
  if ($('saveScreenVideo').checked) startScreenRecorder(display.getVideoTracks()[0]);

  state.timer = setInterval(() => { $('timer').textContent = fmtDuration((Date.now() - state.startedAt) / 1000); }, 1000);
  captureFrameIfRelevant();
  state.frameTimer = setInterval(captureFrameIfRelevant, 12000);
  display.getVideoTracks()[0].addEventListener('ended', () => { if (!state.stopping) stopCapture(); }, { once: true });
  toast('Atendimento iniciado. A transcrição é enviada em blocos de aproximadamente 10 segundos. Confira se a Groq está configurada.', 'success');
}

function createAudioChunker(stream, source) {
  const mimeType = chooseMime(['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4'], '');
  let running = true;
  let recorder = null;
  let timer = null;
  let part = 0;
  let processing = false;
  let resolveStopped;
  const stopped = new Promise((resolve) => { resolveStopped = resolve; });

  const begin = () => {
    if (!running) { if (!processing) resolveStopped(); return; }
    let rec;
    try { rec = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream); }
    catch (error) { toast(`Falha ao iniciar gravação de ${source}: ${error.message}`, 'error'); running = false; resolveStopped(); return; }
    recorder = rec;
    const blobs = [];
    const segmentOffset = (Date.now() - state.startedAt) / 1000;
    rec.ondataavailable = (event) => { if (event.data?.size) blobs.push(event.data); };
    rec.onstop = async () => {
      clearTimeout(timer);
      recorder = null;
      processing = true;
      try {
        const blob = new Blob(blobs, { type: rec.mimeType || 'audio/webm' });
        if (blob.size > 500) {
          state.currentAudioBlobs[source] = [blob]; // conserva somente o último trecho na memória do navegador
          await uploadAudioChunk(blob, source, segmentOffset, part++);
        }
      } catch (error) {
        toast(`Falha ao processar áudio ${source}: ${error.message}`, 'error');
      } finally {
        processing = false;
        if (running) begin(); else resolveStopped();
      }
    };
    rec.start();
    // Envia blocos menores para a transcrição aparecer mais cedo durante o atendimento.
    timer = setTimeout(() => { if (rec.state === 'recording') rec.stop(); }, 10000);
  };
  begin();
  return {
    stop: () => {
      running = false;
      clearTimeout(timer);
      if (recorder?.state === 'recording') recorder.stop();
      else if (!processing && !recorder) resolveStopped();
      return stopped;
    },
  };
}

async function uploadAudioChunk(blob, source, offset, part) {
  const form = new FormData();
  form.append('source', source);
  form.append('offset_seconds', String(offset));
  form.append('chunk_index', String(part));
  const extension = blob.type.includes('mp4') ? 'mp4' : blob.type.includes('ogg') ? 'ogg' : 'webm';
  form.append('audio', blob, `${source}-${part}.${extension}`);
  const result = await api(`/api/attendances/${state.attendanceId}/transcribe`, { method: 'POST', body: form });
  if (result.transcribed && result.segments?.length) {
    state.transcripts.push(...result.segments);
    state.transcripts.sort((a, b) => a.start - b.start);
    renderTranscript();
    $('transcriptionStatus').textContent = `${state.transcripts.length} falas reconhecidas`;
    $('analyzeBtn').disabled = !!state.displayStream && !state.stopping;
  } else if (result.saved) {
    $('transcriptionStatus').textContent = 'Áudio salvo, mas sem transcrição: configure a chave da Groq em Chaves API & Conta.';
  }
  if (result.message && !result.transcribed) toast(result.message, '');
}

function startScreenRecorder(videoTrack) {
  if (!videoTrack || !window.MediaRecorder) return;
  const mimeType = chooseMime(['video/webm;codecs=vp8', 'video/webm'], '');
  try {
    state.videoChunks = [];
    const stream = new MediaStream([videoTrack]);
    state.videoRecorder = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream);
    state.videoStopPromise = new Promise((resolve) => {
      state.videoRecorder.ondataavailable = (event) => { if (event.data?.size) state.videoChunks.push(event.data); };
      state.videoRecorder.onstop = async () => {
        try {
          const blob = new Blob(state.videoChunks, { type: state.videoRecorder.mimeType || 'video/webm' });
          if (blob.size) {
            const form = new FormData(); form.append('file', blob, 'captura-tela.webm');
            const result = await api(`/api/attendances/${state.attendanceId}/files/screen_recording`, { method: 'POST', body: form });
            toast(`Gravação de tela salva (${(result.bytes / 1024 / 1024).toFixed(1)} MB).`, 'success');
          }
        } catch (error) { toast(`Não foi possível salvar o vídeo: ${error.message}`, 'error'); }
        resolve();
      };
    });
    state.videoRecorder.start();
  } catch (error) {
    toast(`A gravação de vídeo não pôde iniciar: ${error.message}`, 'error');
  }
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
  if (!state.transcripts.length) {
    container.innerHTML = '<div class="empty-state"><span>✎</span><b>A transcrição aparecerá aqui</b><small>As falas do cliente e do técnico serão identificadas pela origem do áudio.</small></div>';
    return;
  }
  container.innerHTML = state.transcripts.map((item) => {
    const client = item.source === 'cliente';
    const source = client ? 'CLIENTE · ÁUDIO DO SISTEMA' : 'TÉCNICO · MICROFONE';
    return `<div class="transcript-line"><span class="transcript-time">${fmtTranscriptTime(item.start)}</span><div class="transcript-content"><span class="speaker ${client ? 'client' : 'tech'}">${source}</span><div class="transcript-text">${escapeHtml(item.text || '')}</div></div></div>`;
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
  clearInterval(state.timer); clearInterval(state.frameTimer);
  $('timer').textContent = fmtDuration((Date.now() - state.startedAt) / 1000);
  try {
    await Promise.all(state.chunkers.map((chunker) => chunker.stop()));
    state.chunkers = [];
    if (state.videoRecorder && state.videoRecorder.state === 'recording') state.videoRecorder.stop();
    if (state.videoStopPromise) await state.videoStopPromise;
    await saveCapturedFrames();
    await api(`/api/attendances/${state.attendanceId}/finish`, { method: 'POST' });
  } catch (error) { toast(`Ocorreu um erro ao finalizar: ${error.message}`, 'error'); }

  // Prévia local dos trechos, sem combinar as fontes originais.
  ['cliente', 'tecnico'].forEach((source) => {
    const blobs = state.currentAudioBlobs[source];
    const audio = source === 'cliente' ? $('clientAudioPreview') : $('techAudioPreview');
    if (blobs.length) {
      const url = URL.createObjectURL(blobs[blobs.length - 1]);
      state.audioUrls.push(url); audio.src = url; audio.classList.remove('hidden');
      if (source === 'cliente') $('clientAudioInfo').textContent = 'Prévia do último trecho; arquivos originais separados foram salvos no servidor';
      else $('techAudioInfo').textContent = 'Prévia do último trecho; arquivos originais separados foram salvos no servidor';
    }
  });
  state.displayStream?.getTracks().forEach((track) => track.stop());
  state.micStream?.getTracks().forEach((track) => track.stop());
  state.displayStream = null; state.micStream = null;
  $('screenVideo').srcObject = null;
  $('screenVideo').classList.add('hidden');
  $('screenPreview').querySelector('.preview-placeholder')?.classList.remove('hidden');
  $('screenSourceLabel').textContent = 'Captura encerrada';
  setStatus('systemStatus', 'systemDot', 'ENCERRADO', false);
  setStatus('micStatus', 'micDot', 'ENCERRADO', false);
  setStatus('screenStatus', 'screenDot', 'INATIVA', false);
  setStatus('recordStatus', 'recordDot', 'SALVA / ENCERRADA', false);
  $('captureState').className = 'state-pill state-idle';
  $('captureState').innerHTML = '<i></i> Atendimento encerrado';
  $('aiState').className = 'state-pill state-warn';
  $('aiState').innerHTML = '<i></i> Aguardando análise';
  $('startBtn').disabled = false;
  $('stopBtn').disabled = true;
  $('analyzeBtn').disabled = !state.transcripts.length && !$('technicianNotes').value.trim();
  $('transcriptionStatus').textContent = state.transcripts.length ? `${state.transcripts.length} falas transcritas` : 'Sem transcrição automática · verifique a chave Groq e os erros exibidos';
  toast('Atendimento encerrado e arquivos enviados. Revise a transcrição e analise para gerar o SGD.', 'success');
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
  $('analyzeBtn').disabled = !!state.displayStream && !state.stopping || (!state.attendanceId && !state.transcripts.length);
});

$('analyzeBtn').addEventListener('click', async () => {
  if (!state.attendanceId) { toast('Inicie um atendimento antes de analisar.', 'error'); return; }
  $('analyzeBtn').disabled = true;
  $('aiState').className = 'state-pill state-warn';
  $('aiState').innerHTML = '<i></i> Analisando';
  $('analysisResult').innerHTML = '<div class="empty-state compact"><span>◌</span><b>Gemini analisando o atendimento…</b><small>Cruzando transcrição, notas e quadros de tela capturados.</small></div>';
  try {
    const result = await api(`/api/attendances/${state.attendanceId}/analyze`, { method: 'POST', body: { notes: $('technicianNotes').value } });
    state.analysis = result.analysis;
    state.articles = result.articles || [];
    renderAnalysis(state.analysis);
    renderArticles(state.articles);
    $('aiState').className = 'state-pill state-live';
    $('aiState').innerHTML = '<i></i> Análise concluída';
    $('sgdState').className = 'state-pill state-warn';
    $('sgdState').innerHTML = '<i></i> Pronto para gerar';
    $('generateBtn').disabled = false;
    $('validateBtn').disabled = true;
    toast(`Análise concluída. ${result.frames_used} quadro(s) visual(is) utilizado(s).`, 'success');
  } catch (error) {
    $('analysisResult').innerHTML = `<div class="empty-state compact"><b>Não foi possível concluir a análise</b><small>${escapeHtml(error.message)}</small></div>`;
    $('aiState').className = 'state-pill state-warn';
    $('aiState').innerHTML = '<i></i> Verifique integração';
    toast(error.message, 'error');
  } finally { $('analyzeBtn').disabled = false; }
});

function renderAnalysis(data) {
  const sections = [
    ['Problema identificado', data.problema], ['Módulo / funcionalidade', data.modulo],
    ['Mensagens de erro', data.mensagens_erro], ['Evidências visuais', data.evidencias_visuais],
    ['Verificações e ações observadas', data.verificacoes_e_acoes_observadas],
    ['Orientações faladas', data.orientacoes_faladas], ['Resultado', data.resultado],
    ['Pendências', data.pendencias], ['Procedimentos recomendados', data.procedimentos_recomendados],
    ['Observações de confiança', data.observacoes_de_confianca],
  ];
  $('analysisResult').innerHTML = `<div class="analysis-block">${sections.filter(([, value]) => value !== undefined && value !== null && value !== '' && !(Array.isArray(value) && !value.length)).map(([title, value]) => `<div class="analysis-field"><b>${escapeHtml(title)}</b>${Array.isArray(value) ? `<ul>${value.map((item) => `<li>${escapeHtml(typeof item === 'string' ? item : JSON.stringify(item))}</li>`).join('')}</ul>` : `<p>${escapeHtml(typeof value === 'string' ? value : JSON.stringify(value))}</p>`}</div>`).join('')}</div>`;
}

function renderArticles(articles) {
  $('articleCount').textContent = `${articles.length} encontrados`;
  $('knowledgeSourceText').textContent = articles.length ? 'Resultados da base local importada' : 'Nenhum artigo correspondente encontrado na base importada';
  if (!articles.length) {
    $('articleList').innerHTML = '<div class="knowledge-empty">Nenhum artigo correspondente foi encontrado na base importada. A Central oficial não está conectada nesta versão. Nenhum procedimento foi inventado.</div>';
    return;
  }
  $('articleList').innerHTML = articles.map((item) => `<article class="article-card"><div class="article-card-head"><b>${escapeHtml(item.title)}</b><span class="relevance">Relevância ${Math.round((item.relevance || 0) * 100)}%</span></div><p>${escapeHtml(item.description || '')}</p>${item.match_reason ? `<p class="article-source">Correspondência: ${escapeHtml(item.match_reason)}</p>` : ''}<div class="article-card-head"><span class="article-source">Fonte: ${escapeHtml(item.source || 'Base importada')}</span>${safeHttpUrl(item.url) ? `<a href="${escapeHtml(safeHttpUrl(item.url))}" target="_blank" rel="noopener noreferrer">Abrir artigo ↗</a>` : '<span class="article-source">Sem link original</span>'}</div></article>`).join('');
}

async function generateRegister(mode = 'normal') {
  if (!state.attendanceId) return;
  $('generateBtn').disabled = true;
  $('shortBtn').disabled = true; $('didacticBtn').disabled = true;
  $('sgdState').className = 'state-pill state-warn';
  $('sgdState').innerHTML = '<i></i> Gerando';
  $('sgdOutput').value = 'Gerando registro SGD…';
  try {
    const result = await api(`/api/attendances/${state.attendanceId}/generate`, { method: 'POST', body: { mode, notes: $('technicianNotes').value } });
    $('sgdOutput').value = result.registro || '';
    $('sgdState').className = 'state-pill state-live';
    $('sgdState').innerHTML = '<i></i> Registro gerado';
    $('copyBtn').disabled = !result.registro;
    $('shortBtn').disabled = false; $('didacticBtn').disabled = false;
    $('validateBtn').disabled = !result.registro;
    $('versionsBtn').disabled = false;
    await loadVersions(false);
    toast('Registro SGD gerado. Revise antes de copiar.', 'success');
  } catch (error) {
    $('sgdOutput').value = '';
    $('sgdState').className = 'state-pill state-warn';
    $('sgdState').innerHTML = '<i></i> Falha na geração';
    toast(error.message, 'error');
  } finally { $('generateBtn').disabled = false; }
}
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

async function loadHistory() {
  $('historyTable').innerHTML = '<div class="loading-line">Carregando histórico…</div>';
  try {
    const data = await api('/api/attendances');
    if (!data.items.length) { $('historyTable').innerHTML = '<div class="loading-line">Nenhum atendimento salvo ainda.</div>'; return; }
    $('historyTable').innerHTML = `<div class="history-row history-head"><span>INÍCIO</span><span>RESPONSÁVEL</span><span>DURAÇÃO</span><span>STATUS</span><span>AÇÃO</span></div>${data.items.map((item) => `<div class="history-row"><b>${new Date(item.started_at).toLocaleString('pt-BR')}</b><span>${escapeHtml(item.username || state.user.username)}</span><span>${fmtDuration(item.duration_seconds || 0)}</span><span>${item.status === 'finalizado' ? 'Finalizado' : 'Em andamento'}</span><button class="history-open" data-open-attendance="${item.id}">Abrir registro</button></div>`).join('')}`;
    document.querySelectorAll('[data-open-attendance]').forEach((btn) => btn.addEventListener('click', () => openAttendance(btn.dataset.openAttendance)));
  } catch (error) { $('historyTable').innerHTML = `<div class="loading-line">${escapeHtml(error.message)}</div>`; }
}
$('refreshHistory').addEventListener('click', loadHistory);
async function openAttendance(id) {
  try {
    const data = await api(`/api/attendances/${id}`);
    state.attendanceId = data.id;
    state.transcripts = data.transcript || [];
    state.analysis = data.analysis || {};
    state.articles = data.articles || [];
    $('technicianNotes').value = data.notes || '';
    $('sgdOutput').value = data.sgd_text || '';
    renderTranscript();
    if (Object.keys(state.analysis).length) renderAnalysis(state.analysis);
    else $('analysisResult').innerHTML = '<div class="knowledge-empty">Sem análise salva.</div>';
    renderArticles(state.articles);
    $('generateBtn').disabled = !Object.keys(state.analysis).length;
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
    $('screenSourceLabel').textContent = 'Atendimento salvo · gravações ficam no armazenamento privado do servidor';
    showView('support');
  } catch (error) { toast(error.message, 'error'); }
}

async function loadSettings() {
  try {
    const data = await api('/api/admin/settings');
    $('groqConfigured').textContent = data.groq_configured ? 'Chave cadastrada no backend' : 'Não configurada';
    $('geminiConfigured').textContent = data.gemini_configured ? 'Chave cadastrada no backend' : 'Não configurada';
    $('groqModel').value = data.groq_model;
    $('geminiModel').value = data.gemini_model;
    $('centralUrl').value = data.central_url;
    $('settingsKnowledgeCount').textContent = `${data.knowledge_count} artigos`;
    $('knowledgeCount').textContent = data.knowledge_count;
    await loadUsers();
  } catch (error) { toast(error.message, 'error'); }
}
$('settingsForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  $('settingsMessage').textContent = 'Salvando…';
  try {
    const data = await api('/api/admin/settings', {
      method: 'POST', body: {
        groq_api_key: $('groqKey').value,
        gemini_api_key: $('geminiKey').value,
        groq_model: $('groqModel').value,
        gemini_model: $('geminiModel').value,
        central_url: $('centralUrl').value,
      },
    });
    $('groqKey').value = ''; $('geminiKey').value = '';
    $('groqConfigured').textContent = data.groq_configured ? 'Chave cadastrada no backend' : 'Não configurada';
    $('geminiConfigured').textContent = data.gemini_configured ? 'Chave cadastrada no backend' : 'Não configurada';
    $('settingsMessage').textContent = 'Configurações salvas.';
    await refreshStatus();
    toast('Integrações atualizadas com armazenamento protegido no backend.', 'success');
  } catch (error) { $('settingsMessage').textContent = error.message; toast(error.message, 'error'); }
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
$('userForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  try {
    const result = await api('/api/admin/users/create', { method: 'POST', body: { username: $('newUsername').value, password: $('newPassword').value, role: $('newRole').value } });
    $('newUsername').value = ''; $('newPassword').value = '';
    await loadUsers(); toast(`Usuário ${result.username} criado.`, 'success');
  } catch (error) { toast(error.message, 'error'); }
});
async function loadUsers() {
  const data = await api('/api/admin/users');
  $('usersList').innerHTML = data.items.map((user) => `<span class="user-chip">${escapeHtml(user.username)} · ${user.role === 'admin' ? 'Administrador' : 'Técnico'}</span>`).join('');
}
async function loadKnowledgePage() {
  try {
    const data = await api('/api/knowledge');
    $('knowledgePageList').innerHTML = data.items.length ? data.items.map((item) => `<article class="article-card"><div class="article-card-head"><b>${escapeHtml(item.title)}</b><span class="article-source">${escapeHtml(item.source_name)}</span></div>${safeHttpUrl(item.url) ? `<a href="${escapeHtml(safeHttpUrl(item.url))}" target="_blank" rel="noopener noreferrer">Abrir fonte ↗</a>` : '<span class="article-source">Sem link cadastrado</span>'}</article>`).join('') : '<div class="knowledge-empty">Ainda não existem artigos importados. Um administrador pode carregar um arquivo pela área de configurações.</div>';
  } catch (error) { $('knowledgePageList').innerHTML = `<div class="knowledge-empty">${escapeHtml(error.message)}</div>`; }
}

async function boot() {
  try {
    const data = await api('/api/me');
    state.user = data.user;
    showApp();
  } catch (_) { showLogin(); }
}
boot();
