# Moving the real app to the new design

The owner approved six screen prototypes (this folder) and wants the whole real app in that design,
fully working. Several sessions work in parallel, one area each. This file is the contract that
keeps them from colliding. Read it fully before you start.

## The design language
Open the prototypes in a browser first (`all.html` is the combined app; each screen also stands
alone). Each screen is built from real objects of its own world, drawn realistically: believable
materials, one light source, contact shadows, thickness, small manufacturing details, motion with
physical weight. Nothing flat or generic. The data must stay readable at a glance. The app is "the
building": screens are floors and an elevator panel moves between them.

| Area | Prototype | Real templates |
|---|---|---|
| shell | `shell.html` | `base.html`, `_macros.html` navigation |
| home | `home.html` | `committee/overview.html` |
| bank | `bank.html` | `committee/bank.html` |
| units | `units.html` | `committee/units.html`, `committee/unit.html` |
| calls | `calls.html` | `committee/tickets.html`, `committee/ticket.html` |
| debt | `debt.html` | `committee/debtors.html` |
| chat | `chat.html` | `admin/handoff.html`, `admin/conversation.html` |
| rest | none: design in the same language | `committee/` batches, billing, documents, expenses, export, reports, vendors |
| other | none: design in the same language | the remaining `admin/` pages, `owner/`, `setup/`, `choose_building.html`, `login.html`, `error.html` |

## File ownership (this is what prevents merge conflicts)
- Each area owns exactly: its templates above, `app/static/nd/<area>.css`, `app/static/nd/<area>.js`,
  and tests it adds. Those two static files already exist (empty) and are already linked from
  `base.html` on every page.
- Only the shell area edits `base.html` and `_macros.html`. Nobody edits `app/static/app.css`,
  `app/static/css/*.css`, `app/static/nd/fonts.css` or another area's files.
- Wrap your page content in one root element with class `nd-<area>` (shell: on `<body>`). Scope
  every CSS rule under that class and give it enough specificity to beat the old stylesheets. Your
  JS must do nothing when no `.nd-<area>` element is on the page, and must initialise both on
  `DOMContentLoaded` and after an HTMX swap (`htmx:afterSwap` / `htmx:load`), without double-binding.
- Route handlers: do not change URLs, form actions or permissions. You may add fields to the
  template context inside your own area's handlers when the design needs data that the database
  already holds; add a test for each addition. Do not touch other areas' handlers.

## Hard rules
- Real data only. Everything shown comes from the template context. No demo data, no invented
  numbers, no features the backend does not have. If a prototype shows something the system cannot
  supply, derive it from real data or leave it out, and say so in your report.
- Every existing action keeps working: every form, button, link, CSRF token, HTMX attribute,
  upload, download and empty/error state. Do not drop functionality to make the design fit.
- The Content-Security-Policy is strict (`script-src 'self'; style-src 'self'`): no inline
  `<script>`, no `<style>`, no `style=""` attributes, no `on*=""` handlers, no outside hosts.
  Setting styles from JS through the CSSOM (`el.style.x = …`, `setProperty`) is allowed. Images and
  textures: inline SVG elements, or `data:` URIs inside your CSS file. Fonts are bundled in
  `app/static/nd/fonts.css` (Heebo, Rubik, IBM Plex Mono, Frank Ruhl Libre, Gveret Levin, Cousine);
  use only those.
- All interface text in plain Hebrew, RTL, numbers LTR-isolated. Light and dark themes both
  designed: follow `prefers-color-scheme` and `:root[data-theme="light"|"dark"]` (the shell sets
  the attribute). Works at 400px wide with no horizontal page scroll and at 1440px. Respect
  `prefers-reduced-motion`. Keyboard access, focus styles, labels and landmarks stay intact.
- The repository is public: no secrets, no real personal data, nothing from `.env`.

## How to work and verify
1. `make install`, then `make test` and `make lint` to see the baseline. Providers stay in mock
   mode; never call a real outside service.
2. `make seed` and `make run`, sign in with a seeded user, and look at your pages in a real browser
   with Playwright (Chromium is installed; `chromium.launch()` needs no options). Screenshot
   desktop light, desktop dark and 400px. Look at the images critically and iterate at least three
   rounds. Check the browser console: a CSP violation is a failure.
3. Click through every action on your pages in the browser, including with real seeded data and
   with empty states.
4. `make test` and `make lint` must pass before you finish. Update tests that assert on old markup
   only where the markup legitimately changed; never weaken a test of behaviour.
5. Commit to your own branch and push it. Do not open a pull request. Do not merge other branches.

## Report when done
What you built, what you verified and how, what is not done or falls short, and anything the owner
must decide. Be exact about the difference between "tests pass" and "I looked at it in a browser".

## After integration: the frame rule (binding for every page)
All nine areas are merged and live inside the shell. `shell.css` ("the frame") holds the one rule
for how a page sits in it:
- `<main class="nd-main">` has no width limit, no padding and no background. The scene root
  (`.nd-<area>`, the last child of main) fills it edge to edge, paints its own wall, and centres
  its content in a column of its own width. Nothing may look like a card inside a card.
- The scene pads itself with `--nd-top`, `--nd-gutter`, `--nd-foot`; anything fixed or sticky
  stays clear of `--nd-inset-start` (the side panel) and `--nd-inset-bottom` (the phone bar).
- The frame's own notices (flash, bank-statement reminder) sit in `.nd-notes` above the scene.
- `<html data-theme>` is always set by `theme.js` (the only blocking script; also on the sign-in
  and error pages) and wins over the OS scheme in both directions.
- Checks: `scripts/browser_check.cjs` (every page, every role, day/night, 1440 and 400) and
  `scripts/e2e.sh` (the main journeys on a fresh mock database).
