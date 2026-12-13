// Inicialização: cria os players de áudio e abre o login ou o site.

Object.keys(AUDIO_SOURCES).forEach((source) => { audioPlayers[source] = createAudioPlayer(source); });

async function boot() {
  // Link de "Esqueci a senha": abre direto a tela de nova senha.
  if (loginUrl.resetToken) { showLogin(); return; }
  try {
    const data = await api('/api/me');
    state.user = data.user;
    showApp();
    if (loginUrl.gmailResult) showGmailResult(loginUrl.gmailResult);
  } catch (_) { showLogin(); }
}
boot();
