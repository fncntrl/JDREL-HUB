// Base de Procedimentos: histórico de toda a equipe em cards, agrupado pela
// fila do módulo (ou de quem atendeu, se o módulo não tem fila). Cada atendimento
// encerrado aparece para todos, com a gravação da tela e o registro SGD;
// abrir completo (áudios e transcrição) é do dono e do administrador;
// excluir, só do administrador.

const procState = { items: [], total: 0, page: 1, perPage: 30, q: '', module: '', modules: [], queue: '', groups: [], preview: 6, canDelete: false, selected: new Set(), timer: null, modalId: null, returnFocus: null, detail: null };
function procLabel(item) { return new Date(item.started_at).toLocaleString('pt-BR', { dateStyle: 'short', timeStyle: 'short' }); }
function procInitials(name) { return String(name || '?').replace(/\(.*\)/, '').trim().split(/[\s@.]+/).filter(Boolean).slice(0, 2).map((w) => w[0].toUpperCase()).join('') || '?'; }
function procTitle(item) {
  if (item.sgd_subject) return item.sgd_subject;
  if (item.ai_running) return 'Gerando o registro SGD…';
  return item.status === 'finalizado' ? 'Atendimento sem registro SGD' : 'Atendimento em andamento';
}
// Abas: "Todas" (uma seção por fila) ou uma fila só, com páginas.
async function loadProcedures() {
  $('procGrid').innerHTML = '<div class="loading-line">Carregando atendimentos…</div>';
  procState.selected.clear();
  const filters = new URLSearchParams();
  if (procState.q) filters.set('q', procState.q);
  if (procState.module) filters.set('module', procState.module);
  try {
    const listParams = new URLSearchParams(filters);
    listParams.set('page', String(procState.page));
    listParams.set('queue', procState.queue);
    const [groups, list] = await Promise.all([
      api(`/api/procedures/groups${filters.toString() ? `?${filters}` : ''}`),
      procState.queue ? api(`/api/procedures?${listParams}`) : null,
    ]);
    procState.groups = groups.groups;
    procState.preview = groups.preview;
    procState.canDelete = groups.can_delete;
    procState.modules = groups.modules || [];
    renderProcModules();
    if (procState.queue && !groups.groups.some((g) => g.id === procState.queue) && !list?.total) procState.queue = '';
    if (list && procState.queue) Object.assign(procState, { items: list.items, total: list.total, perPage: list.per_page });
    else {
      const seen = new Map();
      groups.groups.forEach((g) => g.items.forEach((item) => seen.set(item.id, item)));
      Object.assign(procState, { items: [...seen.values()], total: groups.total });
    }
    if (!procState.q && !procState.module) $('knowledgeCount').textContent = groups.total;
    procState.overall = groups.total;
    renderProcedures();
  } catch (error) {
    $('procBulkBar').classList.add('hidden');
    $('procPager').classList.add('hidden');
    $('procGrid').innerHTML = `<div class="loading-line">${escapeHtml(error.message)}</div>`;
  }
}
// Filtro por módulo: a lista mostra os módulos que já têm atendimentos.
function renderProcModules() {
  const select = $('procModule');
  const names = procState.modules.map((m) => m.name);
  if (procState.module && !names.some((n) => n.toLocaleLowerCase('pt-BR') === procState.module.toLocaleLowerCase('pt-BR'))) {
    procState.modules = [...procState.modules, { name: procState.module, total: 0 }];
  }
  select.innerHTML = '<option value="">Todos os módulos</option>' + procState.modules
    .map((m) => `<option value="${escapeHtml(m.name)}">${escapeHtml(m.name)} (${fmtCount(m.total)})</option>`).join('');
  select.value = procState.module;
}
function renderProcQueues() {
  const tab = (id, name, count, mine) => `<button type="button" role="tab" class="proc-queue-tab ${procState.queue === id ? 'is-active' : ''}" aria-selected="${procState.queue === id}" data-proc-queue="${escapeHtml(id)}">${mine ? '<i title="Sua fila"></i>' : ''}${escapeHtml(name)}<span>${fmtCount(count)}</span></button>`;
  $('procQueues').innerHTML = tab('', 'Todas', procState.overall || 0, false) + procState.groups.map((g) => tab(g.id, g.name, g.total, g.mine)).join('');
}
function procCardHtml(item) {
  const admin = procState.canDelete;
  const selected = procState.selected.has(item.id);
  const thumb = item.has_thumb ? `<img src="/api/procedures/${encodeURIComponent(item.id)}/thumb" alt="" loading="lazy" decoding="async"/>` : '';
  const media = item.has_screen
    ? `<span class="proc-play" aria-hidden="true">▶</span><span class="proc-duration">${fmtDuration(item.duration_seconds || 0)}</span>`
    : `<span class="proc-nomedia">Sem gravação de tela</span><span class="proc-duration">${fmtDuration(item.duration_seconds || 0)}</span>`;
  const status = item.status === 'finalizado' ? '' : '<span class="proc-badge">Em andamento</span>';
  const check = admin ? `<label class="proc-check" title="Selecionar"><input type="checkbox" data-select-attendance="${item.id}" ${selected ? 'checked' : ''}/></label>` : '';
  const module = item.sgd_module ? `<span class="proc-chip">${escapeHtml(item.sgd_module)}</span>` : '';
  const queues = item.queues?.length ? `<span class="proc-queue-tag" title="Fila">${item.queues.map(escapeHtml).join(' · ')}</span>` : '';
  const question = item.sgd_question ? `<p class="proc-question">${escapeHtml(item.sgd_question)}</p>` : '';
  const actions = [
    item.can_open ? `<button type="button" class="btn btn-quiet btn-mini" data-open-attendance="${item.id}" title="Abre no Suporte IA Web, com áudios e transcrição">Abrir</button>` : '',
    admin ? `<button type="button" class="btn btn-quiet btn-mini btn-danger-quiet" data-delete-attendance="${item.id}">Excluir</button>` : '',
  ].join('');
  return `<article class="proc-card ${selected ? 'is-selected' : ''} ${item.has_screen ? 'has-screen' : ''}" data-proc-card="${item.id}" tabindex="0" aria-label="${escapeHtml(procTitle(item))}">
    <div class="proc-thumb ${thumb ? '' : 'no-thumb'}">${thumb}${media}${status}${check}</div>
    <div class="proc-body"><div class="proc-tags">${module}${queues}</div><h3 class="proc-title">${escapeHtml(procTitle(item))}</h3>${question}</div>
    <div class="proc-foot"><span class="proc-author"><span class="proc-avatar">${escapeHtml(procInitials(item.author))}</span><span><b>${escapeHtml(item.author)}${item.mine ? ' <small>(você)</small>' : ''}</b><small>${procLabel(item)}</small></span></span><span class="proc-actions">${actions}</span></div>
  </article>`;
}
function renderProcedures() {
  const admin = procState.canDelete;
  renderProcQueues();
  const items = procState.items;
  $('procBulkBar').classList.toggle('hidden', !admin || !items.length);
  const current = procState.queue ? procState.groups.find((g) => g.id === procState.queue) : null;
  $('procTotal').textContent = `${fmtCount(procState.total)} atendimento${procState.total === 1 ? '' : 's'}${procState.q || procState.module ? ' encontrados' : ''}${procState.module ? ` · ${escapeHtml(procState.module)}` : ''}${current ? ` · ${current.name}` : ''}`;
  const pages = procState.queue ? Math.max(1, Math.ceil(procState.total / procState.perPage)) : 1;
  $('procPager').classList.toggle('hidden', pages <= 1);
  $('procPageInfo').textContent = `Página ${procState.page} de ${pages}`;
  $('procPrev').disabled = procState.page <= 1;
  $('procNext').disabled = procState.page >= pages;
  const empty = (text) => `<div class="proc-empty">${text}</div>`;
  if (procState.queue) {
    $('procGrid').innerHTML = items.length ? `<div class="proc-grid">${items.map(procCardHtml).join('')}</div>` : empty(procState.q || procState.module ? 'Nenhum atendimento desta fila encontrado com esse filtro.' : 'Nenhum atendimento encerrado nesta fila ainda.');
  } else {
    const groups = procState.groups.filter((g) => g.total);
    $('procGrid').innerHTML = groups.length ? groups.map((g) => `<section class="proc-group"><div class="proc-group-head"><h3>${g.mine ? '<i title="Sua fila"></i>' : ''}${escapeHtml(g.name)}</h3><span class="source-count">${fmtCount(g.total)} atendimento${g.total === 1 ? '' : 's'}</span>${g.total > g.items.length ? `<button type="button" class="btn btn-quiet btn-mini" data-proc-queue="${escapeHtml(g.id)}">Ver todos ›</button>` : ''}</div><div class="proc-grid">${g.items.map(procCardHtml).join('')}</div></section>`).join('')
      : empty(procState.q || procState.module ? 'Nenhum atendimento encontrado com esse filtro.' : 'Nenhum atendimento encerrado ainda. Cada atendimento que alguém da equipe encerrar aparece aqui, na fila do módulo atendido.');
  }
  updateProcBulk();
}
function updateProcBulk() {
  if (!procState.canDelete) return;
  const count = procState.selected.size;
  $('procSelectedCount').textContent = count ? `${count} selecionado${count === 1 ? '' : 's'}` : 'Nenhum selecionado';
  $('procDeleteSelected').disabled = !count;
  $('procDeleteSelected').textContent = count ? `Excluir selecionados (${count})` : 'Excluir selecionados';
  $('procSelectAll').textContent = count && count === procState.items.length ? 'Limpar seleção' : 'Selecionar os visíveis';
  // "Excluir todos" apaga a base inteira: só aparece em "Todas", sem pesquisa.
  $('procDeleteAll').textContent = `Excluir todos (${fmtCount(procState.overall || 0)})`;
  $('procDeleteAll').classList.toggle('hidden', !!procState.q || !!procState.module || !!procState.queue);
  document.querySelectorAll('[data-select-attendance]').forEach((box) => box.closest('.proc-card').classList.toggle('is-selected', box.checked));
}

// ---- Janela do atendimento: gravação da tela + registro SGD ----
function procRecordHtml(d) {
  const question = d.sgd_question ? `<div class="proc-field"><small>DÚVIDA DO CLIENTE</small><p>${escapeHtml(d.sgd_question)}</p></div>` : '';
  const topic = [d.sgd_module, d.sgd_subject].filter(Boolean).map(escapeHtml).join(' › ');
  const text = d.sgd_text ? `<pre class="proc-sgd">${escapeHtml(d.sgd_text)}</pre>`
    : d.ai_running ? '<div class="knowledge-empty">A IA ainda está gerando o registro deste atendimento. Ele aparece aqui sozinho quando ficar pronto.</div>'
      : '<div class="knowledge-empty">Este atendimento ainda não tem registro SGD.</div>';
  const actions = [
    d.sgd_text ? '<button type="button" class="btn btn-secondary btn-mini" data-proc-copy>Copiar registro</button>' : '',
    d.can_open ? `<button type="button" class="btn btn-quiet btn-mini" data-open-attendance="${d.id}">Abrir completo</button>` : '',
  ].join('');
  return `<div class="proc-meta"><span class="proc-avatar">${escapeHtml(procInitials(d.author))}</span><div><b>${escapeHtml(d.author)}</b><small>${procLabel(d)} · ${fmtDuration(d.duration_seconds || 0)}</small></div></div>
    ${topic ? `<div class="proc-field"><small>MÓDULO › ASSUNTO</small><p>${topic}</p></div>` : ''}${question}
    <div class="proc-field"><small>REGISTRO SGD</small></div>${text}<div class="proc-detail-actions">${actions}</div>`;
}
async function openProcedure(id) {
  procState.modalId = id;
  procState.returnFocus = document.activeElement;
  $('procModalTitle').textContent = 'Carregando…';
  $('procModalInfo').textContent = '';
  $('procModalMedia').innerHTML = '';
  $('procModalRecord').innerHTML = '<div class="loading-line">Carregando registro…</div>';
  $('procModal').classList.remove('hidden');
  $('procModalClose').focus();
  try {
    const d = await api(`/api/procedures/${encodeURIComponent(id)}`);
    if (procState.modalId !== id) return;
    procState.detail = d;
    $('procModalTitle').textContent = d.sgd_subject || 'Atendimento';
    $('procModalInfo').textContent = d.status === 'finalizado' ? '' : 'Em andamento';
    $('procModalMedia').innerHTML = d.screen
      ? `<video controls playsinline preload="metadata" src="${escapeHtml(d.screen.url)}" ${d.thumb_url ? `poster="${escapeHtml(d.thumb_url)}"` : ''}></video><small class="muted">Gravação da tela · ${fmtDuration(d.screen.duration || d.duration_seconds || 0)} · ${fmtBytes(d.screen.bytes)}</small>`
      : '<div class="proc-modal-nomedia">Este atendimento não tem gravação da tela.</div>';
    $('procModalRecord').innerHTML = procRecordHtml(d);
    if (d.ai_running && !d.sgd_text) waitProcedureAi(id);
  } catch (error) {
    $('procModalTitle').textContent = 'Atendimento';
    $('procModalRecord').innerHTML = `<div class="loading-line">${escapeHtml(error.message)}</div>`;
  }
}
// A IA ainda está gerando o registro deste atendimento: confere a cada 5 s
// enquanto a janela estiver aberta e mostra o registro quando ficar pronto.
async function waitProcedureAi(id) {
  for (let i = 0; i < 72 && procState.modalId === id; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 5000));
    if (procState.modalId !== id) return;
    let d;
    try { d = await api(`/api/procedures/${encodeURIComponent(id)}`); } catch (_) { continue; }
    if (procState.modalId !== id) return;
    if (!d.ai_running || d.sgd_text) {
      procState.detail = d;
      $('procModalTitle').textContent = d.sgd_subject || 'Atendimento';
      $('procModalRecord').innerHTML = procRecordHtml(d);
      loadProcedures();
      return;
    }
  }
}
function closeProcedure() {
  const modal = $('procModal');
  if (modal.classList.contains('hidden')) return;
  modal.querySelector('video')?.pause();
  modal.classList.add('hidden');
  $('procModalMedia').innerHTML = '';
  procState.modalId = null;
  procState.returnFocus?.focus?.();
}
$('procModalClose').addEventListener('click', closeProcedure);
$('procModal').addEventListener('click', async (event) => {
  if (event.target === $('procModal')) { closeProcedure(); return; }
  if (event.target.closest('[data-proc-copy]')) {
    try { await navigator.clipboard.writeText(procState.detail?.sgd_text || ''); toast('Registro copiado.', 'success'); }
    catch (_) { toast('Não foi possível copiar. Selecione o texto e copie manualmente.', 'error'); }
  }
  const open = event.target.closest('[data-open-attendance]');
  if (open) { closeProcedure(); openAttendance(open.dataset.openAttendance); }
});
document.addEventListener('keydown', (event) => { if (event.key === 'Escape') closeProcedure(); });

$('procGrid').addEventListener('change', (event) => {
  const id = event.target.dataset.selectAttendance;
  if (!id) return;
  if (event.target.checked) procState.selected.add(id); else procState.selected.delete(id);
  document.querySelectorAll(`[data-select-attendance="${CSS.escape(id)}"]`).forEach((box) => { box.checked = event.target.checked; });
  updateProcBulk();
});
function selectProcQueue(id) {
  procState.queue = id;
  procState.page = 1;
  loadProcedures();
}
$('procQueues').addEventListener('click', (event) => {
  const tab = event.target.closest('[data-proc-queue]');
  if (tab) selectProcQueue(tab.dataset.procQueue);
});
$('procGrid').addEventListener('click', (event) => {
  if (event.target.closest('.proc-check')) return;
  const more = event.target.closest('[data-proc-queue]');
  if (more) { selectProcQueue(more.dataset.procQueue); return; }
  const open = event.target.closest('[data-open-attendance]');
  const del = event.target.closest('[data-delete-attendance]');
  if (open) { openAttendance(open.dataset.openAttendance); return; }
  if (del) {
    const item = procState.items.find((x) => x.id === del.dataset.deleteAttendance);
    if (item) deleteAttendance(item.id, `${procLabel(item)} (${item.author})`);
    return;
  }
  const card = event.target.closest('[data-proc-card]');
  if (card) openProcedure(card.dataset.procCard);
});
$('procGrid').addEventListener('keydown', (event) => {
  const card = event.target.closest?.('[data-proc-card]');
  if (card && event.target === card && (event.key === 'Enter' || event.key === ' ')) { event.preventDefault(); openProcedure(card.dataset.procCard); }
});
$('procSelectAll').addEventListener('click', () => {
  const all = procState.selected.size === procState.items.length;
  procState.selected = new Set(all ? [] : procState.items.map((item) => item.id));
  document.querySelectorAll('[data-select-attendance]').forEach((box) => { box.checked = !all; });
  updateProcBulk();
});
$('procSearch').addEventListener('input', () => {
  clearTimeout(procState.timer);
  procState.timer = setTimeout(() => {
    procState.q = $('procSearch').value.trim();
    procState.page = 1;
    loadProcedures();
  }, 350);
});
$('procModule').addEventListener('change', () => {
  procState.module = $('procModule').value;
  procState.page = 1;
  loadProcedures();
});
$('procPrev').addEventListener('click', () => { if (procState.page > 1) { procState.page -= 1; loadProcedures(); } });
$('procNext').addEventListener('click', () => { procState.page += 1; loadProcedures(); });
$('refreshProcedures').addEventListener('click', loadProcedures);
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
  const total = procState.overall || 0;
  if (!total || procState.queue || procState.q) return;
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
    state.serverAiPromise = null;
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
    if (data.ai_running && !data.sgd_text) waitServerAi(data.id);
  } catch (error) { toast(error.message, 'error'); }
}
