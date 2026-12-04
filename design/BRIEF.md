# Design brief: the "wow" redesign

The owner's words: the current design is fine but ordinary; he wants it "a million times better",
Apple-level at the very least, a complete design, with the building in 3D at the centre.
Four sessions work in parallel, each on its own branch and its own files. This file is the shared
contract that keeps the four results one product. Do not edit it.

## What the product is (so the design serves it)
An AI-run building management company in Israel. Residents and tradespeople only ever use WhatsApp.
The website is for two audiences: the company owner (all buildings) and each building's elected
committee (their building). A unit owner can see only their own statement. Hebrew, right-to-left,
used mostly on phones. The main screen of a building must answer three questions at a glance,
without reading: how much money is there, who owes, what is broken.

## Direction
Calm, precise, physical. The building itself is the interface; everything else floats over it as
glass. Depth comes from light, blur and motion, never from borders or decoration. One accent blue.
Colour otherwise appears only as status (good / warning / bad). Large confident numerals. Little text.
The benchmark is a first-party app on a current phone, not a web admin panel. Do not copy any
company's logos, icons or artwork: original work at that level of polish.

## Fixed foundations (all four sessions use these exactly)
- Tokens: the CSS custom properties already defined at the top of `app/static/app.css`
  (`--bg --surface --surface-2 --fill --fill-2 --ink --ink-2 --line --line-2 --accent --link
  --good --warn --bad --info` and their `-soft` pairs, `--radius --shadow --font --bar`), light and
  dark via `prefers-color-scheme`. Use tokens only; no literal colours in component rules.
  New tokens may be added ONLY by the shell session, in app.css. Others who need one define it
  locally in their own file with a prefixed name (`--cm-…`, `--ad-…`, `--mk-…`).
- Type: `var(--font)` (the device system font, bundled Heebo as fallback). Sizes: 12, 13, 15, 16
  (body), 20, 24, 34, 44, 56. Weights 400 / 500 / 600 / 700. Display sizes get letter-spacing
  -0.02em. Numbers that line up use tabular figures. Money is always `1,234.00 ₪` in a `.num` span.
- Shape: radius 12 (controls), 18 (cards), 24 to 28 (sheets, stages), 980px (buttons, chips).
  No visible borders on cards; separation by surface, shadow `var(--shadow)` and spacing.
  Spacing scale 4, 8, 12, 16, 20, 24, 32, 48, 64.
- Motion: 160ms (press, hover), 320ms (panels, cards), 600ms (page and camera), easing
  `cubic-bezier(.2,.8,.2,1)`. Things move from where they came from. Numbers count up once on
  first paint. Everything is complete and readable with motion off: honour
  `prefers-reduced-motion`, and never leave content at opacity 0 waiting for a script.
- Icons: simple 1.5px-stroke line icons on a 24px grid, `currentColor`, drawn by you or taken from
  an ISC/MIT-licensed set (keep the licence file). Each session keeps its own sprite file.
  No emoji as icons.
- Glass: `background: var(--bar)` with `backdrop-filter: saturate(180%) blur(20px)`, used only for
  things that float above content (bars, docks, sheets over the 3D stage).
- Touch targets at least 44px. Contrast at least 4.5:1 for text in both themes. Visible focus.
  Status is never colour alone (keep a word or a mark).

## Hard technical rules
- Content-Security-Policy (see `app/dashboard/web.py`): no inline `<script>`, no inline `style=""`
  attributes, no external hosts at all. Scripts and styles are files under `app/static/`. Setting
  styles from JavaScript through the CSSOM (`el.style.setProperty`) is allowed. The landing page
  has its own stricter policy in `app/dashboard/routes_leads.py`; read it before adding fonts or
  images there.
- The menu uses `hx-boost`, and htmx is configured not to run script tags from swapped pages. A
  script must be loaded from `base.html` and start itself on `DOMContentLoaded` and on
  `htmx:afterSettle` (see `app/static/building3d.js`).
- Do not change routes, form field names, CSRF handling, permissions or any money logic. This is a
  design job. Hebrew wording may be tightened, but many tests assert on specific Hebrew text and on
  links: run the tests and keep them green rather than rewriting them. A test may be edited only
  when it asserts on markup you legitimately replaced, and then say so in your report.
- Works offline: no CDN, no web fonts from the network, no telemetry.
- Never put secrets or personal details in the repository or in any web request.

## Who owns what (touch only your files)
| Session | Branch | Files |
|---|---|---|
| Shell and the 3D building | `design/shell-3d` | `app/static/app.css`, `app/templates/base.html`, `app/templates/_macros.html`, `app/static/building3d.js`, `app/templates/committee/overview.html`, the `model.json` route in `app/dashboard/routes_committee.py`, new files under `app/static/shell/` |
| Committee screens | `design/committee` | every file in `app/templates/committee/` except `overview.html`, every file in `app/templates/setup/`, `app/static/css/committee.css`, new files under `app/static/committee/` |
| Owner, admin and entry screens | `design/admin` | `app/templates/admin/`, `app/templates/owner/`, `login.html`, `error.html`, `choose_building.html`, `app/static/css/admin.css`, new files under `app/static/admin/` |
| Marketing site and documents | `design/marketing` | `07-sales/landing/`, the PDF styles and HTML of reports, receipts and letters (`app/core/documents.py`, the report HTML in `app/dashboard/reports.py`), the public pages in `app/dashboard/public_pages.py` |

`base.html` already links `/static/css/committee.css` and `/static/css/admin.css`. If you need a
script loaded from `base.html` and you do not own it, put the file at
`app/static/<your-area>/<name>.js` and say so in your report; the lead will wire it when merging.
Everything outside your row is read-only for you, including the class names in `app.css`: build on
them, and put anything new in your own stylesheet with a prefix (`.cm-`, `.ad-`, `.mk-`).

## How to work
- `make install`, `make seed`, `make run` (http://127.0.0.1:8000). Log in at `/login` with a demo
  phone; the code is the last line of `var/outbox.jsonl`. Demo phones: owner of the company
  050-0000001, committee chair 050-1234567, treasurer 050-1234514, unit owner 050-1234517. At most
  5 codes an hour per phone.
- Look at your own work: Node Playwright is installed (`NODE_PATH=$(npm root -g) node script.cjs`,
  see `scripts/browser_check.cjs`; for WebGL launch Chromium with `--use-gl=swiftshader
  --enable-unsafe-swiftshader --ignore-gpu-blocklist`). Screenshot every screen you touch at 400px
  and 1280px wide, light and dark, and actually look at them. Do not install another Playwright.
- Before you finish: `make test` and `make lint` must pass. Commit to your branch and push it.
  Do not open a pull request. Do not merge into `building-mgmt`.
