// The product picker holds its choice in a second list, which counts as chosen only when the
// form is sent. The sentences beside the form read that list here and follow each change to it,
// or they would say no product is chosen while one is.
document.addEventListener('DOMContentLoaded', () => {
  const summary = document.querySelector('.code-summary [hx-post]');
  const form = document.getElementById('discountcode_form');
  if (!summary || !form) return;

  summary.addEventListener('htmx:configRequest', (event) => {
    const chosen = window.SelectBox?.cache?.id_products_to;
    if (chosen) event.detail.parameters.products = chosen.map((option) => option.value);
  });

  // Django builds the two lists once the page has loaded.
  addEventListener('load', () => setTimeout(() => {
    const list = document.getElementById('id_products_to');
    if (!list) return;
    const follow = new MutationObserver(() => {
      form.dispatchEvent(new Event('change', {bubbles: true}));
    });
    follow.observe(list, {childList: true});
  }));
});
