document.addEventListener("submit", function (e) {
  var msg = e.target.getAttribute("data-confirm");
  if (msg && !window.confirm(msg)) e.preventDefault();
});
(function () {
  var el = document.querySelector("[data-autorefresh]");
  if (!el) return;
  var secs = parseInt(el.getAttribute("data-autorefresh"), 10) || 30;
  setTimeout(function () { if (!document.querySelector("input:focus,textarea:focus,select:focus")) location.reload(); }, secs * 1000);
})();
