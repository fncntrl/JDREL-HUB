// Presença: avisa o servidor que este usuário está com o site aberto.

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
