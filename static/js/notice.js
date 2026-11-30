window.showNotice = (region, tone, text) => {
  const notice = region.nextElementSibling.content.querySelector(`[data-notice="${tone}"]`).cloneNode(true);
  notice.querySelector('[data-notice-body]').textContent = text;
  region.replaceChildren(notice);
};
