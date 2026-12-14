// Análise automática e registro SGD: gerar, editar, copiar, validar e versões.

// Análise do atendimento. Roda sozinha ao encerrar e antes de gerar o SGD;
// o botão "Reanalisar" permite refazer. Nunca roda duas vezes ao mesmo tempo.
const SLOW_AI_TEXT = 'O Gemini está mais lento que o normal agora. O registro pode levar até 2 minutos: não recarregue a página. Se recarregar, ele aparece quando ficar pronto.';
const SGD_PLACEHOLDER = 'O procedimento de resolução pronto para colar no SGD aparecerá aqui (sem repetir a dúvida)...';
function runAnalysis({ auto = false, withSgd = false } = {}) {
  if (!state.attendanceId) { toast('Inicie um atendimento antes de analisar.', 'error'); return Promise.resolve(false); }
  if (state.analysisPromise) return state.analysisPromise;
  const attendanceId = state.attendanceId;
  const notes = $('technicianNotes').value;
  $('analyzeBtn').disabled = true;
  $('aiState').className = 'state-pill state-warn';
  $('aiState').innerHTML = `<i></i> ${withSgd ? 'Gerando registro' : 'Analisando'}`;
  if (withSgd) {
    $('sgdState').className = 'state-pill state-warn';
    $('sgdState').innerHTML = '<i></i> Gerando…';
    if (!$('sgdOutput').value.trim()) $('sgdOutput').placeholder = 'Gerando o registro com base na conversa, na tela e na base de procedimentos… Isso leva alguns segundos.';
  }
  $('analysisResult').innerHTML = `<div class="empty-state compact"><span>◌</span><b>Gemini analisando o atendimento…</b><small>${state.pendingAudio ? 'Transcrevendo o áudio salvo e depois cruzando' : 'Cruzando'} transcrição, notas e quadros de tela, e buscando o artigo correspondente na Central de Soluções. Você já pode clicar em Gerar registro SGD.</small></div>`;
  const token = {};
  state.analysisToken = token;
  // Demorando mais que o normal (Google sobrecarregado): avisa para esperar.
  const slowTimer = setTimeout(() => {
    if (state.analysisToken !== token || state.attendanceId !== attendanceId) return;
    const small = $('analysisResult').querySelector('.empty-state small');
    if (small) small.textContent = SLOW_AI_TEXT;
    if (withSgd && !$('sgdOutput').value.trim()) $('sgdOutput').placeholder = SLOW_AI_TEXT;
  }, 25000);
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
      $('aiState').innerHTML = `<i></i> ${result.sgd?.registro ? 'Registro pronto' : 'Análise concluída'}`;
      if (!$('sgdOutput').value.trim()) {
        $('sgdState').className = 'state-pill state-warn';
        $('sgdState').innerHTML = '<i></i> Pronto para gerar';
      }
      const found = state.articles.filter((item) => item.source === 'Central de Soluções' || item.origem).length;
      if (result.sgd?.registro) {
        state.autoSgdFresh = true;
        await applySgdResult(result.sgd, `${auto ? 'Registro SGD gerado automaticamente' : 'Registro SGD pronto'}. Revise antes de copiar.`);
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
      if (withSgd && !$('sgdOutput').value.trim()) {
        $('sgdState').className = 'state-pill state-warn';
        $('sgdState').innerHTML = '<i></i> Não gerado · clique em Gerar';
      }
      toast(error.message, 'error');
      return false;
    } finally {
      clearTimeout(slowTimer);
      if (state.attendanceId === attendanceId && !state.generating) $('sgdOutput').placeholder = SGD_PLACEHOLDER;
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

// Atendimento aberto com a IA ainda trabalhando no servidor (a página foi
// recarregada, ou foi aberto pela Base): mostra "gerando" e confere a cada
// 5 s; quando termina, preenche o registro e a análise sozinho.
function waitServerAi(attendanceId) {
  state.serverAiPromise = (async () => {
    $('aiState').className = 'state-pill state-warn';
    $('aiState').innerHTML = '<i></i> Gerando registro';
    $('sgdState').className = 'state-pill state-warn';
    $('sgdState').innerHTML = '<i></i> Gerando…';
    $('sgdOutput').placeholder = 'A IA ainda está gerando o registro deste atendimento. Ele aparece aqui sozinho quando ficar pronto.';
    $('analysisResult').innerHTML = '<div class="empty-state compact"><span>◌</span><b>A IA ainda está trabalhando neste atendimento…</b><small>O registro e a análise aparecem aqui sozinhos quando ficarem prontos. Não é preciso clicar em Gerar.</small></div>';
    $('generateBtn').disabled = true;
    let data = null;
    for (let i = 0; i < 72 && state.attendanceId === attendanceId; i += 1) {
      await new Promise((resolve) => setTimeout(resolve, 5000));
      if (state.attendanceId !== attendanceId) return;
      try { data = await api(`/api/attendances/${attendanceId}`); } catch (_) { continue; }
      if (!data.ai_running) break;
    }
    if (state.attendanceId !== attendanceId || !data) return;
    $('generateBtn').disabled = false;
    $('sgdOutput').placeholder = SGD_PLACEHOLDER;
    state.analysis = data.analysis || {};
    state.articles = data.articles || [];
    if (Object.keys(state.analysis).length) renderAnalysis(state.analysis);
    else $('analysisResult').innerHTML = '<div class="knowledge-empty">Sem análise salva.</div>';
    if (data.sgd_text && !$('sgdOutput').value.trim()) {
      state.autoSgdFresh = true;
      await applySgdResult({ registro: data.sgd_text, modulo: data.sgd_module, assunto: data.sgd_subject, duvida: data.sgd_question }, 'Registro SGD pronto. Revise antes de copiar.');
      $('aiState').className = 'state-pill state-live';
      $('aiState').innerHTML = '<i></i> Registro pronto';
      refreshStatus();
    } else {
      $('aiState').className = 'state-pill state-warn';
      $('aiState').innerHTML = '<i></i> Aguardando';
      $('sgdState').className = 'state-pill state-warn';
      $('sgdState').innerHTML = '<i></i> Não gerado · clique em Gerar';
    }
  })().finally(() => { state.serverAiPromise = null; });
  return state.serverAiPromise;
}
// Fechar ou recarregar a página com a IA gerando: o navegador pergunta antes.
window.addEventListener('beforeunload', (event) => {
  if (state.analysisPromise || state.generating) { event.preventDefault(); event.returnValue = ''; }
});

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
// Andamento da geração: aparece como placeholder (o campo fica vazio e só
// leitura). Antes o texto ia para dentro do campo, e o blur/Copiar gravavam
// "Gerando registro SGD…" como se fosse o registro.
function showSgdProgress(text, { clear = true } = {}) {
  if (!state.generating) state.generating = { previous: $('sgdOutput').value };
  if (clear) $('sgdOutput').value = '';
  $('sgdOutput').placeholder = text;
  $('sgdOutput').readOnly = true;
  $('copyBtn').disabled = true;
}
function endSgdProgress({ restore = false } = {}) {
  if (!state.generating) return;
  if (restore && !$('sgdOutput').value.trim()) $('sgdOutput').value = state.generating.previous;
  state.generating = null;
  $('sgdOutput').placeholder = SGD_PLACEHOLDER;
  $('sgdOutput').readOnly = false;
  $('copyBtn').disabled = !$('sgdOutput').value.trim();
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
    // 0) A IA do servidor ainda está gerando (página recarregada no meio): espera.
    if (state.serverAiPromise) {
      await state.serverAiPromise;
      if ($('sgdOutput').value.trim()) return;
    }
    // 1) Análise em andamento (ex.: automática ao encerrar): espera.
    if (state.analysisPromise) {
      $('sgdState').className = 'state-pill state-warn';
      $('sgdState').innerHTML = '<i></i> Aguardando a análise';
      if (!$('sgdOutput').value.trim()) showSgdProgress('Aguardando a análise do atendimento terminar (o registro sai junto)…');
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
      showSgdProgress('Analisando o atendimento, buscando o artigo na Central e gerando o registro…');
      const ok = await runAnalysis({ withSgd: mode === 'normal' });
      if (ok && mode === 'normal' && state.autoSgdFresh) { state.autoSgdFresh = false; endSgdProgress(); return; }
      if (!ok) toast('A análise falhou; gerando o registro direto da transcrição.', 'error');
    }
    // 4) Geração dedicada (também é o plano B quando a análise falha).
    $('sgdState').className = 'state-pill state-warn';
    $('sgdState').innerHTML = '<i></i> Gerando';
    showSgdProgress('Gerando registro SGD… Isso leva alguns segundos.');
    const attendanceId = state.attendanceId;
    const result = await api(`/api/attendances/${attendanceId}/generate`, { method: 'POST', body: { mode, notes: $('technicianNotes').value } });
    if (state.attendanceId !== attendanceId) return; // outro atendimento foi aberto
    endSgdProgress();
    state.autoSgdFresh = false;
    await applySgdResult(result, 'Registro SGD gerado. Revise antes de copiar.');
  } catch (error) {
    endSgdProgress({ restore: true }); // falhou: volta o registro que havia antes
    $('sgdState').className = 'state-pill state-warn';
    $('sgdState').innerHTML = '<i></i> Falha na geração';
    toast(error.message, 'error');
  } finally {
    endSgdProgress({ restore: true });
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
  $('sgdModule').value = module || 'Geral';
  $('sgdModule').dataset.previous = $('sgdModule').value;
  sizeModuleInput();
  loadModuleOptions();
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
        method: 'PUT', body: { module: $('sgdModule').value.trim() || 'Geral', subject: $('sgdSubject').value, question: $('sgdQuestion').value },
      });
    } catch (error) { toast(`Não foi possível salvar o assunto: ${error.message}`, 'error'); }
  }, 800);
}
$('sgdSubject').addEventListener('input', saveSgdSummarySoon);

// Módulo editável: a lista vem dos módulos conhecidos (Central + filas), mas
// aceita outro nome. Trocar o módulo também troca o começo do Assunto
// ("Módulo - Dúvida"), se ele ainda estiver no formato padrão.
let moduleOptionsLoaded = false;
async function loadModuleOptions() {
  if (moduleOptionsLoaded) return;
  moduleOptionsLoaded = true;
  try {
    const data = await api('/api/modules');
    $('sgdModuleList').innerHTML = (data.items || []).map((m) => `<option value="${escapeHtml(m)}"></option>`).join('');
  } catch (_) { moduleOptionsLoaded = false; }
}
function sizeModuleInput() {
  const input = $('sgdModule');
  input.style.width = `${Math.min(Math.max((input.value || input.placeholder).length, 5) + 2, 28)}ch`;
}
function applyModuleChange() {
  const input = $('sgdModule');
  const next = input.value.trim().replace(/\s+/g, ' ');
  const previous = input.dataset.previous || '';
  if (!next || next === previous) { if (!next) input.value = previous || 'Geral'; sizeModuleInput(); return; }
  const subject = $('sgdSubject').value;
  const prefix = `${previous} - `;
  if (previous && subject.toLocaleLowerCase('pt-BR').startsWith(prefix.toLocaleLowerCase('pt-BR'))) {
    $('sgdSubject').value = `${next} - ${subject.slice(prefix.length)}`;
  }
  input.value = next;
  input.dataset.previous = next;
  sizeModuleInput();
  saveSgdSummarySoon();
}
$('sgdModule').addEventListener('input', sizeModuleInput);
$('sgdModule').addEventListener('change', applyModuleChange);
$('sgdModule').addEventListener('focus', loadModuleOptions);
$('sgdModule').addEventListener('keydown', (event) => {
  if (event.key === 'Enter') { event.preventDefault(); event.target.blur(); }
  if (event.key === 'Escape') { event.target.value = event.target.dataset.previous || 'Geral'; event.target.blur(); }
});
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
  if (!text.trim() || state.generating) return;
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
  if (!state.attendanceId || state.generating || !$('sgdOutput').value.trim()) return;
  try { await api(`/api/attendances/${state.attendanceId}/sgd`, { method: 'PUT', body: { sgd_text: $('sgdOutput').value } }); await loadVersions(false); }
  catch (error) { toast(`Não foi possível salvar a edição: ${error.message}`, 'error'); }
});
