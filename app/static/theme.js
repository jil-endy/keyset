/* Apply a saved theme before the page paints, so there's no flash. Loaded without "defer" on purpose. */
try { var t = localStorage.getItem("theme"); if (t === "dark" || t === "light") document.documentElement.dataset.theme = t; } catch (e) {}
/* Mark that scripts run (for controls that need them) and, on the first page of a visit, let the crest draw itself. */
document.documentElement.classList.add("js");
try {
  if (!sessionStorage.getItem("crestSeen") && !window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
    document.documentElement.classList.add("crest-reveal");
  }
} catch (e) {}
