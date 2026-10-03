/* Portal behaviour.
 *
 * Two jobs only:
 *   1. Stop a double-tap on the Pay button from sending two payments.
 *   2. Copy the voucher code to the clipboard.
 *
 * Kept as a separate file so the Content-Security-Policy can stay at
 * script-src 'self' with no inline-script exception.
 */
(function () {
  "use strict";

  // ---------------------------------------------------------------- forms
  // A normal (non-htmx) form POST navigates away, so the browser gives no
  // feedback while it is in flight. Disable the submit button and swap in the
  // "working" label so the customer sees that something is happening.
  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!(form instanceof HTMLFormElement)) {
      return;
    }
    // The buy form is the one that costs money.
    if (!form.matches("form[data-guard]")) {
      return;
    }
    var button = form.querySelector('button[type="submit"]');
    if (!button || button.disabled) {
      return;
    }
    button.disabled = true;
    button.classList.add("is-loading");
  });

  // ------------------------------------------------------------- clipboard
  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-copy]");
    if (!button) {
      return;
    }
    var value = button.getAttribute("data-copy");
    if (!value) {
      return;
    }
    event.preventDefault();

    var done = function () {
      var original = button.getAttribute("data-label-original") || button.textContent;
      button.setAttribute("data-label-original", original);
      button.textContent = button.getAttribute("data-copied-label") || original;
      button.classList.add("copied");
      window.setTimeout(function () {
        button.textContent = original;
        button.classList.remove("copied");
      }, 2000);
    };

    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(value).then(done, fallback);
    } else {
      // Plain http on a hotspot: the async clipboard API is unavailable, so
      // select the text instead so the customer can copy it by hand.
      fallback();
    }

    function fallback() {
      var area = document.createElement("textarea");
      area.value = value;
      area.setAttribute("readonly", "");
      area.style.position = "absolute";
      area.style.left = "-9999px";
      document.body.appendChild(area);
      area.select();
      area.setSelectionRange(0, value.length);
      try {
        document.execCommand("copy");
        done();
      } catch (err) {
        /* Nothing more we can do; the code is on screen to read. */
      }
      document.body.removeChild(area);
    }
  });
})();