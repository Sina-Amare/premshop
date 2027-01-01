// The little shop beside the sign-in form: a bulb for each digit of the number, a dot of the
// parcel's seal for each digit of the code. Only a picture: the form needs none of it. What
// belongs to a step (lights on, the parcel on the counter) is CSS and needs no script.
(function () {
  var scene = document.querySelector('.auth-stage');
  if (!scene) return;
  function light(selector, count) {
    scene.querySelectorAll(selector).forEach(function (part, place) { part.classList.toggle('is-lit', place < count); });
  }
  function follow() {
    // After the page's own scripts have spread a pasted number or code over its cells.
    setTimeout(function () {
      var phone = document.querySelector('#main input[name=phone]');
      var cells = Array.prototype.filter.call(document.querySelectorAll('#main .otp__cell'), function (cell) { return cell.value; });
      var digits = phone ? (phone.value.match(/[0-9۰-۹٠-٩]/g) || []).length : 0;
      light('.shop-bulb', digits);
      scene.classList.toggle('is-evening', digits > 0);
      light('.shop-dot', cells.length);
      scene.classList.toggle('is-open', cells.length === 6);
    });
  }
  ['input', 'keyup', 'paste', 'content:replaced', 'code:refused'].forEach(function (name) { document.addEventListener(name, follow); });
  follow();
})();
