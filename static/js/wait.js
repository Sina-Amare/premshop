// «ارسال دوباره» waits until the server takes another request (data-wait, in seconds). The server
// refuses an early one by itself; this only says how long is left, so nobody presses in vain.
(function () {
  'use strict';
  var timer;
  function start(root) {
    clearInterval(timer);
    var ends = Date.now();
    var buttons = Array.prototype.filter.call(root.querySelectorAll('button[data-wait]'), function (button) {
      return parseInt(button.getAttribute('data-wait'), 10) > 0;
    });
    if (!buttons.length) return;
    ends += parseInt(buttons[0].getAttribute('data-wait'), 10) * 1000;
    buttons.forEach(function (button) { button.setAttribute('data-label', button.textContent); });
    function tick() {
      var left = Math.ceil((ends - Date.now()) / 1000);
      buttons.forEach(function (button, place) {
        button.disabled = left > 0;
        // One number is enough: the other ways to send wait for the same moment.
        button.textContent = button.getAttribute('data-label') + (left > 0 && !place
          ? ' (' + String(left).replace(/\d/g, function (digit) { return '۰۱۲۳۴۵۶۷۸۹'[digit]; }) + ')' : '');
      });
      if (left <= 0) clearInterval(timer);
    }
    tick();
    timer = setInterval(tick, 1000);
  }
  start(document);
  document.addEventListener('content:replaced', function (event) { start(event.detail.root); });
})();
