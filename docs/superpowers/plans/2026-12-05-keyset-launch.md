# Keyset Design Upgrade and Launch Checklist Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add the Part 2 design upgrade (crest reveal, green hero, certificate wallet, bento dashboard, small touches, optional sounds) and fix what the Part 3 launch checklist finds, without breaking the current premium look or any test.

**Architecture:** Server-rendered Jinja templates plus one small progressive-enhancement script (`app/static/app.js`). Charts and the timeline are inline SVG built on the server, so they work without JavaScript and pass the strict CSP (`script-src 'self'`, no inline scripts). New dashboard data comes from one pure module, `app/dashboard.py`, so it can be unit-tested.

**Tech Stack:** FastAPI, SQLModel/SQLite, Jinja2, plain CSS, vanilla JS, pytest, Playwright with axe-core and Lighthouse for checks.

**Spec:** The brief in the chat of 5 December 2026 (Parts 2 to 4).

## Global Constraints

- Keep the palette: cream `--paper #f6f1e7`, forest green `--pine #173f31`, gold hairlines `--gold #b39553`, gold for text `--gold-ink`; Cormorant Garamond headings, Inter body.
- Crest reveal: under 1.2 s, once per visit (sessionStorage), never blocks clicks (`pointer-events` untouched, CSS only), off with reduced motion.
- Sounds: OFF by default, self-hosted, each file under 20 KB, switch in Settings, never autoplay without the switch on.
- WCAG AA contrast, keyboard use, screen readers, phones (390 px), one main button per screen, everything still for reduced motion.
- No inline scripts or third-party requests (CSP). No tracking.
- Never delete landlord data or touch `landlord_ops.db`.

## Review Focus

1. A landlord with no certificates or no rent payments: the bento cards show a calm empty state, not a broken chart. (Task 2 tests `rent_by_month` and `timeline` with no data.)
2. Expiry dates in the past or more than 12 months away: past ones pin to the start as overdue; later ones are left off the timeline. (Task 2 test.)
3. Keyboard and screen-reader users on the wallet: the stacked cards are a real list, readable in order, and fan out on focus as well as hover. (Task 3 axe and keyboard check.)
4. Dark mode: the green hero, wallet and bento keep AA contrast. (Task 7 axe in both themes.)
5. Reduced motion: the crest, count-up, wallet fan and shimmer are all still. (Task 7 Playwright with `reduced_motion="reduce"`.)

---

### Task 1: Crest reveal and frosted header

**Files:** Modify `app/static/theme.js`, `app/static/app.js`, `app/static/app.css`, `app/templates/base.html`.

- [ ] Give the crest's paths classes (`crest-shield`, `crest-inner`, `crest-key`) in `base.html`.
- [ ] `theme.js` (runs before paint): if `sessionStorage.crestSeen` is unset and reduced motion is off, add `crest-reveal` to `<html>`.
- [ ] CSS: under `html.crest-reveal`, stroke-dash-draw the shield in gold (0 to 700 ms), then fill it green (700 to 1100 ms). Total 1.1 s.
- [ ] `app.js`: set `sessionStorage.crestSeen = 1`. Add `is-scrolled` to `.site-header` when `scrollY > 8` (passive listener); CSS adds blur only then.
- [ ] Test: `test_base_has_crest_parts` asserts the three classes in `GET /login` HTML.

### Task 2: Dashboard data (`app/dashboard.py`)

**Interfaces – Produces:**
- `timeline(props: list[Property], today: date) -> list[TimelineDot]` where `TimelineDot(label: str, address: str, due: date, status: Status, x: float)` and `x` is 0 to 100 across today to today+365. Past dates go in at `x=0`; dates after a year are dropped.
- `rent_by_month(props: list[Property], today: date, months: int = 6) -> list[MonthTotal]` where `MonthTotal(label: str, total: float, height: float)`, oldest first, `height` 0 to 100 relative to the biggest month.

- [ ] Tests in `tests/test_dashboard.py`: empty input gives `[]` / all-zero months; an expiry 6 months out has `x ≈ 50`; an expired cert has `x == 0` and a bad status; one 400 days out is absent; payments land in the right month labels ("Jul", …).
- [ ] Implement from `property_checks` (`CheckResult.expiry`) and `legal_checks` (`LegalCheck.due`), and `Property.rent_payments`.
- [ ] Pass `timeline`, `rent_months`, `rent_total` and `plan[:3]` into `index.html` from `dashboard()`.

### Task 3: Certificate wallet (`app/templates/_wallet.html`)

- [ ] Macro `wallet(cards)`, where each card is a dict `{title, meta, status, status_label, icon}` (icon one of `gas`, `elec`, `epc`). Markup: `<ul class="wallet">` of `<li class="wallet-card is-{status}">`.
- [ ] CSS: cards overlap (each shifted 14 px down), fan apart on `:hover`/`:focus-within`; under 48 rem it becomes a horizontal scroll-snap row (swipe). Reduced motion: no transition.
- [ ] Use it in `landing.html` (the hero's example) and `property.html` (the Certificates section, keeping the status words and Upload buttons).
- [ ] Test: the landing and property pages contain `class="wallet"` and every certificate label.

### Task 4: Homepage hero band

- [ ] Wrap the hero in a full-width `.hero-band` (pine background, cream serif headline, wallet on the right). Primary button `.btn-gold` (gold background, `--pine-dark` text, contrast ≥ 4.5:1). "Try the demo" stays a quiet outline button in cream.
- [ ] Keep the countdown, the demo note and the founding-list anchor.

### Task 5: Bento dashboard

- [ ] `index.html`: `.bento` grid: score ring card (2 cols), lights card, 12-month timeline card (full width, SVG dots coloured by status with shape markers and a visually hidden list), "Next 3 things" card, rent chart card (SVG bars plus a visually hidden table). Then the property list as now.
- [ ] Cards lift gently on hover (links only); numbers count up (existing `data-count`).
- [ ] Empty states: "No dates in the next 12 months" and "No rent recorded yet: record a payment from a property's Rent page".

### Task 6: Small touches and sounds

- [ ] Loading shimmer: forms with `data-shimmer` add `is-reading` to their panel; CSS shows a calm moving sheen on the drop zone (static under reduced motion).
- [ ] Sounds: generate `app/static/sounds/click.wav` and `chime.wav` (mono, 22.05 kHz, each < 20 KB, quiet). Settings gets a "Play sounds" switch (stored in `localStorage.sounds`, default off; hidden without JS). `app.js` plays the click on forms marked `data-sound="click"` (approve) and the chime once on pages marked `data-sound-on-load="chime"` (the review page after a read) only when the switch is on.
- [ ] Test: both files exist and are < 20 000 bytes; the settings page has the switch; the approve form has `data-sound="click"`.

### Task 7: Launch checklist and verification

- [ ] Custom 404 page (check `error.html` renders for unknown paths), favicon, compressed og-image, no broken internal links (crawler), form validation (`required`, types), copy proofread.
- [ ] Playwright journeys at 1280 and 390 px, axe on every page in light and dark, Lighthouse on homepage and dashboard, console errors, screenshots.
- [ ] Full pytest run green.
