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
document.addEventListener("click", function (e) {
  var id = e.target.getAttribute && e.target.getAttribute("data-copy");
  if (!id) return;
  var el = document.getElementById(id);
  if (!el) return;
  var text = el.textContent;
  var done = function () { e.target.textContent = "Copied"; setTimeout(function () { e.target.textContent = "Copy probe result"; }, 2000); };
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(done);
  } else {
    var range = document.createRange();
    range.selectNodeContents(el);
    var sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
    try { document.execCommand("copy"); done(); } catch (err) { e.target.textContent = "Press Ctrl+C"; }
  }
});
