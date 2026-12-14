// Presença: avisa o servidor que este usuário está usando o site.

// ============================================================
// Presença: avisa o servidor que este usuário está usando o site.
// Só avisa enquanto a pessoa mexe no site (últimos 10 minutos) ou há uma
// gravação em andamento: uma aba esquecida aberta deixa de avisar, e o
// servidor no Railway pode "dormir" quando ninguém usa (economia).
// ============================================================
const PRESENCE_EVERY_MS = 25000;
const PRESENCE_IDLE_MS = 10 * 60 * 1000;
const presence = {
  tabId: (crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(36).slice(2)}`).replace(/[^A-Za-z0-9_-]/g, ''),
  timer: null,
  lastActivity: Date.now(),
  idle: false,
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
function presenceActive() {
  const recording = Boolean(state.displayStream || state.stopping);
  // Admin olhando o painel conta como uso (o painel se atualiza sozinho).
  const watchingAdmin = typeof adminWatching === 'function' && adminWatching();
  return recording || watchingAdmin || Date.now() - presence.lastActivity < PRESENCE_IDLE_MS;
}
function presenceTick() {
  if (presenceActive()) {
    presence.idle = false;
    sendPresence(true);
  } else if (!presence.idle) {
    // Parou de usar: avisa uma vez que saiu e fica em silêncio.
    presence.idle = true;
    sendPresence(false);
  }
}
function markPresenceActivity() {
  presence.lastActivity = Date.now();
  // Voltou depois de um tempo parado: avisa na hora (acorda o servidor).
  if (presence.idle && presence.timer) { presence.idle = false; sendPresence(true); }
}
function startPresence() {
  stopPresence();
  presence.lastActivity = Date.now();
  presence.idle = false;
  sendPresence(true);
  presence.timer = setInterval(presenceTick, PRESENCE_EVERY_MS);
}
function stopPresence() {
  if (presence.timer) clearInterval(presence.timer);
  presence.timer = null;
}
['pointerdown', 'keydown', 'wheel', 'touchstart'].forEach((type) => document.addEventListener(type, markPresenceActivity, { passive: true, capture: true }));
let presenceMoveAt = 0;
document.addEventListener('pointermove', () => {
  const now = Date.now();
  if (now - presenceMoveAt > 5000) { presenceMoveAt = now; markPresenceActivity(); }
}, { passive: true });
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') markPresenceActivity(); });
window.addEventListener('pagehide', () => { if (presence.timer) sendPresence(false); });
window.addEventListener('pageshow', (event) => { if (event.persisted && presence.timer) markPresenceActivity(); });
function setNavOnline(count) { $('navOnlineCount').textContent = count; }
