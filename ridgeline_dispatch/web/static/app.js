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
document.addEventListener("click", function (e) {
  if (e.target.hasAttribute && e.target.hasAttribute("data-print")) window.print();
});
(function () {
  var table = document.querySelector("[data-sum-table]");
  var out = document.querySelector("[data-sum-out]");
  if (!table) return;
  var boxes = table.querySelectorAll("input[data-amount]");
  var all = table.querySelector("[data-check-all]");
  function cents(v) { var n = Math.round(parseFloat(v) * 100); return isNaN(n) ? 0 : n; }
  function update() {
    var total = 0;
    boxes.forEach(function (b) { if (b.checked) total += cents(b.getAttribute("data-amount")); });
    if (out) out.textContent = "$" + (total / 100).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }
  table.addEventListener("change", function (e) {
    if (e.target === all) boxes.forEach(function (b) { b.checked = all.checked; });
    update();
  });
  update();
})();
