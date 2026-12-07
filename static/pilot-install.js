if ('serviceWorker' in navigator && window.isSecureContext) {
  navigator.serviceWorker.register('/service-worker.js').catch(() => {
    // Checkout still works online if the browser disables service workers.
  });
}
