// Tela de login: entrar com e-mail corporativo, criar conta, entrar com o
// Google (redirecionamento) e recuperar a senha por e-mail.

const authConfig = { loaded: null, emailDomain: 'jdrel.com.br', googleEnabled: false };

// Mensagens da volta do Google (?auth_error=...).
const AUTH_ERRORS = {
  google_off: 'O login com o Google ainda não foi configurado pelo administrador. Entre com e-mail e senha.',
  google_cancelled: 'Login com o Google cancelado.',
  google_expired: 'O login com o Google demorou demais ou foi aberto em outra aba. Tente de novo.',
  google_invalid: 'Não foi possível confirmar o login com o Google. Tente de novo.',
  google_unavailable: 'Não foi possível falar com o Google agora. Tente de novo em instantes.',
  google_domain: 'Use a sua conta Google corporativa (@jdrel.com.br).',
  inactive: 'Sua conta está desativada. Fale com o administrador.',
  conflict: 'Já existe um usuário com este e-mail. Fale com o administrador.',
};

// Parâmetros da URL lidos uma vez e retirados do endereço (o token do link
// de senha não fica no histórico do navegador).
const loginUrl = (() => {
  const params = new URLSearchParams(window.location.search);
  const data = { resetToken: params.get('reset') || '', confirmToken: params.get('confirm') || '', authError: params.get('auth_error') || '', gmailResult: params.get('gmail') || '' };
  if (data.resetToken || data.confirmToken || data.authError || data.gmailResult) window.history.replaceState(null, '', window.location.pathname);
  return data;
})();

function showLoginTab(tab) {
  document.querySelectorAll('[data-login-tab]').forEach((button) => {
    const active = button.dataset.loginTab === tab;
    button.classList.toggle('active', active);
    button.setAttribute('aria-selected', String(active));
  });
  document.querySelectorAll('[data-login-pane]').forEach((pane) => pane.classList.toggle('hidden', pane.dataset.loginPane !== tab));
  ['loginError', 'registerError', 'registerDone', 'forgotError', 'resetError'].forEach((id) => $(id).classList.add('hidden'));
  const focus = { login: 'loginUser', register: 'registerName', forgot: 'forgotEmail', reset: 'resetPassword' }[tab];
  $(focus)?.focus();
}
document.querySelectorAll('[data-login-tab]').forEach((button) => button.addEventListener('click', () => showLoginTab(button.dataset.loginTab)));
document.querySelectorAll('[data-login-back]').forEach((button) => button.addEventListener('click', () => showLoginTab('login')));
$('forgotLink').addEventListener('click', () => {
  $('forgotEmail').value = $('loginUser').value.includes('@') ? $('loginUser').value.trim() : '';
  $('forgotDone').classList.add('hidden');
  showLoginTab('forgot');
});

function enterApp(result) {
  state.user = result.user;
  ['loginPassword', 'registerPassword', 'registerPassword2', 'resetPassword', 'resetPassword2'].forEach((id) => { $(id).value = ''; });
  showApp();
}

function showLoginError(id, message) {
  $(id).textContent = message;
  $(id).classList.remove('hidden');
}

// Chamado pelo showLogin(): domínio aceito e avisos vindos da URL.
function loadAuthConfig() {
  if (loginUrl.resetToken) {
    showLoginTab('reset');
  } else if (loginUrl.confirmToken) {
    const token = loginUrl.confirmToken;
    loginUrl.confirmToken = '';
    showLoginTab('login');
    api('/api/register/confirm', { method: 'POST', body: { token } })
      .then((result) => { enterApp(result); toast('E-mail confirmado. Bem-vindo(a) ao JDREL HUB!', 'success'); })
      .catch((error) => showLoginError('loginError', error.message));
  } else if (loginUrl.authError) {
    showLoginTab('login');
    showLoginError('loginError', AUTH_ERRORS[loginUrl.authError] || AUTH_ERRORS.google_invalid);
    loginUrl.authError = '';
  }
  if (!authConfig.loaded) {
    authConfig.loaded = api('/api/auth/config').then((data) => {
      authConfig.emailDomain = data.email_domain || authConfig.emailDomain;
      authConfig.googleEnabled = Boolean(data.google_enabled);
      document.querySelectorAll('.email-domain').forEach((el) => { el.textContent = `@${authConfig.emailDomain}`; });
      ['loginUser', 'registerEmail', 'forgotEmail'].forEach((id) => { $(id).placeholder = `nome@${authConfig.emailDomain}`; });
    }).catch(() => { authConfig.loaded = null; });
  }
  return authConfig.loaded;
}

async function submitWithButton(form, action) {
  const button = form.querySelector('button[type=submit]');
  button.disabled = true;
  try { await action(); } finally { button.disabled = false; }
}

$('loginForm').addEventListener('submit', (event) => {
  event.preventDefault();
  $('loginError').classList.add('hidden');
  submitWithButton($('loginForm'), async () => {
    try {
      enterApp(await api('/api/login', { method: 'POST', body: { username: $('loginUser').value.trim(), password: $('loginPassword').value } }));
    } catch (error) { showLoginError('loginError', error.message); }
  });
});

$('registerForm').addEventListener('submit', (event) => {
  event.preventDefault();
  $('registerError').classList.add('hidden');
  $('registerDone').classList.add('hidden');
  const email = $('registerEmail').value.trim().toLowerCase();
  if (!email.endsWith(`@${authConfig.emailDomain}`)) {
    showLoginError('registerError', `Use o seu e-mail corporativo (@${authConfig.emailDomain}).`);
    return;
  }
  if ($('registerPassword').value !== $('registerPassword2').value) {
    showLoginError('registerError', 'As senhas não conferem.');
    return;
  }
  submitWithButton($('registerForm'), async () => {
    try {
      const result = await api('/api/register', {
        method: 'POST', body: { full_name: $('registerName').value.trim(), email, password: $('registerPassword').value },
      });
      // A conta só vale depois de confirmar o e-mail pelo link enviado.
      $('registerForm').reset();
      $('registerDone').textContent = result.message;
      $('registerDone').classList.remove('hidden');
    } catch (error) { showLoginError('registerError', error.message); }
  });
});

$('forgotForm').addEventListener('submit', (event) => {
  event.preventDefault();
  $('forgotError').classList.add('hidden');
  $('forgotDone').classList.add('hidden');
  submitWithButton($('forgotForm'), async () => {
    try {
      const result = await api('/api/password/forgot', { method: 'POST', body: { email: $('forgotEmail').value.trim() } });
      $('forgotDone').textContent = result.message;
      $('forgotDone').classList.remove('hidden');
    } catch (error) { showLoginError('forgotError', error.message); }
  });
});

$('resetForm').addEventListener('submit', (event) => {
  event.preventDefault();
  $('resetError').classList.add('hidden');
  if ($('resetPassword').value !== $('resetPassword2').value) {
    showLoginError('resetError', 'As senhas não conferem.');
    return;
  }
  submitWithButton($('resetForm'), async () => {
    try {
      const result = await api('/api/password/reset', { method: 'POST', body: { token: loginUrl.resetToken, password: $('resetPassword').value } });
      loginUrl.resetToken = '';
      enterApp(result);
      toast('Senha alterada. Você já está conectado.', 'success');
    } catch (error) { showLoginError('resetError', error.message); }
  });
});
