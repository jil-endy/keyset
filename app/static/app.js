// Small progressive enhancements. Every page works without this file.
(() => {
  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  // 0. Small helpers that used to be inline handlers (inline scripts are blocked by the security policy).
  document.querySelectorAll("[data-print]").forEach((b) => b.addEventListener("click", () => window.print()));
  document.querySelectorAll("[data-select-all]").forEach((i) => {
    i.addEventListener("focus", () => i.select());
    i.addEventListener("click", () => i.select());
  });

  // 1. Forms that take a moment show what's happening and can't be sent twice.
  document.querySelectorAll("form[data-loading]").forEach((form) => {
    form.addEventListener("submit", () => {
      const button = form.querySelector("button[type=submit]");
      if (!button || button.classList.contains("is-loading")) return;
      button.classList.add("is-loading");
      button.setAttribute("aria-disabled", "true");
      button.textContent = form.dataset.loading;
      if (form.querySelector(".dropzone")) form.classList.add("is-reading"); // calm shimmer while the file is read
    });
  });

  // 2. Drop zones: drag a file in, or click to choose one. The real file input does the work.
  document.querySelectorAll(".dropzone").forEach((zone) => {
    const input = zone.querySelector("input[type=file]");
    const label = zone.querySelector(".dropzone-file");
    const show = () => {
      const file = input.files && input.files[0];
      zone.classList.toggle("has-file", Boolean(file));
      if (label) label.textContent = file ? `Selected: ${file.name}` : "";
    };
    ["dragenter", "dragover"].forEach((type) =>
      zone.addEventListener(type, () => zone.classList.add("is-dragging")));
    ["dragleave", "drop"].forEach((type) =>
      zone.addEventListener(type, () => zone.classList.remove("is-dragging")));
    input.addEventListener("change", show);
  });

  // 3. Theme switch: remembers the choice; the new theme spreads out in a circle from the button.
  const root = document.documentElement;
  const isDark = () => root.dataset.theme
    ? root.dataset.theme === "dark"
    : window.matchMedia("(prefers-color-scheme: dark)").matches;
  const labelToggle = (btn) => btn.setAttribute("aria-label", isDark() ? "Switch to light mode" : "Switch to dark mode");
  document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
    labelToggle(btn);
    btn.addEventListener("click", () => {
      const next = isDark() ? "light" : "dark";
      const apply = () => {
        root.dataset.theme = next;
        try { localStorage.setItem("theme", next); } catch (e) { /* private mode: still switches */ }
        labelToggle(btn);
      };
      if (reduceMotion || !document.startViewTransition) return apply();
      const r = btn.getBoundingClientRect();
      const x = r.left + r.width / 2, y = r.top + r.height / 2;
      const radius = Math.hypot(Math.max(x, innerWidth - x), Math.max(y, innerHeight - y));
      root.classList.add("theme-switching");
      const transition = document.startViewTransition(apply);
      transition.finished.finally(() => root.classList.remove("theme-switching"));
      transition.ready.then(() => {
        root.animate(
          { clipPath: [`circle(0 at ${x}px ${y}px)`, `circle(${radius}px at ${x}px ${y}px)`] },
          { duration: 520, easing: "cubic-bezier(0.22, 1, 0.36, 1)", pseudoElement: "::view-transition-new(root)" },
        );
      });
    });
  });

  // 4. Numbers (deadline countdown, dashboard score and counts) count up once to their real value.
  document.querySelectorAll("[data-countdown], [data-count]").forEach((el) => {
    const target = Number(el.dataset.countdown ?? el.dataset.count);
    if (reduceMotion || !Number.isFinite(target) || target < 1) return;
    const duration = 1100;
    const start = performance.now() + 300;
    const tick = (now) => {
      const t = Math.min(1, Math.max(0, (now - start) / duration));
      const eased = 1 - Math.pow(1 - t, 3);
      el.textContent = Math.round(target * eased).toLocaleString("en-GB");
      if (t < 1) requestAnimationFrame(tick);
    };
    el.textContent = "0";
    requestAnimationFrame(tick);
  });

  // 5. Stagger card entrances: each card in a list waits a little longer than the one before.
  document.querySelectorAll(".files, .lights, .inv-items, .plans").forEach((list) => {
    Array.from(list.children).forEach((child, i) => {
      if (!child.style.getPropertyValue("--i")) child.style.setProperty("--i", Math.min(i, 12));
    });
  });

  // 6. The crest draws itself once per visit (theme.js decides); remember that it has.
  try { sessionStorage.setItem("crestSeen", "1"); } catch (e) { /* private mode: it may draw again, harmlessly */ }

  // 7. The header turns softly frosted once the page scrolls under it.
  const header = document.querySelector(".site-header");
  if (header) {
    let ticking = false;
    const update = () => { header.classList.toggle("is-scrolled", window.scrollY > 8); ticking = false; };
    window.addEventListener("scroll", () => { if (!ticking) { ticking = true; requestAnimationFrame(update); } }, { passive: true });
    update();
  }

  // 8. Optional sounds: off unless the landlord turns them on in Settings. Never plays on its own.
  const soundsOn = () => { try { return localStorage.getItem("sounds") === "on"; } catch (e) { return false; } };
  const play = (name) => {
    if (!soundsOn()) return;
    const audio = new Audio(`/static/sounds/${name}.wav`);
    audio.volume = 0.35;
    audio.play().catch(() => { /* the browser blocked it: stay silent */ });
  };
  document.querySelectorAll("form[data-sound]").forEach((form) => {
    form.addEventListener("submit", () => play(form.dataset.sound));
  });
  const onLoad = document.querySelector("[data-sound-on-load]");
  if (onLoad) play(onLoad.dataset.soundOnLoad);
  const soundSwitch = document.querySelector("[data-sound-switch]");
  if (soundSwitch) {
    const status = document.querySelector("[data-sound-status]");
    soundSwitch.checked = soundsOn();
    soundSwitch.addEventListener("change", () => {
      try { localStorage.setItem("sounds", soundSwitch.checked ? "on" : "off"); } catch (e) { /* not saved */ }
      if (status) status.textContent = soundSwitch.checked ? "Sounds are on. This is the chime." : "Sounds are off.";
      if (soundSwitch.checked) play("chime");
    });
  }
})();
