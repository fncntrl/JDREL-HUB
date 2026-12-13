// Painel do administrador › Integrações e importação manual da base.

async function loadSettings() {
  try {
    const data = await api('/api/admin/settings');
    $('geminiConfigured').textContent = data.gemini_configured ? 'Chave cadastrada no backend' : 'Não configurada';
    $('geminiModel').value = data.gemini_model;
    $('googleClientId').value = data.google_client_id || '';
    $('googleRedirectUri').value = data.google_redirect_uri || '';
    $('googleSecretState').textContent = data.google_secret_configured ? 'Cadastrado (não é exibido)' : 'Não cadastrado';
    $('smtpHost').value = data.smtp_host || '';
    $('smtpPort').value = data.smtp_port || 587;
    $('smtpUser').value = data.smtp_user || '';
    $('smtpFrom').value = data.smtp_from || '';
    $('smtpPasswordState').textContent = data.smtp_password_configured ? 'Cadastrada (não é exibida)' : 'Não cadastrada';
    renderGmail(data);
    if (!$('mailTestTo').value) $('mailTestTo').value = state.user?.email || '';
    $('centralUrl').value = data.central_url;
    $('centralAutoSearch').checked = data.central_auto_search !== false;
    $('centralLocalFirst').checked = data.central_local_first !== false;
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
        google_client_id: $('googleClientId').value.trim(),
        google_client_secret: $('googleClientSecret').value.trim(),
        smtp_host: $('smtpHost').value.trim(),
        smtp_port: Number($('smtpPort').value) || 587,
        smtp_user: $('smtpUser').value.trim(),
        smtp_password: $('smtpPassword').value,
        smtp_from: $('smtpFrom').value.trim(),
        central_url: $('centralUrl').value,
        central_auto_search: $('centralAutoSearch').checked,
        central_local_first: $('centralLocalFirst').checked,
      },
    });
    $('geminiKey').value = '';
    $('googleClientSecret').value = '';
    $('smtpPassword').value = '';
    $('googleSecretState').textContent = data.google_secret_configured ? 'Cadastrado (não é exibido)' : 'Não cadastrado';
    $('smtpPasswordState').textContent = data.smtp_password_configured ? 'Cadastrada (não é exibida)' : 'Não cadastrada';
    $('geminiConfigured').textContent = data.gemini_configured ? 'Chave cadastrada no backend' : 'Não configurada';
    const checks = Object.values(data.checks || {}).map((msg) => `Gemini: ${msg}`);
    $('settingsMessage').textContent = ['Configurações salvas.', ...checks].join(' · ');
    await refreshStatus();
    toast('Integrações atualizadas com armazenamento protegido no backend.', 'success');
  } catch (error) { $('settingsMessage').textContent = error.message; toast(error.message, 'error'); }
});
// Envio pelo Gmail (HTTPS): conta conectada ou botão para conectar.
function renderGmail(data) {
  const on = Boolean(data.gmail_connected);
  $('gmailState').textContent = on ? `✓ Enviando pelo Gmail de ${data.gmail_sender}` : (data.google_enabled ? 'Gmail não conectado' : 'Configure o Login com o Google acima para conectar o Gmail');
  $('gmailState').classList.toggle('gmail-on', on);
  $('gmailConnectBtn').textContent = on ? 'Conectar outra conta' : 'Conectar Gmail';
  $('gmailConnectBtn').classList.toggle('hidden', !data.google_enabled);
  $('gmailDisconnectBtn').classList.toggle('hidden', !on);
}
$('gmailDisconnectBtn').addEventListener('click', async () => {
  if (!confirm('Desconectar o Gmail? O site deixa de enviar e-mails (confirmação de cadastro e nova senha) até conectar de novo.')) return;
  try {
    renderGmail(await api('/api/admin/settings/gmail-disconnect', { method: 'POST' }));
    toast('Gmail desconectado.', 'success');
  } catch (error) { toast(error.message, 'error'); }
});
const GMAIL_RESULTS = {
  connected: ['Gmail conectado. Use "Enviar teste" para conferir.', 'success'],
  cancelled: ['Conexão com o Gmail cancelada.', 'error'],
  expired: ['A sessão expirou durante a conexão. Entre de novo e tente outra vez.', 'error'],
  forbidden: ['Só administradores podem conectar o Gmail.', 'error'],
  google_off: ['Configure o Login com o Google antes de conectar o Gmail.', 'error'],
  scope: ['Marque a permissão "Enviar e-mail" na tela do Google para conectar o Gmail.', 'error'],
  domain: ['Use uma conta Google corporativa para enviar os e-mails.', 'error'],
  invalid: ['Não foi possível conectar o Gmail. Tente de novo.', 'error'],
};
// Volta do "Conectar Gmail" (?gmail=...): avisa e abre a aba Integrações.
function showGmailResult(result) {
  const [message, kind] = GMAIL_RESULTS[result] || GMAIL_RESULTS.invalid;
  toast(message, kind);
  if (state.user?.role === 'admin') { state.adminTab = 'integrations'; showView('admin'); }
}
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

$('copyRedirectUri').addEventListener('click', async () => {
  try { await navigator.clipboard.writeText($('googleRedirectUri').value); toast('Endereço copiado.', 'success'); }
  catch (_) { $('googleRedirectUri').select(); }
});
$('mailTestBtn').addEventListener('click', async () => {
  $('mailTestBtn').disabled = true;
  $('mailTestState').textContent = 'Enviando…';
  try {
    const result = await api('/api/admin/settings/test-mail', { method: 'POST', body: { to: $('mailTestTo').value.trim() } });
    $('mailTestState').textContent = '✓ ' + result.message;
    toast(result.message, 'success');
  } catch (error) {
    $('mailTestState').textContent = '⚠ ' + error.message;
    toast(error.message, 'error');
  } finally { $('mailTestBtn').disabled = false; }
});
