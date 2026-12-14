// Base de Procedimentos: histórico de toda a equipe. Cada atendimento
// encerrado aparece para todos (só o registro SGD); abrir completo, com
// gravações e transcrição, é do dono e do administrador; excluir, só do
// administrador.

const procState = { items: [], total: 0, page: 1, perPage: 30, q: '', canDelete: false, selected: new Set(), open: new Set(), details: {}, timer: null };
function procLabel(item) { return new Date(item.started_at).toLocaleString('pt-BR', { dateStyle: 'short', timeStyle: 'short' }); }
function procTopic(item) {
  const parts = [item.sgd_module, item.sgd_subject].filter(Boolean).map(escapeHtml);
  if (parts.length) return parts.join(' › ');
  return item.status === 'finalizado' ? '<span class="muted">Sem registro SGD</span>' : '<span class="muted">Atendimento em andamento</span>';
}
async function loadProcedures() {
  $('procTable').innerHTML = '<div class="loading-line">Carregando atendimentos…</div>';
  procState.selected.clear();
  const params = new URLSearchParams({ page: String(procState.page) });
  if (procState.q) params.set('q', procState.q);
  try {
    const data = await api(`/api/procedures?${params}`);
    Object.assign(procState, { items: data.items, total: data.total, perPage: data.per_page, canDelete: data.can_delete });
    if (!procState.q) $('knowledgeCount').textContent = data.total;
    renderProcedures();
  } catch (error) {
    $('procBulkBar').classList.add('hidden');
    $('procPager').classList.add('hidden');
    $('procTable').innerHTML = `<div class="loading-line">${escapeHtml(error.message)}</div>`;
  }
}
function procDetailHtml(id) {
  const d = procState.details[id];
  if (!d) return '<div class="proc-detail"><div class="loading-line">Carregando registro…</div></div>';
  if (d.error) return `<div class="proc-detail"><div class="loading-line">${escapeHtml(d.error)}</div></div>`;
  const question = d.sgd_question ? `<div class="proc-field"><small>DÚVIDA DO CLIENTE</small><p>${escapeHtml(d.sgd_question)}</p></div>` : '';
  const text = d.sgd_text ? `<pre class="proc-sgd">${escapeHtml(d.sgd_text)}</pre>` : '<div class="knowledge-empty">Este atendimento ainda não tem registro SGD.</div>';
  const copy = d.sgd_text ? `<button type="button" class="history-open" data-proc-copy="${id}">Copiar registro</button>` : '';
  return `<div class="proc-detail">${question}${text}<div class="proc-detail-actions">${copy}</div></div>`;
}
function renderProcedures() {
  const items = procState.items;
  const admin = procState.canDelete;
  $('procBulkBar').classList.toggle('hidden', !admin || !items.length);
  $('procTotal').textContent = `${fmtCount(procState.total)} atendimento${procState.total === 1 ? '' : 's'}${procState.q ? ' encontrados' : ''}`;
  const pages = Math.max(1, Math.ceil(procState.total / procState.perPage));
  $('procPager').classList.toggle('hidden', pages <= 1);
  $('procPageInfo').textContent = `Página ${procState.page} de ${pages}`;
  $('procPrev').disabled = procState.page <= 1;
  $('procNext').disabled = procState.page >= pages;
  if (!items.length) {
    $('procTable').innerHTML = `<div class="loading-line">${procState.q ? 'Nenhum atendimento encontrado para essa pesquisa.' : 'Nenhum atendimento encerrado ainda. Cada atendimento que alguém da equipe encerrar aparece aqui.'}</div>`;
    return;
  }
  const check = (item) => admin ? `<label class="history-check"><input type="checkbox" data-select-attendance="${item.id}" ${procState.selected.has(item.id) ? 'checked' : ''}/></label>` : '';
  const head = `<div class="history-row history-head ${admin ? 'proc-admin' : ''}">${admin ? '<label class="history-check" title="Selecionar todos"><input type="checkbox" id="procSelectAll"/></label>' : ''}<span>DATA</span><span>RESPONSÁVEL</span><span>MÓDULO › ASSUNTO</span><span>DURAÇÃO</span><span>AÇÃO</span></div>`;
  $('procTable').innerHTML = head + items.map((item) => {
    const isOpen = procState.open.has(item.id);
    const status = item.status === 'finalizado' ? '' : ' <span class="proc-badge">em andamento</span>';
    const actions = [
      `<button class="history-open" data-proc-toggle="${item.id}">${isOpen ? 'Fechar' : 'Ver registro'}</button>`,
      item.can_open ? `<button class="history-open" data-open-attendance="${item.id}" title="Abre no Suporte IA Web, com gravações e transcrição">Abrir</button>` : '',
      admin ? `<button class="history-open history-delete" data-delete-attendance="${item.id}" title="Excluir atendimento">Excluir</button>` : '',
    ].join('');
    return `<div class="history-row ${admin ? 'proc-admin' : ''} ${procState.selected.has(item.id) ? 'is-selected' : ''}">${check(item)}<b>${procLabel(item)}</b><span>${escapeHtml(item.author)}${item.mine ? ' <small>(você)</small>' : ''}</span><span class="proc-topic">${procTopic(item)}${status}</span><span>${fmtDuration(item.duration_seconds || 0)}</span><span class="history-actions">${actions}</span></div>${isOpen ? procDetailHtml(item.id) : ''}`;
  }).join('');
  updateProcBulk();
}
function updateProcBulk() {
  if (!procState.canDelete) return;
  const count = procState.selected.size;
  const items = procState.items;
  $('procSelectedCount').textContent = count ? `${count} selecionado${count === 1 ? '' : 's'}` : 'Nenhum selecionado';
  $('procDeleteSelected').disabled = !count;
  $('procDeleteSelected').textContent = count ? `Excluir selecionados (${count})` : 'Excluir selecionados';
  $('procDeleteAll').textContent = `Excluir todos (${fmtCount(procState.total)})`;
  $('procDeleteAll').classList.toggle('hidden', !!procState.q);
  const all = $('procSelectAll');
  if (all) {
    all.checked = count > 0 && count === items.length;
    all.indeterminate = count > 0 && count < items.length;
  }
  document.querySelectorAll('[data-select-attendance]').forEach((box) => box.closest('.history-row').classList.toggle('is-selected', box.checked));
}
async function toggleProcedure(id) {
  if (procState.open.has(id)) { procState.open.delete(id); renderProcedures(); return; }
  procState.open.add(id);
  renderProcedures();
  if (procState.details[id] && !procState.details[id].error) return;
  try { procState.details[id] = await api(`/api/procedures/${encodeURIComponent(id)}`); }
  catch (error) { procState.details[id] = { error: error.message }; }
  renderProcedures();
}
$('procTable').addEventListener('change', (event) => {
  if (event.target.id === 'procSelectAll') {
    const on = event.target.checked;
    procState.selected = new Set(on ? procState.items.map((item) => item.id) : []);
    document.querySelectorAll('[data-select-attendance]').forEach((box) => { box.checked = on; });
  } else if (event.target.dataset.selectAttendance) {
    const id = event.target.dataset.selectAttendance;
    if (event.target.checked) procState.selected.add(id); else procState.selected.delete(id);
  }
  updateProcBulk();
});
$('procTable').addEventListener('click', async (event) => {
  const toggle = event.target.closest('[data-proc-toggle]');
  const open = event.target.closest('[data-open-attendance]');
  const del = event.target.closest('[data-delete-attendance]');
  const copy = event.target.closest('[data-proc-copy]');
  if (toggle) toggleProcedure(toggle.dataset.procToggle);
  if (open) openAttendance(open.dataset.openAttendance);
  if (del) {
    const item = procState.items.find((x) => x.id === del.dataset.deleteAttendance);
    if (item) deleteAttendance(item.id, `${procLabel(item)} (${item.author})`);
  }
  if (copy) {
    try { await navigator.clipboard.writeText(procState.details[copy.dataset.procCopy]?.sgd_text || ''); toast('Registro copiado.', 'success'); }
    catch (_) { toast('Não foi possível copiar. Selecione o texto e copie manualmente.', 'error'); }
  }
});
$('procSearch').addEventListener('input', () => {
  clearTimeout(procState.timer);
  procState.timer = setTimeout(() => {
    procState.q = $('procSearch').value.trim();
    procState.page = 1;
    loadProcedures();
  }, 350);
});
$('procPrev').addEventListener('click', () => { if (procState.page > 1) { procState.page -= 1; loadProcedures(); } });
$('procNext').addEventListener('click', () => { procState.page += 1; loadProcedures(); });
$('refreshProcedures').addEventListener('click', loadProcedures);
// O atendimento que está sendo gravado agora não pode ser apagado.
function capturingId() { return (state.displayStream || state.stopping) ? state.attendanceId : null; }
function afterAttendancesDeleted(ids) {
  ids.forEach((id) => { procState.open.delete(id); delete procState.details[id]; });
  if (state.attendanceId && ids.includes(state.attendanceId)) {
    // O atendimento aberto no Suporte IA Web deixou de existir.
    state.attendanceId = null;
    ['analyzeBtn', 'generateBtn', 'copyBtn', 'shortBtn', 'didacticBtn', 'validateBtn', 'versionsBtn'].forEach((btnId) => { $(btnId).disabled = true; });
    $('captureState').className = 'state-pill state-idle';
    $('captureState').innerHTML = '<i></i> Registro excluído';
  }
}
async function afterProcDelete() {
  await loadProcedures();
  // A página atual pode ter ficado vazia depois de excluir.
  if (!procState.items.length && procState.page > 1) { procState.page = 1; await loadProcedures(); }
}
$('procDeleteSelected').addEventListener('click', async () => {
  let ids = [...procState.selected];
  const live = capturingId();
  if (live && ids.includes(live)) {
    ids = ids.filter((id) => id !== live);
    toast('O atendimento em andamento foi deixado de fora: encerre-o antes de excluí-lo.', 'error');
  }
  if (!ids.length) return;
  if (!confirm(`Excluir ${ids.length} atendimento${ids.length === 1 ? '' : 's'} selecionado${ids.length === 1 ? '' : 's'}?\n\nSerão apagados a transcrição, as gravações de áudio e tela e o registro SGD de cada um. Essa ação não pode ser desfeita.`)) return;
  try {
    const result = await api('/api/attendances/bulk-delete', { method: 'POST', body: { ids } });
    afterAttendancesDeleted(ids);
    toast(`${result.deleted} atendimento(s) excluído(s).`, 'success');
  } catch (error) { toast(error.message, 'error'); }
  await afterProcDelete();
});
$('procDeleteAll').addEventListener('click', async () => {
  const total = procState.total;
  if (!total) return;
  const typed = prompt(`Você vai excluir TODOS os ${total} atendimentos de TODA a equipe, com transcrições, gravações e registros SGD.\nEssa ação não pode ser desfeita.\n\nPara confirmar, digite EXCLUIR:`);
  if (typed === null) return;
  if (typed.trim().toUpperCase() !== 'EXCLUIR') { toast('Exclusão cancelada: a confirmação não confere.', 'error'); return; }
  const live = capturingId();
  try {
    const result = await api('/api/attendances/bulk-delete', { method: 'POST', body: { all: true, exclude_ids: live ? [live] : [] } });
    afterAttendancesDeleted(procState.items.map((item) => item.id).filter((id) => id !== live));
    if (live) toast('O atendimento em andamento foi mantido.', 'error');
    toast(`${result.deleted} atendimento(s) excluído(s).`, 'success');
  } catch (error) { toast(error.message, 'error'); }
  procState.page = 1;
  await afterProcDelete();
});
async function deleteAttendance(id, label) {
  if (id === capturingId()) {
    toast('Encerre o atendimento em andamento antes de excluí-lo.', 'error');
    return;
  }
  if (!confirm(`Excluir o atendimento de ${label}?\n\nSerão apagados a transcrição, as gravações de áudio e tela e o registro SGD. Essa ação não pode ser desfeita.`)) return;
  try {
    await api(`/api/attendances/${encodeURIComponent(id)}`, { method: 'DELETE' });
    afterAttendancesDeleted([id]);
    toast('Atendimento excluído.', 'success');
  } catch (error) { toast(error.message, 'error'); }
  await afterProcDelete();
}
async function openAttendance(id) {
  try {
    const data = await api(`/api/attendances/${id}`);
    state.attendanceId = data.id;
    state.transcripts = data.transcript || [];
    state.analysis = data.analysis || {};
    state.articles = data.articles || [];
    state.centralTerms = [];
    state.analysisPromise = null;
    state.autoSgdFresh = false;
    state.analyzedNotes = data.notes || '';
    $('technicianNotes').value = data.notes || '';
    $('sgdOutput').value = data.sgd_text || '';
    state.generating = null; $('sgdOutput').readOnly = false; $('sgdOutput').placeholder = SGD_PLACEHOLDER;
    renderSgdSummary({ module: data.sgd_module, subject: data.sgd_subject, question: data.sgd_question });
    renderTranscript();
    ['cliente', 'tecnico'].forEach((source) => {
      const media = data.media?.[source];
      const player = audioPlayers[source];
      if (media) {
        player.setRecording({ url: media.url, peaks: media.peaks || [], duration: media.duration || data.duration_seconds || 0, name: `${source}-${data.id.slice(0, 8)}.webm` });
        setAudioInfo(source, `Gravação completa salva · ${fmtBytes(media.bytes)}`);
        updatePill(AUDIO_SOURCES[source].pill, 'SALVO', true);
      } else {
        player.reset();
        setAudioInfo(source, 'Nenhuma gravação completa salva neste atendimento');
        updatePill(AUDIO_SOURCES[source].pill, 'SEM ÁUDIO', false);
      }
    });
    if (Object.keys(state.analysis).length) renderAnalysis(state.analysis);
    else $('analysisResult').innerHTML = '<div class="knowledge-empty">Sem análise salva.</div>';
    $('generateBtn').disabled = false;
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
    if (data.media?.screen) {
      showScreenThumb({
        url: data.media.screen.url, duration: data.media.screen.duration || data.duration_seconds || 0,
        bytes: data.media.screen.bytes, name: `tela-${data.id.slice(0, 8)}.webm`, status: 'Salva no servidor', statusKind: 'ok',
      });
      $('screenSourceLabel').textContent = 'Atendimento salvo · gravação da tela disponível';
    } else {
      resetScreenThumb();
      $('screenVideo').classList.add('hidden');
      $('screenPreview').querySelector('.preview-placeholder')?.classList.remove('hidden');
      $('screenSourceLabel').textContent = 'Atendimento salvo · sem gravação da tela';
    }
    showView('support');
  } catch (error) { toast(error.message, 'error'); }
}
