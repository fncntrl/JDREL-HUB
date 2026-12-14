// Boas-vindas do primeiro acesso: passo a passo de como usar o site, a
// escolha das filas e, por último, o aviso de que o sistema está em testes.
// Também pode ser revisto em "Manual & Guia" (aí sem o passo das filas).

const ONBOARD_STEPS = [
  {
    icon: '👋',
    title: (name) => `Boas-vindas ao JDREL HUB${name ? `, ${name}` : ''}!`,
    text: 'Em poucos passos você vê como registrar atendimentos com a ajuda da IA: o site grava a tela e a conversa, transcreve tudo e escreve o registro do SGD para você revisar.',
  },
  {
    icon: '▶',
    title: () => 'Inicie o atendimento',
    text: 'Em <b>Suporte IA Web</b>, clique em <b>Iniciar atendimento</b> e escolha a janela ou a tela onde está o atendimento (por exemplo, o GoTo). Marque <b>Compartilhar áudio</b> e permita o microfone: o site separa a fala do cliente e a sua.',
  },
  {
    icon: '✦',
    title: () => 'Encerre e revise o registro',
    text: 'Ao terminar, clique em <b>Encerrar</b>. A IA analisa a conversa e a tela, procura o procedimento na Central de Soluções e gera o <b>registro SGD</b>. Revise, ajuste com <b>Mais curto</b> ou <b>Mais didático</b> e copie para o SGD.',
  },
  {
    icon: '▣',
    title: () => 'Consulte a Base de Procedimentos',
    text: 'Todo atendimento encerrado vai para a <b>Base de Procedimentos</b>, em cards, com a gravação da tela e o registro. Pesquise para ver como alguém da equipe resolveu um caso parecido.',
  },
];
// Último passo: o sistema ainda está em testes e a quem avisar sobre erros.
const BETA_STEP_HTML = `<div class="onboard-icon">🧪</div><h2 id="onboardTitle">O sistema está em fase de testes</h2>
  <p>O JDREL HUB ainda está sendo testado pela equipe. Alguma coisa pode não funcionar como deveria.</p>
  <div class="onboard-beta"><b>Encontrou um erro ou bug?</b><p>Avise o <b>Giovani Filho</b> ou o <b>Gustavo Ferro</b>. Se puder, conte o que estava fazendo, o horário e mande um print da tela.</p></div>
  <p class="onboard-beta-note">Exemplos: o registro não foi gerado, a gravação parou, o áudio não foi captado, um texto saiu errado ou a tela travou.</p>`;
const onboardState = { step: 0, firstRun: false, queues: [], selected: new Set(), saving: false, saved: false };

// Passos: tutorial, filas (só no primeiro acesso) e o aviso de testes.
function onboardTotal() { return ONBOARD_STEPS.length + (onboardState.firstRun ? 1 : 0) + 1; }
function onboardName() { return (state.user?.full_name || '').split(' ')[0]; }

function renderOnboarding() {
  const { step, firstRun } = onboardState;
  const total = onboardTotal();
  const isQueueStep = firstRun && step === ONBOARD_STEPS.length;
  const isBetaStep = step === total - 1;
  $('onboardDots').innerHTML = Array.from({ length: total }, (_, i) => `<i class="${i === step ? 'is-active' : i < step ? 'is-done' : ''}"></i>`).join('');
  if (isQueueStep) {
    const list = onboardState.queues.length
      ? `<div class="onboard-queues" role="group" aria-label="Filas">${onboardState.queues.map((q) => `<label class="onboard-queue ${onboardState.selected.has(q.id) ? 'is-checked' : ''}"><input type="checkbox" value="${escapeHtml(q.id)}" ${onboardState.selected.has(q.id) ? 'checked' : ''}/><span>${escapeHtml(q.name)}</span></label>`).join('')}</div>`
      : '<div class="knowledge-empty">Ainda não há filas cadastradas. Um administrador vai incluir você na fila certa depois.</div>';
    $('onboardStep').innerHTML = `<div class="onboard-icon">☰</div><h2 id="onboardTitle">De qual fila você faz parte?</h2><p>Escolha a fila (ou as filas) de atendimento em que você trabalha. Os seus atendimentos aparecem nessa fila na Base de Procedimentos.</p>${onboardState.queues.length ? `<p class="onboard-required ${onboardState.selected.size ? 'is-ok' : ''}">${onboardState.selected.size ? `✓ ${onboardState.selected.size} fila${onboardState.selected.size === 1 ? '' : 's'} escolhida${onboardState.selected.size === 1 ? '' : 's'}` : 'Obrigatório: marque pelo menos uma fila para concluir.'}</p>` : ''}${list}<div id="onboardError" class="form-error hidden"></div>`;
  } else if (isBetaStep) {
    $('onboardStep').innerHTML = BETA_STEP_HTML;
  } else {
    const s = ONBOARD_STEPS[step];
    $('onboardStep').innerHTML = `<div class="onboard-icon">${s.icon}</div><h2 id="onboardTitle">${escapeHtml(s.title(onboardName()))}</h2><p>${s.text}</p>`;
  }
  // Filas já salvas: não volta mais para elas.
  $('onboardBack').classList.toggle('invisible', step === 0 || (isBetaStep && onboardState.saved));
  $('onboardSkip').classList.toggle('hidden', !firstRun || step >= ONBOARD_STEPS.length);
  $('onboardClose').classList.toggle('hidden', firstRun);
  $('onboardNext').textContent = isBetaStep ? 'Entendi, vamos começar' : isQueueStep ? 'Salvar e continuar' : 'Próximo';
  $('onboardNext').disabled = onboardState.saving || (isQueueStep && onboardState.queues.length > 0 && !onboardState.selected.size);
}

async function openOnboarding({ firstRun = false } = {}) {
  Object.assign(onboardState, { step: 0, firstRun, queues: [], selected: new Set(), saving: false, saved: false, savedQueues: [] });
  if (firstRun) {
    try {
      const data = await api('/api/onboarding');
      if (!data.needs_onboarding) { state.user.needs_onboarding = false; return; }
      onboardState.queues = data.queues;
      onboardState.selected = new Set(data.selected);
    } catch (_) { /* sem a lista, o passo das filas mostra o aviso */ }
  }
  renderOnboarding();
  $('onboardModal').classList.remove('hidden');
  $('onboardNext').focus();
}
function closeOnboarding() {
  $('onboardModal').classList.add('hidden');
}
async function finishOnboarding() {
  onboardState.saving = true;
  renderOnboarding();
  try {
    const result = await api('/api/onboarding', { method: 'POST', body: { queue_ids: [...onboardState.selected] } });
    state.user.needs_onboarding = false;
    Object.assign(onboardState, { saving: false, saved: true, savedQueues: result.queues || [] });
    onboardState.step += 1; // aviso de que o sistema está em testes
    renderOnboarding();
    $('onboardNext').focus();
  } catch (error) {
    onboardState.saving = false;
    renderOnboarding();
    const box = $('onboardError');
    if (box) { box.textContent = error.message; box.classList.remove('hidden'); } else toast(error.message, 'error');
  }
}
$('onboardNext').addEventListener('click', () => {
  const { step, firstRun, saved } = onboardState;
  const last = step === onboardTotal() - 1;
  // No primeiro acesso, sair do passo das filas salva a escolha.
  if (firstRun && !saved && step === ONBOARD_STEPS.length) { finishOnboarding(); return; }
  if (!last) { onboardState.step += 1; renderOnboarding(); return; }
  closeOnboarding();
  if (firstRun) {
    const queues = onboardState.savedQueues || [];
    toast(queues.length ? `Tudo pronto! Fila: ${queues.join(', ')}.` : 'Tudo pronto! Bom trabalho.', 'success');
  }
});
$('onboardBack').addEventListener('click', () => { if (onboardState.step > 0) { onboardState.step -= 1; renderOnboarding(); } });
// "Pular apresentação" vai para a escolha das filas (que é obrigatória).
$('onboardSkip').addEventListener('click', () => { onboardState.step = ONBOARD_STEPS.length; renderOnboarding(); });
$('onboardClose').addEventListener('click', closeOnboarding);
$('onboardStep').addEventListener('change', (event) => {
  const box = event.target;
  if (box.type !== 'checkbox') return;
  if (box.checked) onboardState.selected.add(box.value); else onboardState.selected.delete(box.value);
  box.closest('.onboard-queue').classList.toggle('is-checked', box.checked);
  renderOnboarding();
});
document.addEventListener('keydown', (event) => {
  // No primeiro acesso a janela só fecha ao concluir; revendo o tutorial, Esc fecha.
  if (event.key === 'Escape' && !onboardState.firstRun && !$('onboardModal').classList.contains('hidden')) closeOnboarding();
});
$('guideTutorialBtn').addEventListener('click', () => openOnboarding());
