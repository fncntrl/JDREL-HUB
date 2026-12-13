// Base de procedimentos por módulo e importação de módulos da Central.

// ---- Base de procedimentos por módulo ----
const KB_MODULE_ICONS = { 14: '🛠', 13: '👥', 2: '🧾', 1: '📊', 23: '🌐', 28: '🗂', 29: '💬', 0: '📁' };
const kbState = { moduleId: null, moduleName: '', page: 1, q: '', modules: [], timer: null };
function fmtCount(n) { return Number(n || 0).toLocaleString('pt-BR'); }
function articleCardHtml(item) {
  const url = safeHttpUrl(item.url);
  const code = item.code ? `<span class="article-code">#${escapeHtml(item.code)}</span>` : '';
  const module = item.module ? `<span class="module-tag">${escapeHtml(item.module)}</span>` : `<span class="article-source">${escapeHtml(item.source_name || '')}</span>`;
  return `<article class="article-card"><div class="article-card-head"><b>${code}${escapeHtml(item.title)}</b>${module}</div>${url ? `<a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">Abrir na Central ↗</a>` : '<span class="article-source">Sem link cadastrado</span>'}</article>`;
}
async function loadKnowledgePage() {
  try {
    const data = await api('/api/knowledge/modules');
    kbState.modules = data.items;
    $('kbTotal').textContent = `${fmtCount(data.total)} artigo${data.total === 1 ? '' : 's'}`;
    $('kbModules').innerHTML = data.items.length ? data.items.map((m) => `<button type="button" class="kb-module-card" data-kb-module="${m.module_id}"><span class="kb-module-icon">${KB_MODULE_ICONS[m.module_id] || '📘'}</span><span class="kb-module-text"><small>${m.module_id ? 'MÓDULO' : 'SEM CLASSIFICAÇÃO'}</small><b>${m.module_id ? `Módulo ${escapeHtml(m.module)}` : escapeHtml(m.module)}</b><span>${fmtCount(m.count)} artigo${m.count === 1 ? '' : 's'}</span></span><span class="kb-module-arrow">›</span></button>`).join('') : '<div class="knowledge-empty">Ainda não existem artigos na base. Um administrador pode importar módulos da Central pelo Painel do Administrador › Base de procedimentos.</div>';
    if (kbState.moduleId !== null || kbState.q) await loadKbArticles(); else showKbModules();
  } catch (error) { $('kbModules').innerHTML = `<div class="knowledge-empty">${escapeHtml(error.message)}</div>`; }
}
function showKbModules() {
  kbState.moduleId = null; kbState.q = ''; kbState.page = 1;
  $('kbSearch').value = '';
  $('kbSearch').placeholder = 'Pesquisar artigos em todos os módulos…';
  $('kbModules').classList.remove('hidden');
  $('kbModuleView').classList.add('hidden');
}
async function loadKbArticles() {
  $('kbModules').classList.add('hidden');
  $('kbModuleView').classList.remove('hidden');
  const inModule = kbState.moduleId !== null;
  $('kbModuleTitle').textContent = inModule ? (kbState.moduleId ? `Módulo ${kbState.moduleName}` : kbState.moduleName) : 'Resultados em todos os módulos';
  $('kbSearch').placeholder = inModule ? `Pesquisar em ${kbState.moduleId ? `Módulo ${kbState.moduleName}` : kbState.moduleName}…` : 'Pesquisar artigos em todos os módulos…';
  const params = new URLSearchParams({ page: String(kbState.page) });
  if (inModule) params.set('module_id', String(kbState.moduleId));
  if (kbState.q) params.set('q', kbState.q);
  $('knowledgePageList').innerHTML = '<div class="loading-line">Carregando artigos…</div>';
  try {
    const data = await api(`/api/knowledge?${params}`);
    const pages = Math.max(1, Math.ceil(data.total / data.per_page));
    $('kbModuleCount').textContent = `${fmtCount(data.total)} artigo${data.total === 1 ? '' : 's'}${kbState.q ? ' encontrados' : ''}`;
    $('knowledgePageList').innerHTML = data.items.length ? data.items.map(articleCardHtml).join('') : `<div class="knowledge-empty">${kbState.q ? 'Nenhum artigo encontrado para essa pesquisa.' : 'Nenhum artigo neste módulo.'}</div>`;
    $('kbPager').classList.toggle('hidden', pages <= 1);
    $('kbPageInfo').textContent = `Página ${kbState.page} de ${pages}`;
    $('kbPrev').disabled = kbState.page <= 1;
    $('kbNext').disabled = kbState.page >= pages;
  } catch (error) { $('knowledgePageList').innerHTML = `<div class="knowledge-empty">${escapeHtml(error.message)}</div>`; }
}
$('kbModules').addEventListener('click', (event) => {
  const card = event.target.closest('[data-kb-module]');
  if (!card) return;
  const id = Number(card.dataset.kbModule);
  const mod = kbState.modules.find((m) => m.module_id === id);
  Object.assign(kbState, { moduleId: id, moduleName: mod ? mod.module : '', page: 1, q: '' });
  $('kbSearch').value = '';
  loadKbArticles();
});
$('kbBack').addEventListener('click', () => { showKbModules(); });
$('kbPrev').addEventListener('click', () => { if (kbState.page > 1) { kbState.page -= 1; loadKbArticles(); } });
$('kbNext').addEventListener('click', () => { kbState.page += 1; loadKbArticles(); });
$('kbSearch').addEventListener('input', () => {
  clearTimeout(kbState.timer);
  kbState.timer = setTimeout(() => {
    kbState.q = $('kbSearch').value.trim();
    kbState.page = 1;
    if (!kbState.q && kbState.moduleId === null) { showKbModules(); return; }
    loadKbArticles();
  }, 350);
});

// ---- Painel do admin: importar módulos da Central ----
const centralModState = { items: [], running: null, timer: null };
function centralModuleRowHtml(m) {
  const running = centralModState.running === m.module_id;
  const pct = m.total ? Math.min(100, Math.round((m.imported / m.total) * 100)) : 0;
  let status = m.local_count ? `${fmtCount(m.local_count)} artigos na base` : 'Ainda não importado';
  if (m.finished_at && m.status === 'done') status += ` · atualizado em ${new Date(m.finished_at).toLocaleString('pt-BR', { dateStyle: 'short', timeStyle: 'short' })}`;
  const progress = running ? `<div class="central-progress"><i style="width:${pct}%"></i></div><small class="central-progress-text">Importando… ${fmtCount(m.imported)} de ${m.total ? fmtCount(m.total) : '?'} artigos</small>` : '';
  const error = !running && m.status === 'error' && m.error ? `<small class="central-module-error">${escapeHtml(m.error)}</small>` : '';
  const label = m.local_count ? 'Atualizar' : 'Importar';
  const remove = m.local_count && !running ? `<button type="button" class="btn btn-quiet btn-mini btn-danger-quiet" data-central-remove="${m.module_id}">Remover</button>` : '';
  return `<div class="central-module-row ${running ? 'is-running' : ''}"><span class="kb-module-icon">${KB_MODULE_ICONS[m.module_id] || '📘'}</span><div class="central-module-info"><b>Módulo ${escapeHtml(m.module)}</b><small>${status}</small>${progress}${error}</div><div class="central-module-actions">${remove}<button type="button" class="btn ${m.local_count ? 'btn-quiet' : 'btn-secondary'} btn-mini" data-central-import="${m.module_id}" ${centralModState.running !== null ? 'disabled' : ''}>${running ? 'Importando…' : label}</button></div></div>`;
}
function renderCentralModules() {
  const shown = centralModState.items.filter((m) => m.featured || m.local_count || centralModState.running === m.module_id);
  $('centralModulesList').innerHTML = shown.map(centralModuleRowHtml).join('');
  const others = centralModState.items.filter((m) => !shown.includes(m));
  $('centralOtherModule').innerHTML = others.length ? `<option value="">Outros módulos…</option>${others.map((m) => `<option value="${m.module_id}">${escapeHtml(m.module)}</option>`).join('')}` : '<option value="">Todos os módulos já aparecem acima</option>';
  $('centralOtherImport').disabled = centralModState.running !== null || !others.length;
  const current = centralModState.items.find((m) => m.module_id === centralModState.running);
  $('centralModulesRunning').textContent = current ? `Importando Módulo ${current.module}…` : '';
}
async function loadCentralModules() {
  clearTimeout(centralModState.timer);
  try {
    const wasRunning = centralModState.running;
    const data = await api('/api/admin/central/modules');
    centralModState.items = data.items;
    centralModState.running = data.running;
    renderCentralModules();
    if (wasRunning !== null && data.running === null) {
      const done = data.items.find((m) => m.module_id === wasRunning);
      if (done?.status === 'done') toast(`Módulo ${done.module} importado: ${fmtCount(done.imported)} artigos.`, 'success');
      else if (done?.status === 'error') toast(`Falha ao importar o módulo ${done.module}: ${done.error}`, 'error');
      loadSettings();
    }
  } catch (error) { $('centralModulesList').innerHTML = `<div class="knowledge-empty">${escapeHtml(error.message)}</div>`; return; }
  const visible = !$('adminView').classList.contains('hidden') && state.adminTab === 'knowledge';
  if (centralModState.running !== null && visible) centralModState.timer = setTimeout(loadCentralModules, 2000);
}
async function startCentralImport(moduleId) {
  const mod = centralModState.items.find((m) => m.module_id === moduleId);
  if (!mod) return;
  try {
    await api(`/api/admin/central/modules/${moduleId}/import`, { method: 'POST' });
    toast(`Importação do Módulo ${mod.module} iniciada. Pode continuar usando o site.`, 'success');
  } catch (error) { toast(error.message, 'error'); }
  await loadCentralModules();
}
$('centralModulesList').addEventListener('click', async (event) => {
  const imp = event.target.closest('[data-central-import]');
  if (imp) { startCentralImport(Number(imp.dataset.centralImport)); return; }
  const rem = event.target.closest('[data-central-remove]');
  if (!rem) return;
  const mod = centralModState.items.find((m) => m.module_id === Number(rem.dataset.centralRemove));
  if (!mod || !confirm(`Remover os ${fmtCount(mod.local_count)} artigos do Módulo ${mod.module} da base local? Eles podem ser importados de novo depois.`)) return;
  try {
    const result = await api(`/api/admin/central/modules/${mod.module_id}/docs`, { method: 'DELETE' });
    toast(`${fmtCount(result.deleted)} artigos removidos.`, 'success');
  } catch (error) { toast(error.message, 'error'); }
  await loadCentralModules();
  loadSettings();
});
$('centralOtherImport').addEventListener('click', () => {
  const id = Number($('centralOtherModule').value);
  if (id) startCentralImport(id);
});
