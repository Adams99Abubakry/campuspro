const salesUpdate = document.querySelector('#sales-update');
if (salesUpdate) {
  window.setInterval(async () => {
    if (document.hidden) return;
    try {
      const response = await fetch(salesUpdate.dataset.endpoint, { cache: 'no-store' });
      if (!response.ok || response.redirected) return;
      const latest = await response.json();
      if (latest.reference && latest.reference !== salesUpdate.dataset.reference) {
        salesUpdate.textContent = 'New confirmed payment. Refresh to see it.';
      }
    } catch {
      // The existing receipt list remains available if the connection drops.
    }
  }, 15000);
}
