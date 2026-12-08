const paymentAlerts = document.querySelector('#payment-alerts');

if (paymentAlerts) {
  const storageKey = 'quadtally-payments:' + paymentAlerts.dataset.account;
  const queue = [];
  let cursor = { after: paymentAlerts.dataset.since, ref: '' };
  let active = false;

  try {
    const saved = JSON.parse(sessionStorage.getItem(storageKey));
    if (saved?.after && typeof saved.ref === 'string') cursor = saved;
  } catch {
    // Alerts still work if browser storage is unavailable.
  }

  function showNext() {
    if (active || queue.length === 0) return;
    active = true;
    const payment = queue.shift();
    const toast = document.createElement('article');
    toast.className = 'payment-toast';
    const text = document.createElement('div');
    const title = document.createElement('strong');
    const amount = document.createElement('p');
    const close = document.createElement('button');
    title.textContent = payment.payer ? payment.payer + ' sent a payment' : 'Payment received';
    amount.textContent = payment.amount;
    close.type = 'button';
    close.className = 'ghost';
    close.setAttribute('aria-label', 'Dismiss payment alert');
    close.textContent = '×';
    text.append(title, amount);
    toast.append(text, close);
    paymentAlerts.append(toast);

    let timer;
    function remove() {
      clearTimeout(timer);
      toast.remove();
      active = false;
      showNext();
    }
    function fade() {
      toast.classList.add('is-fading');
      timer = window.setTimeout(remove, 200);
    }
    close.addEventListener('click', remove);
    timer = window.setTimeout(fade, 4300);
  }

  async function poll() {
    try {
      if (document.hidden) return;
      const url = new URL(paymentAlerts.dataset.endpoint, location.href);
      url.search = new URLSearchParams(cursor);
      const response = await fetch(url, { cache: 'no-store' });
      if (!response.ok || response.redirected) return;
      const { payments } = await response.json();
      for (const payment of payments) {
        queue.push(payment);
        cursor = { after: payment.confirmed_at, ref: payment.reference };
      }
      if (payments.length) {
        try { sessionStorage.setItem(storageKey, JSON.stringify(cursor)); } catch {}
        showNext();
      }
    } catch {
      // Retry on the next poll without advancing past any unseen payment.
    } finally {
      window.setTimeout(poll, 3000);
    }
  }

  window.setTimeout(poll, 1000);
}
