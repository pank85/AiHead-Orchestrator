(function () {
  "use strict";

  window.__aiheadShowError = function (title, detail) {
    var root = document.getElementById("splash-root");
    var spinner = document.getElementById("spinner");
    var statusText = document.getElementById("status-text");
    var errorBox = document.getElementById("error-box");
    var errorTitle = document.getElementById("error-title");
    var errorDetail = document.getElementById("error-detail");

    if (root) {
      root.setAttribute("aria-busy", "false");
    }
    if (spinner) {
      spinner.hidden = true;
    }
    if (statusText) {
      statusText.textContent = "AiHead Cockpit could not start.";
    }
    if (errorTitle) {
      errorTitle.textContent = title || "Startup error";
    }
    if (errorDetail) {
      errorDetail.textContent = detail || "No additional details were reported.";
    }
    if (errorBox) {
      errorBox.hidden = false;
    }
  };
})();
