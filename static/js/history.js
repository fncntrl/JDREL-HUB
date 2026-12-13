// Histórico de atendimentos: listar, abrir, selecionar e excluir.

const historyState = { items: [], total: 0, selected: new Set() };
async function loadHistory() {
  $('historyTable').innerHTML = '<div class="loading-line">Carregando histórico…</div>';
  historyState.selected.clear();
  try {
    const data = await api('/api/attendances');
    historyState.items = data.items;
    historyState.total = data.total ?? data.items.length;
    renderHistory();
  } catch (error) {
    $('historyBulkBar').classList.add('hidden');
    $('historyTable').innerHTML = `<div class="loading-line">${escapeHtml(error.message)}</div>`;
  }
}
function historyLabel(item) { return new Date(item.started_at).toLocaleString('pt-BR'); }
function renderHistory() {
  const items = historyState.items;
  $('historyBulkBar').classList.toggle('hidden', !items.length);
  if (!items.length) { $('historyTable').innerHTML = '<div class="loading-line">Nenhum atendimento salvo ainda.</div>'; return; }
  $('historyTable').innerHTML = `<div class="history-row history-head"><label class="history-check" title="Selecionar todos"><input type="checkbox" id="historySelectAll"/></label><span>INÍCIO</span><span>RESPONSÁVEL</span><span>DURAÇÃO</span><span>STATUS</span><span>AÇÃO</span></div>${items.map((item) => `<div class="history-row ${historyState.selected.has(item.id) ? 'is-selected' : ''}"><label class="history-check"><input type="checkbox" data-select-attendance="${item.id}" ${historyState.selected.has(item.id) ? 'checked' : ''}/></label><b>${historyLabel(item)}</b><span>${escapeHtml(item.username || state.user.username)}</span><span>${fmtDuration(item.duration_seconds || 0)}</span><span>${item.status === 'finalizado' ? 'Finalizado' : 'Em andamento'}</span><span class="history-actions"><button class="history-open" data-open-attendance="${item.id}">Abrir registro</button><button class="history-open history-delete" data-delete-attendance="${item.id}" title="Excluir registro">Excluir</button></span></div>`).join('')}`;
  updateHistoryBulk();
}
function updateHistoryBulk() {
  const count = historyState.selected.size;
  const items = historyState.items;
  $('historySelectedCount').textContent = count ? `${count} selecionado${count === 1 ? '' : 's'}` : 'Nenhum selecionado';
  $('historyDeleteSelected').disabled = !count;
  $('historyDeleteSelected').textContent = count ? `Excluir selecionados (${count})` : 'Excluir selecionados';
  $('historyDeleteAll').textContent = `Excluir todos (${historyState.total})`;
  const all = $('historySelectAll');
  if (all) {
    all.checked = count > 0 && count === items.length;
    all.indeterminate = count > 0 && count < items.length;
  }
  document.querySelectorAll('[data-select-attendance]').forEach((box) => box.closest('.history-row').classList.toggle('is-selected', box.checked));
}
$('historyTable').addEventListener('change', (event) => {
  if (event.target.id === 'historySelectAll') {
    const on = event.target.checked;
    historyState.selected = new Set(on ? historyState.items.map((item) => item.id) : []);
    document.querySelectorAll('[data-select-attendance]').forEach((box) => { box.checked = on; });
  } else if (event.target.dataset.selectAttendance) {
    const id = event.target.dataset.selectAttendance;
    if (event.target.checked) historyState.selected.add(id); else historyState.selected.delete(id);
  }
  updateHistoryBulk();
});
$('historyTable').addEventListener('click', (event) => {
  const open = event.target.closest('[data-open-attendance]');
  const del = event.target.closest('[data-delete-attendance]');
  if (open) openAttendance(open.dataset.openAttendance);
  if (del) {
    const item = historyState.items.find((x) => x.id === del.dataset.deleteAttendance);
    if (item) deleteAttendance(item.id, historyLabel(item));
  }
});
// O atendimento que está sendo gravado agora não pode ser apagado.
function capturingId() { return (state.displayStream || state.stopping) ? state.attendanceId : null; }
function afterAttendancesDeleted(ids) {
  if (state.attendanceId && ids.includes(state.attendanceId)) {
    // O atendimento aberto no Suporte IA Web deixou de existir.
    state.attendanceId = null;
    ['analyzeBtn', 'generateBtn', 'copyBtn', 'shortBtn', 'didacticBtn', 'validateBtn', 'versionsBtn'].forEach((btnId) => { $(btnId).disabled = true; });
    $('captureState').className = 'state-pill state-idle';
    $('captureState').innerHTML = '<i></i> Registro excluído';
  }
}
$('historyDeleteSelected').addEventListener('click', async () => {
  let ids = [...historyState.selected];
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
  await loadHistory();
});
$('historyDeleteAll').addEventListener('click', async () => {
  const total = historyState.total;
  if (!total) return;
  const scope = state.user.role === 'admin' ? 'de TODA a equipe (todos os usuários)' : 'do seu usuário';
  const typed = prompt(`Você vai excluir TODOS os ${total} atendimentos ${scope}, com transcrições, gravações e registros SGD.\nEssa ação não pode ser desfeita.\n\nPara confirmar, digite EXCLUIR:`);
  if (typed === null) return;
  if (typed.trim().toUpperCase() !== 'EXCLUIR') { toast('Exclusão cancelada: a confirmação não confere.', 'error'); return; }
  const live = capturingId();
  try {
    const result = await api('/api/attendances/bulk-delete', { method: 'POST', body: { all: true, exclude_ids: live ? [live] : [] } });
    afterAttendancesDeleted(historyState.items.map((item) => item.id).filter((id) => id !== live));
    if (live) toast('O atendimento em andamento foi mantido.', 'error');
    toast(`${result.deleted} atendimento(s) excluído(s).`, 'success');
  } catch (error) { toast(error.message, 'error'); }
  await loadHistory();
});
$('refreshHistory').addEventListener('click', loadHistory);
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
  await loadHistory();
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
