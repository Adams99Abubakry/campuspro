const copyButton = document.querySelector('.copy-number');
if (copyButton && navigator.clipboard) {
  const account = document.querySelector('#transfer-number');
  const status = document.querySelector('#transfer-copy-status');
  copyButton.hidden = false;
  copyButton.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(account.textContent.trim());
      status.textContent = 'Account number copied.';
    } catch {
      status.textContent = 'Copy the displayed number manually.';
    }
  });
}
