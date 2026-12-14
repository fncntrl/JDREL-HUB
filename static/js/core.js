// Base do site: estado global, chamadas à API, avisos, navegação entre telas e formatação.

const $ = (id) => document.getElementById(id);
const state = {
  user: null, view: 'support', attendanceId: null, startedAt: 0, timer: null,
  displayStream: null, micStream: null, chunkers: [], videoRecorder: null, maxVideoMb: 500,
  capturedFrames: [], lastFramePixels: null, lastFrameSecond: 0,
  frameTimer: null, stopping: false, generating: null, transcripts: [], analysis: null, articles: [],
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
    // 422 traz uma lista de erros de validação: mostra as mensagens, não "[object Object]".
    const detail = Array.isArray(data?.detail)
      ? `Dados inválidos: ${data.detail.map((item) => item?.msg || '').filter(Boolean).join('; ')}`
      : data?.detail;
    throw new Error(detail || data?.message || `Erro ${response.status}`);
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
  loadAuthConfig();
}
function showApp() {
  $('loginView').classList.add('hidden');
  $('appView').classList.remove('hidden');
  const name = state.user.full_name || state.user.email || state.user.username;
  $('sidebarUser').textContent = name;
  $('sidebarUser').title = state.user.email || state.user.username;
  const words = name.replace(/@.*/, '').split(/[\s._-]+/).filter(Boolean);
  $('userAvatar').textContent = (words.length > 1 ? words[0][0] + words[1][0] : name.slice(0, 2)).toUpperCase();
  $('sidebarRole').textContent = (state.user.profile_name || (state.user.role === 'admin' ? 'Administrador' : 'Técnico')).toUpperCase();
  document.querySelectorAll('.admin-only').forEach((el) => el.classList.toggle('hidden', state.user.role !== 'admin'));
  refreshStatus();
  startPresence();
  showView('support');
  // Conta nova: como usar o site e de qual fila a pessoa faz parte.
  if (state.user.needs_onboarding) openOnboarding({ firstRun: true });
}

function setViewTitle(view) {
  const titles = {
    support: ['Suporte IA Web', 'Capture tela/áudio, gere registros padronizados SGD e consulte a base de procedimentos'],
    admin: ['Painel do Administrador', 'Usuários, status online, filas, integrações e base de procedimentos'],
    knowledge: ['Base de Procedimentos', 'Histórico de toda a equipe: os atendimentos encerrados e seus registros SGD'],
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
  const sections = ['support', 'admin', 'knowledge', 'macros', 'guide'];
  sections.forEach((name) => $(name + 'View').classList.toggle('hidden', name !== view));
  setViewTitle(view);
  document.querySelectorAll('.nav-item').forEach((el) => el.classList.toggle('active', el.dataset.view === view));
  $('sidebar').classList.remove('open');
  if (view === 'admin') openAdmin(); else stopAdminRefresh();
  if (view === 'knowledge') loadProcedures();
}

async function refreshStatus() {
  try {
    const data = await api('/api/status');
    $('geminiBadge').classList.toggle('ok', data.gemini_configured);
    $('geminiBadge').innerHTML = `<i></i> GEMINI · ${data.gemini_configured ? 'ATIVO' : 'não configurado'}`;
    $('knowledgeCount').textContent = data.procedures_count || 0;
    if (data.max_video_mb) { state.maxVideoMb = data.max_video_mb; updateVideoEstimate(); }
    $('settingsKnowledgeCount').textContent = `${data.knowledge_count || 0} artigos`;
  } catch (_) { /* status visual permanece em modo não configurado */ }
}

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

function safeHttpUrl(value) {
  try { const parsed = new URL(String(value)); return ['http:', 'https:'].includes(parsed.protocol) ? parsed.href : ''; } catch (_) { return ''; }
}

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char]));
}
