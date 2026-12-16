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
  var label = e.target.textContent;
  var done = function () { e.target.textContent = "Copied"; setTimeout(function () { e.target.textContent = label; }, 2000); };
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
(function () {
  var btn = document.querySelector("[data-menu]");
  if (!btn) return;
  function set(open) {
    document.body.classList.toggle("nav-open", open);
    btn.setAttribute("aria-expanded", open ? "true" : "false");
    btn.textContent = open ? "Close" : "Menu";
  }
  btn.addEventListener("click", function () { set(!document.body.classList.contains("nav-open")); });
  document.addEventListener("click", function (e) {
    if (e.target.hasAttribute && e.target.hasAttribute("data-menu-close")) set(false);
  });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") set(false); });
})();
document.querySelectorAll("table.cards").forEach(function (table) {
  var heads = Array.prototype.map.call(table.querySelectorAll("thead th"), function (th) { return th.textContent.trim(); });
  table.querySelectorAll("tbody tr").forEach(function (tr) {
    var i = 0;
    Array.prototype.forEach.call(tr.children, function (td) {
      if (!td.hasAttribute("colspan") && heads[i]) td.setAttribute("data-label", heads[i]);
      i += parseInt(td.getAttribute("colspan") || "1", 10);
    });
  });
});
