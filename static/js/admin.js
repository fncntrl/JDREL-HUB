// Painel do administrador: usuários, perfis e filas.

// ============================================================
// Painel do Administrador
// ============================================================
Object.assign(state, { adminTab: 'users', adminUsers: [], adminQueues: [], adminModules: [], editingQueueModules: null, adminProfiles: [], userFilter: 'all', adminTimer: null, editingUserId: null });

// Atualização automática (quem está online): a cada 15 s enquanto o painel
// está aberto e à vista, mesmo que o admin só esteja olhando. Para só depois
// de 1 hora sem nenhum uso (painel esquecido aberto, para o servidor poder
// dormir); qualquer clique, tecla ou movimento do mouse retoma na hora.
const ADMIN_REFRESH_MS = 15000;
const ADMIN_WATCH_MS = 60 * 60 * 1000;
function adminWatching() {
  return Boolean(state.adminTimer) && document.visibilityState === 'visible'
    && Date.now() - presence.lastActivity < ADMIN_WATCH_MS;
}
function stopAdminRefresh() {
  if (state.adminTimer) clearInterval(state.adminTimer);
  state.adminTimer = null;
  state.adminPaused = false;
}
function adminRefreshTick() {
  if (adminWatching()) loadAdminUsers(true);
  else if (document.visibilityState === 'visible' && !state.adminPaused) {
    state.adminPaused = true;
    $('usersUpdated').textContent = 'Atualização automática pausada (painel sem uso há 1 hora) · mexa no mouse para retomar';
  }
}
function resumeAdminRefresh() {
  if (!state.adminTimer) return;
  // Voltou para o painel (aba à vista de novo ou depois de pausado): atualiza já.
  if (state.adminPaused || Date.now() - (state.adminLoadedAt || 0) > ADMIN_REFRESH_MS) {
    state.adminPaused = false;
    loadAdminUsers(true);
  }
}
function openAdmin() {
  setAdminTab(state.adminTab || 'users');
  loadAdminData();
  stopAdminRefresh();
  state.adminTimer = setInterval(adminRefreshTick, ADMIN_REFRESH_MS);
}
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') resumeAdminRefresh(); });
['pointerdown', 'keydown'].forEach((type) => document.addEventListener(type, () => { if (state.adminPaused) resumeAdminRefresh(); }, { passive: true, capture: true }));
document.addEventListener('pointermove', () => { if (state.adminPaused) resumeAdminRefresh(); }, { passive: true });
function setAdminTab(tab) {
  state.adminTab = tab;
  document.querySelectorAll('.admin-tab').forEach((el) => el.classList.toggle('active', el.dataset.adminTab === tab));
  document.querySelectorAll('.admin-pane').forEach((el) => el.classList.toggle('hidden', el.dataset.adminPane !== tab));
  if (tab === 'integrations' || tab === 'knowledge') loadSettings();
  if (tab === 'knowledge') { loadCentralModules(); loadKnowledgePage(); }
}
document.querySelectorAll('.admin-tab').forEach((el) => el.addEventListener('click', () => setAdminTab(el.dataset.adminTab)));

async function loadAdminData() {
  await Promise.all([loadAdminQueues(), loadAdminProfiles()]);
  await loadAdminUsers();
}
async function loadAdminProfiles() {
  try {
    const data = await api('/api/admin/profiles');
    state.adminProfiles = data.items;
    renderProfileOptions('newProfile', $('newProfile').value || 'tecnico');
    if (state.editingUserId) renderProfileOptions('editProfile', $('editProfile').value);
    renderProfiles();
  } catch (error) { toast(error.message, 'error'); }
}
function accessLabel(access) { return access === 'admin' ? 'acesso de administrador' : 'acesso de técnico'; }
function renderProfileOptions(selectId, selected, adminOnly = false) {
  const select = $(selectId);
  select.innerHTML = state.adminProfiles.map((p) => `<option value="${escapeHtml(p.id)}" ${adminOnly && p.access !== 'admin' ? 'disabled' : ''}>${escapeHtml(p.name)}${p.builtin ? '' : ` (${accessLabel(p.access)})`}</option>`).join('');
  if (selected && state.adminProfiles.some((p) => p.id === selected)) select.value = selected;
}
function renderProfiles() {
  $('profilesList').innerHTML = state.adminProfiles.map((p) => {
    const members = state.adminUsers.filter((u) => u.profile_id === p.id);
    const names = members.map((u) => `<span class="queue-member ${u.online ? 'is-online' : ''}"><i></i>${escapeHtml(u.full_name || u.username)}</span>`).join('');
    const access = `<select class="plain-select" data-profile-access="${escapeHtml(p.id)}" ${p.builtin ? 'disabled title="O nível dos perfis padrão é fixo"' : ''}><option value="tecnico" ${p.access === 'tecnico' ? 'selected' : ''}>Acesso de técnico</option><option value="admin" ${p.access === 'admin' ? 'selected' : ''}>Acesso de administrador</option></select>`;
    const actions = p.builtin
      ? '<span class="me-tag">padrão</span>'
      : `<button type="button" class="btn btn-quiet btn-mini" data-rename-profile="${escapeHtml(p.id)}">Renomear</button><button type="button" class="btn btn-quiet btn-mini btn-danger-quiet" data-delete-profile="${escapeHtml(p.id)}">Excluir</button>`;
    return `<div class="queue-row"><div class="queue-row-head"><span class="role-tag ${p.access === 'admin' ? 'role-admin' : ''}">${escapeHtml(p.name)}</span>${access}<span class="source-count">${p.member_count} usuário${p.member_count === 1 ? '' : 's'}</span><span class="queue-actions">${actions}</span></div><div class="queue-members">${names || '<span class="muted">Nenhum usuário com este perfil.</span>'}</div></div>`;
  }).join('');
}
async function saveProfile(profile, changes) {
  try {
    await api(`/api/admin/profiles/${encodeURIComponent(profile.id)}`, { method: 'PUT', body: { name: profile.name, access: profile.access, ...changes } });
    toast('Perfil atualizado.', 'success');
  } catch (error) { toast(error.message, 'error'); }
  await loadAdminData();
}
$('profilesList').addEventListener('change', (event) => {
  const select = event.target.closest('[data-profile-access]');
  const profile = state.adminProfiles.find((p) => p.id === select?.dataset.profileAccess);
  if (!profile) return;
  if (profile.member_count && !confirm(`Mudar "${profile.name}" para ${accessLabel(select.value)}? Isso vale para os ${profile.member_count} usuário(s) com este perfil.`)) { select.value = profile.access; return; }
  saveProfile(profile, { access: select.value });
});
$('profilesList').addEventListener('click', async (event) => {
  const renameBtn = event.target.closest('[data-rename-profile]');
  const deleteBtn = event.target.closest('[data-delete-profile]');
  const id = renameBtn?.dataset.renameProfile || deleteBtn?.dataset.deleteProfile;
  const profile = state.adminProfiles.find((p) => p.id === id);
  if (!profile) return;
  if (renameBtn) {
    const name = prompt('Novo nome do perfil:', profile.name);
    if (name && name.trim() !== profile.name) saveProfile(profile, { name });
    return;
  }
  const base = profile.access === 'admin' ? 'Administrador' : 'Técnico';
  const warn = profile.member_count ? ` ${profile.member_count} usuário(s) passarão para o perfil ${base}.` : '';
  if (!confirm(`Excluir o perfil "${profile.name}"?${warn}`)) return;
  try {
    await api(`/api/admin/profiles/${encodeURIComponent(id)}`, { method: 'DELETE' });
    toast('Perfil excluído.', 'success');
  } catch (error) { toast(error.message, 'error'); }
  await loadAdminData();
});
$('profileForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  $('profileMessage').textContent = '';
  try {
    const result = await api('/api/admin/profiles', { method: 'POST', body: { name: $('profileName').value, access: $('profileAccess').value } });
    $('profileName').value = '';
    await loadAdminData();
    toast(`Perfil ${result.name} criado.`, 'success');
  } catch (error) { $('profileMessage').textContent = error.message; toast(error.message, 'error'); }
});

// Criação rápida de fila/perfil dentro dos formulários de usuário
document.addEventListener('click', (event) => {
  const toggle = event.target.closest('[data-toggle-create]');
  if (!toggle) return;
  const box = $(toggle.dataset.toggleCreate);
  box.classList.toggle('hidden');
  if (!box.classList.contains('hidden')) box.querySelector('input').focus();
  else box.querySelector('input').value = '';
});
async function inlineCreate(box) {
  const input = box.querySelector('input');
  const name = input.value.trim();
  if (!name) { input.focus(); return; }
  const button = box.querySelector('[data-inline-create]');
  button.disabled = true;
  try {
    if (box.dataset.create === 'queue') {
      const keep = { newQueues: checkedQueues('newQueues'), editQueues: checkedQueues('editQueues') };
      const result = await api('/api/admin/queues', { method: 'POST', body: { name } });
      keep[box.dataset.target].push(result.id);
      await loadAdminQueues();
      renderQueueChecks('newQueues', keep.newQueues);
      if (state.editingUserId) renderQueueChecks('editQueues', keep.editQueues);
      toast(`Fila ${result.name} criada e marcada.`, 'success');
    } else {
      const access = box.querySelector('[data-access]').value;
      const result = await api('/api/admin/profiles', { method: 'POST', body: { name, access } });
      const keepNew = $('newProfile').value;
      const keepEdit = $('editProfile').value;
      await loadAdminProfiles();
      renderProfileOptions('newProfile', box.dataset.target === 'newProfile' ? result.id : keepNew);
      const me = state.adminUsers.find((u) => u.id === state.editingUserId)?.is_me;
      if (state.editingUserId) renderProfileOptions('editProfile', box.dataset.target === 'editProfile' ? result.id : keepEdit, me);
      box.classList.add('hidden');
      toast(`Perfil ${result.name} criado e selecionado.`, 'success');
    }
    input.value = '';
    renderAdminStats();
  } catch (error) { toast(error.message, 'error'); }
  finally { button.disabled = false; }
}
document.querySelectorAll('.inline-create').forEach((box) => {
  box.querySelector('[data-inline-create]').addEventListener('click', () => inlineCreate(box));
  // Enter cria a fila/perfil em vez de enviar o formulário do usuário.
  box.querySelector('input').addEventListener('keydown', (event) => {
    if (event.key === 'Enter') { event.preventDefault(); inlineCreate(box); }
  });
});
async function loadAdminUsers(silent = false) {
  try {
    const data = await api('/api/admin/users');
    state.adminUsers = data.items;
    renderAdminStats();
    renderUsersTable();
    // Não redesenha as filas com o editor de módulos aberto (perderia as marcações).
    if (!state.editingQueueModules) renderQueues();
    renderProfiles();
    setNavOnline(data.online_count);
    state.adminLoadedAt = Date.now();
    if (!state.adminPaused) $('usersUpdated').textContent = `Atualizado às ${new Date().toLocaleTimeString('pt-BR', { hour: '2-digit', minute: '2-digit', second: '2-digit' })}`;
  } catch (error) { if (!silent) toast(error.message, 'error'); }
}
async function loadAdminQueues() {
  try {
    const data = await api('/api/admin/queues');
    state.adminQueues = data.items;
    state.adminModules = data.modules || [];
    renderQueues();
    renderQueueFilter();
    renderQueueChecks('newQueues', checkedQueues('newQueues'));
    renderAdminStats();
  } catch (error) { toast(error.message, 'error'); }
}

function renderAdminStats() {
  const users = state.adminUsers;
  const active = users.filter((u) => u.active);
  $('statUsers').textContent = users.length;
  $('statUsersDetail').textContent = users.length - active.length ? `${active.length} ativos · ${users.length - active.length} desativados` : 'todos ativos';
  $('statOnline').textContent = users.filter((u) => u.online).length;
  $('statTechs').textContent = active.filter((u) => u.role === 'tecnico').length;
  const admins = active.filter((u) => u.role === 'admin').length;
  $('statAdmins').textContent = `${admins} administrador${admins === 1 ? '' : 'es'}`;
  $('statQueues').textContent = state.adminQueues.length;
}

function fmtRelative(iso) {
  if (!iso) return 'nunca acessou';
  const diff = (Date.now() - new Date(iso).getTime()) / 1000;
  if (diff < 90) return 'visto agora há pouco';
  if (diff < 3600) return `visto há ${Math.round(diff / 60)} min`;
  if (diff < 86400) return `visto há ${Math.round(diff / 3600)} h`;
  if (diff < 172800) return 'visto ontem';
  return `visto em ${new Date(iso).toLocaleDateString('pt-BR')}`;
}
function fmtDate(iso) { return iso ? new Date(iso).toLocaleDateString('pt-BR') : '—'; }
function initials(user) {
  const base = (user.full_name || user.username).trim();
  const parts = base.split(/\s+/);
  return ((parts[0]?.[0] || '') + (parts.length > 1 ? parts[parts.length - 1][0] : (parts[0]?.[1] || ''))).toUpperCase();
}

function renderQueueFilter() {
  const select = $('userQueueFilter');
  const current = select.value;
  select.innerHTML = '<option value="">Todas as filas</option><option value="__none">Sem fila</option>'
    + state.adminQueues.map((q) => `<option value="${escapeHtml(q.id)}">Fila: ${escapeHtml(q.name)}</option>`).join('');
  select.value = [...select.options].some((o) => o.value === current) ? current : '';
}
$('userQueueFilter').addEventListener('change', renderUsersTable);
function renderUsersTable() {
  const term = $('userSearch').value.trim().toLowerCase();
  const filter = state.userFilter;
  const queueFilter = $('userQueueFilter').value;
  const rows = state.adminUsers.filter((u) => {
    if (queueFilter === '__none' && u.queues.length) return false;
    if (queueFilter && queueFilter !== '__none' && !u.queues.some((q) => q.id === queueFilter)) return false;
    if (term && !`${u.username} ${u.email} ${u.full_name} ${u.profile_name}`.toLowerCase().includes(term)) return false;
    if (filter === 'online') return u.online;
    if (filter === 'offline') return u.active && !u.online;
    if (filter === 'inactive') return !u.active;
    if (filter === 'tecnico' || filter === 'admin') return u.role === filter;
    return true;
  });
  if (!rows.length) {
    $('usersTableBody').innerHTML = '<tr><td colspan="7" class="users-empty">Nenhum usuário encontrado com esse filtro.</td></tr>';
    return;
  }
  $('usersTableBody').innerHTML = rows.map((u) => {
    const status = !u.active
      ? '<span class="presence presence-off-account"><i></i>Desativado</span>'
      : !u.email_verified
        ? '<span class="presence presence-pending" title="Cadastrou-se mas ainda não abriu o link enviado por e-mail"><i></i>Aguardando confirmação</span>'
      : u.online
        ? '<span class="presence presence-on"><i></i>Online</span>'
        : `<span class="presence presence-off"><i></i>Offline</span><small>${escapeHtml(fmtRelative(u.last_seen_at))}</small>`;
    const queues = u.queues.length
      ? u.queues.map((q) => `<span class="queue-chip">${escapeHtml(q.name)}</span>`).join('')
      : '<span class="muted">Nenhuma fila</span>';
    return `<tr class="${u.active ? '' : 'row-inactive'}">
      <td class="status-cell">${status}</td>
      <td><div class="user-cell"><span class="user-avatar small">${escapeHtml(initials(u))}</span><div><b>${escapeHtml(u.full_name || u.username)}${u.is_me ? ' <span class="me-tag">você</span>' : ''}</b><small>${escapeHtml(u.email || `@${u.username} · sem e-mail`)}${u.google_linked ? ' · Google' : ''}</small></div></div></td>
      <td><span class="role-tag ${u.role === 'admin' ? 'role-admin' : ''}" title="${u.role === 'admin' ? 'Acesso de administrador' : 'Acesso de técnico'}">${escapeHtml(u.profile_name)}</span></td>
      <td><div class="queue-chips">${queues}</div></td>
      <td class="num">${u.attendance_count}</td>
      <td>${fmtDate(u.created_at)}</td>
      <td class="actions"><button type="button" class="btn btn-quiet btn-mini" data-edit-user="${escapeHtml(u.id)}">Editar</button></td>
    </tr>`;
  }).join('');
}
$('usersTableBody').addEventListener('click', (event) => {
  const btn = event.target.closest('[data-edit-user]');
  if (btn) openUserModal(btn.dataset.editUser);
});
$('userSearch').addEventListener('input', renderUsersTable);
$('userFilter').addEventListener('click', (event) => {
  const chip = event.target.closest('[data-filter]');
  if (!chip) return;
  state.userFilter = chip.dataset.filter;
  document.querySelectorAll('#userFilter .filter-chip').forEach((el) => el.classList.toggle('active', el === chip));
  renderUsersTable();
});

function checkedQueues(containerId) {
  return [...$(containerId).querySelectorAll('input[type=checkbox]:checked')].map((el) => el.value);
}
function renderQueueChecks(containerId, selected = []) {
  if (!state.adminQueues.length) {
    $(containerId).innerHTML = '<span class="muted">Nenhuma fila cadastrada. Crie as filas na aba <b>Filas</b>.</span>';
    return;
  }
  $(containerId).innerHTML = state.adminQueues.map((q) => `<label class="queue-check"><input type="checkbox" value="${escapeHtml(q.id)}" ${selected.includes(q.id) ? 'checked' : ''}/> ${escapeHtml(q.name)}</label>`).join('');
}

// Novo usuário
function toggleNewUser(show) {
  $('userForm').classList.toggle('hidden', !show);
  $('newUserToggle').classList.toggle('hidden', show);
  if (show) { renderQueueChecks('newQueues'); renderProfileOptions('newProfile', 'tecnico'); $('newProfileCreate').classList.add('hidden'); $('userFormMessage').textContent = ''; $('newEmail').focus(); }
}
$('newUserToggle').addEventListener('click', () => toggleNewUser(true));
$('newUserCancel').addEventListener('click', () => { $('userForm').reset(); toggleNewUser(false); });
$('userForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  $('userFormMessage').textContent = 'Criando…';
  try {
    const result = await api('/api/admin/users/create', {
      method: 'POST', body: {
        email: $('newEmail').value.trim(), username: $('newUsername').value.trim(), full_name: $('newFullName').value, password: $('newPassword').value,
        profile_id: $('newProfile').value, queue_ids: checkedQueues('newQueues'),
      },
    });
    $('userForm').reset();
    toggleNewUser(false);
    await loadAdminData();
    toast(`Usuário ${result.email || result.username} criado.`, 'success');
  } catch (error) { $('userFormMessage').textContent = error.message; toast(error.message, 'error'); }
});

// Edição de usuário
function openUserModal(userId) {
  const user = state.adminUsers.find((u) => u.id === userId);
  if (!user) return;
  state.editingUserId = userId;
  $('userModalTitle').textContent = `Editar ${user.full_name || user.username}`;
  $('userModalInfo').textContent = `@${user.username}`;
  $('editFullName').value = user.full_name || '';
  $('editEmail').value = user.email || '';
  $('editEmailHelp').textContent = user.google_linked ? 'login do técnico · conta Google vinculada (trocar o e-mail desfaz o vínculo)' : 'login do técnico (senha ou Google)';
  renderProfileOptions('editProfile', user.profile_id || user.role, user.is_me);
  $('editProfileCreate').classList.add('hidden');
  $('editPassword').value = '';
  $('editActive').checked = user.active;
  $('editActiveLabel').textContent = user.active ? 'Ativa' : 'Desativada';
  // A própria conta não pode perder o perfil de admin nem ser desativada.
  $('editActive').disabled = user.is_me;
  // A própria conta não pode ser excluída.
  $('userDeleteBtn').classList.toggle('hidden', user.is_me);
  renderQueueChecks('editQueues', user.queues.map((q) => q.id));
  $('userEditError').classList.add('hidden');
  $('userModal').classList.remove('hidden');
  $('editFullName').focus();
}
function closeUserModal() {
  $('userModal').classList.add('hidden');
  state.editingUserId = null;
}
$('editActive').addEventListener('change', () => { $('editActiveLabel').textContent = $('editActive').checked ? 'Ativa' : 'Desativada'; });
$('userModalClose').addEventListener('click', closeUserModal);
$('userModalCancel').addEventListener('click', closeUserModal);
$('userModal').addEventListener('click', (event) => { if (event.target === $('userModal')) closeUserModal(); });
document.addEventListener('keydown', (event) => { if (event.key === 'Escape' && !$('userModal').classList.contains('hidden')) closeUserModal(); });
$('userDeleteBtn').addEventListener('click', async () => {
  const user = state.adminUsers.find((u) => u.id === state.editingUserId);
  if (!user || user.is_me) return;
  const name = user.full_name || user.email || user.username;
  const history = user.attendance_count
    ? `\n\nOs ${user.attendance_count} atendimento(s) dele continuam no Histórico, marcados como "(excluído)".`
    : '';
  if (!confirm(`Excluir ${name}?\n\nA conta sai da lista e a pessoa não consegue mais entrar. O e-mail fica livre para um novo cadastro.${history}\n\nNão é possível desfazer.`)) return;
  $('userDeleteBtn').disabled = true;
  try {
    await api(`/api/admin/users/${encodeURIComponent(user.id)}`, { method: 'DELETE' });
    closeUserModal();
    await loadAdminData();
    toast(`${name} foi excluído.`, 'success');
  } catch (error) {
    $('userEditError').textContent = error.message;
    $('userEditError').classList.remove('hidden');
  } finally { $('userDeleteBtn').disabled = false; }
});
$('userEditForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  const user = state.adminUsers.find((u) => u.id === state.editingUserId);
  if (!user) return;
  const body = { full_name: $('editFullName').value, queue_ids: checkedQueues('editQueues') };
  if ($('editEmail').value.trim().toLowerCase() !== (user.email || '')) body.email = $('editEmail').value.trim();
  body.profile_id = $('editProfile').value;
  if (!user.is_me) body.active = $('editActive').checked;
  if ($('editPassword').value) body.password = $('editPassword').value;
  if (body.active === false && user.active && !confirm(`Desativar ${user.full_name || user.username}? A pessoa será desconectada e não conseguirá entrar até ser reativada.`)) return;
  $('userEditSave').disabled = true;
  try {
    await api(`/api/admin/users/${encodeURIComponent(user.id)}`, { method: 'PATCH', body });
    closeUserModal();
    await loadAdminData();
    toast('Usuário atualizado.', 'success');
  } catch (error) {
    $('userEditError').textContent = error.message;
    $('userEditError').classList.remove('hidden');
  } finally { $('userEditSave').disabled = false; }
});

// Filas
function renderQueues() {
  if (!state.adminQueues.length) {
    $('queuesList').innerHTML = '<div class="knowledge-empty">Nenhuma fila cadastrada ainda.</div>';
    return;
  }
  $('queuesList').innerHTML = state.adminQueues.map((q) => {
    const members = state.adminUsers.filter((u) => u.queues.some((x) => x.id === q.id));
    const names = members.map((u) => `<span class="queue-member ${u.online ? 'is-online' : ''}"><i></i>${escapeHtml(u.full_name || u.username)}</span>`).join('');
    const modules = (q.modules || []).map((m) => `<span class="queue-module">${escapeHtml(m)}</span>`).join('');
    const editing = state.editingQueueModules === q.id;
    return `<div class="queue-row"><div class="queue-row-head"><b>${escapeHtml(q.name)}</b><span class="source-count">${q.member_count} participante${q.member_count === 1 ? '' : 's'}</span><span class="queue-actions"><button type="button" class="btn btn-quiet btn-mini" data-edit-modules="${escapeHtml(q.id)}">Módulos</button><button type="button" class="btn btn-quiet btn-mini" data-show-queue="${escapeHtml(q.id)}">Ver usuários</button><button type="button" class="btn btn-quiet btn-mini" data-rename-queue="${escapeHtml(q.id)}">Renomear</button><button type="button" class="btn btn-quiet btn-mini btn-danger-quiet" data-delete-queue="${escapeHtml(q.id)}">Excluir</button></span></div><div class="queue-modules"><span class="queue-modules-label">Módulos:</span>${modules || '<span class="muted">nenhum — os atendimentos entram aqui pelas filas de quem atendeu</span>'}</div>${editing ? queueModulesEditor(q) : ''}<div class="queue-members">${names || '<span class="muted">Ninguém nesta fila. Edite um usuário para incluí-lo.</span>'}</div></div>`;
  }).join('');
}
// Editor dos módulos da fila: cada módulo fica em uma fila só, então os que
// já estão em outra aparecem bloqueados com o nome dela.
function queueModulesEditor(queue) {
  const owner = {};
  state.adminQueues.forEach((q) => (q.modules || []).forEach((m) => { owner[m.toLocaleLowerCase('pt-BR')] = q; }));
  const all = [...new Set([...(state.adminModules || []), ...(queue.modules || [])])]
    .sort((a, b) => a.localeCompare(b, 'pt-BR'));
  const checks = all.map((m) => {
    const other = owner[m.toLocaleLowerCase('pt-BR')];
    const mine = other && other.id === queue.id;
    const taken = other && !mine;
    return `<label class="queue-module-check ${taken ? 'is-taken' : ''}" ${taken ? `title="Já está na fila ${escapeHtml(other.name)}"` : ''}><input type="checkbox" value="${escapeHtml(m)}" ${mine ? 'checked' : ''} ${taken ? 'disabled' : ''}/> ${escapeHtml(m)}${taken ? ` <small>(${escapeHtml(other.name)})</small>` : ''}</label>`;
  }).join('');
  return `<div class="queue-modules-editor" data-queue-editor="${escapeHtml(queue.id)}"><p class="muted">Marque os módulos atendidos por esta fila. Na Base de Procedimentos, os atendimentos desses módulos ficam só nela.</p><div class="queue-module-checks">${checks}</div><div class="queue-modules-actions"><input class="queue-module-new" maxlength="60" placeholder="Outro módulo (ex.: Onvio Messenger)" autocomplete="off"/><button type="button" class="btn btn-quiet btn-mini" data-add-module>Adicionar</button><span class="spacer"></span><button type="button" class="btn btn-quiet btn-mini" data-cancel-modules>Cancelar</button><button type="button" class="btn btn-primary btn-mini" data-save-modules="${escapeHtml(queue.id)}">Salvar módulos</button></div></div>`;
}
function addQueueModule(editor) {
  const input = editor.querySelector('.queue-module-new');
  const name = input.value.trim().replace(/\s+/g, ' ');
  if (!name) return;
  const exists = [...editor.querySelectorAll('.queue-module-check input')]
    .find((box) => box.value.toLocaleLowerCase('pt-BR') === name.toLocaleLowerCase('pt-BR'));
  if (exists) {
    if (exists.disabled) toast(`"${exists.value}" já está em outra fila.`, 'error');
    else exists.checked = true;
  } else {
    const label = document.createElement('label');
    label.className = 'queue-module-check';
    label.innerHTML = `<input type="checkbox" value="${escapeHtml(name)}" checked/> ${escapeHtml(name)}`;
    editor.querySelector('.queue-module-checks').appendChild(label);
  }
  input.value = '';
  input.focus();
}
$('queuesList').addEventListener('keydown', (event) => {
  if (event.key === 'Enter' && event.target.matches('.queue-module-new')) {
    event.preventDefault();
    addQueueModule(event.target.closest('[data-queue-editor]'));
  }
});
$('queuesList').addEventListener('click', async (event) => {
  const modulesBtn = event.target.closest('[data-edit-modules]');
  if (modulesBtn) {
    const id = modulesBtn.dataset.editModules;
    state.editingQueueModules = state.editingQueueModules === id ? null : id;
    renderQueues();
    return;
  }
  if (event.target.closest('[data-cancel-modules]')) {
    state.editingQueueModules = null;
    renderQueues();
    return;
  }
  if (event.target.closest('[data-add-module]')) {
    addQueueModule(event.target.closest('[data-queue-editor]'));
    return;
  }
  const saveBtn = event.target.closest('[data-save-modules]');
  if (saveBtn) {
    const editor = saveBtn.closest('[data-queue-editor]');
    const modules = [...editor.querySelectorAll('.queue-module-check input:checked')].map((box) => box.value);
    saveBtn.disabled = true;
    try {
      await api(`/api/admin/queues/${encodeURIComponent(saveBtn.dataset.saveModules)}/modules`, { method: 'PUT', body: { modules } });
      state.editingQueueModules = null;
      toast('Módulos da fila salvos.', 'success');
      await loadAdminQueues();
    } catch (error) {
      toast(error.message, 'error');
      saveBtn.disabled = false;
    }
    return;
  }
  const showBtn = event.target.closest('[data-show-queue]');
  if (showBtn) {
    $('userQueueFilter').value = showBtn.dataset.showQueue;
    setAdminTab('users');
    renderUsersTable();
    return;
  }
  const renameBtn = event.target.closest('[data-rename-queue]');
  const deleteBtn = event.target.closest('[data-delete-queue]');
  const id = renameBtn?.dataset.renameQueue || deleteBtn?.dataset.deleteQueue;
  const queue = state.adminQueues.find((q) => q.id === id);
  if (!queue) return;
  try {
    if (renameBtn) {
      const name = prompt('Novo nome da fila:', queue.name);
      if (!name || name.trim() === queue.name) return;
      await api(`/api/admin/queues/${encodeURIComponent(id)}`, { method: 'PUT', body: { name } });
      toast('Fila renomeada.', 'success');
    } else {
      const warn = queue.member_count ? ` ${queue.member_count} usuário(s) deixarão de participar dela.` : '';
      if (!confirm(`Excluir a fila "${queue.name}"?${warn}`)) return;
      await api(`/api/admin/queues/${encodeURIComponent(id)}`, { method: 'DELETE' });
      toast('Fila excluída.', 'success');
    }
    await loadAdminData();
  } catch (error) { toast(error.message, 'error'); }
});
$('queueForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  $('queueMessage').textContent = '';
  try {
    const result = await api('/api/admin/queues', { method: 'POST', body: { name: $('queueName').value } });
    $('queueName').value = '';
    await loadAdminData();
    toast(`Fila ${result.name} criada.`, 'success');
  } catch (error) { $('queueMessage').textContent = error.message; toast(error.message, 'error'); }
});
