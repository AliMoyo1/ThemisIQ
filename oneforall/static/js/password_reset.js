/* Password reset (plans/2026-12-holistic-build-and-assurance-plan.md E1): the link carries its token in the URL
   fragment, which the browser never sends to a server. Move it into the form and take it out of the address bar and
   history, so it is not left behind in the tab. */
(function () {
  var field = document.getElementById('resetToken');
  if (!field) return;
  var hash = window.location.hash ? window.location.hash.slice(1) : '';
  if (hash && /^[A-Za-z0-9_-]{20,200}$/.test(hash)) {
    field.value = hash;
  }
  if (window.location.hash && window.history && window.history.replaceState) {
    window.history.replaceState(null, '', window.location.pathname);
  }
})();
