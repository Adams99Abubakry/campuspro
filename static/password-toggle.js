const passwordToggle = document.querySelector('.password-toggle');
if (passwordToggle) {
  const passwordInput = document.getElementById(passwordToggle.getAttribute('aria-controls'));
  passwordToggle.hidden = false;

  passwordToggle.addEventListener('click', () => {
    const visible = passwordInput.type === 'password';
    passwordInput.type = visible ? 'text' : 'password';
    passwordToggle.dataset.visible = String(visible);
    passwordToggle.setAttribute('aria-label', visible ? 'Hide password' : 'Show password');
  });
}
