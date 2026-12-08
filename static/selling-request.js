const requestDialog = document.querySelector('#selling-request');

if (requestDialog) {
  const openButtons = document.querySelectorAll('.selling-open');
  for (const button of openButtons) {
    button.hidden = false;
    button.addEventListener('click', () => requestDialog.showModal());
  }

  if (requestDialog.dataset.autoOpen === 'yes') requestDialog.showModal();
}
