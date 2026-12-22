# Combmind — UI brand standard (v0.29.0; was "brain" v0.15.1)

One design system for every screen: the chat viewer, the console, setup and sign-in. It lives in
`src/brain/ui.css`; pages add only layout-specific rules. **New UI uses these tokens and components — never new colours,
radii or button styles.**

## Name (v0.29.0, D-0415 / D-0417)
- The product is **Combmind** everywhere a person reads it: page titles, the sidebar brand, sign-in and setup, headings and
  copy ("Everything Combmind can fix safely…", "Combmind 0.29.0"). Say "Combmind", not "the brain", in anything a person reads.
- Inside stays **brain**: the Python package, `BRAIN_*` settings, the container and MCP server name (`brain`), tool names,
  record ids. Agent-facing text may say "the brain" (agents know the server by that name).
- Titles: console `Combmind — <owner>`; chat viewer `Combmind — <owner>'s conversations`; auth pages `Sign in · Combmind`.

## Logo — "Seven Cells" (D-0415)
- **The mark:** seven hexagons in a flower. The centre cell is filled with the honey gradient (`#FFC94A` → `#F08A00`): the
  shared memory. Six outlined cells around it are the agents, each with a dot (a node), joined to the centre by thin amber
  synapse lines over a soft amber glow. The story: one memory, many agents.
- **Files** (`src/brain/`): `favicon.svg` = the full-colour mark, outline cells in ink (`#26262c`) on light and `#ecebe6` on
  dark (it switches itself with `prefers-color-scheme`, so it works as a tab icon and as an `<img>`); `logo-mono.svg` =
  one colour (`currentColor`, centre solid) for print, docs and places that tint; `favicon.ico` = 16/32/48/64/256 px raster of
  the full-colour mark on transparent.
- **Wordmark:** the mark + "Combmind" in Inter 650, letter-spacing −0.02em, text colour `--text`. The sidebar brand is the
  mark at 28 px + the wordmark + a small `--mute` subtitle (console / conversations). Never stretch, recolour the centre
  cell, or put the mark on a busy background; keep clear space of half a cell around it.

## Installable app (PWA, v0.29.0)
- `manifest.webmanifest`: name **Combmind**, short name Combmind, `start_url` `/console`, scope `/`, `display: standalone`,
  `background_color` / `theme_color` `#1c1c1f` (the dark `--bg`); icons `icon-192.png` + `icon-512.png` (purpose any: the
  mark in light ink on a dark rounded square) and `icon-maskable-512.png` (purpose maskable: full-bleed dark, the mark inside
  the 80 % safe zone); `apple-touch-icon.png` 180 px (full-bleed dark — iOS rounds the corners itself).
- Every page head (console, viewer, sign-in, setup): `<link rel="manifest">`, the apple-touch-icon, `apple-mobile-web-app-title`
  Combmind, `mobile-web-app-capable` yes, and `theme-color` per scheme (light `#f7f7f5`, dark `#1c1c1f`).
- The manifest and its icons are public (no sign-in), like the favicon. No service worker / offline cache: the app needs its
  server, and a cached page could show stale records.

## Feel
Calm, quiet, modern: neutral surfaces, one accent colour (honey amber), soft cards instead of boxes, generous spacing,
content first. Light and dark follow the operating system.

## Tokens (CSS variables)
| Token | Use |
|---|---|
| `--bg` / `--side` / `--panel` / `--raised` | page background · sidebar · cards and inputs · popovers and toasts |
| `--text` / `--mute` / `--faint` | body text · secondary text · hints, timestamps |
| `--acc` (+ `--acc-ink`, `--acc-soft`) | the ONE accent — honey amber since v0.29.0: light `#A85A00` with white text (5.1:1 on buttons, 4.7:1 as links on `--bg`), dark `#F5A524` with `#231400` text (8.8:1) · soft = 10–14 % of it: primary buttons, active nav, links, focus rings |
| `--hover` / `--active` | hover wash · selected item wash |
| `--line` / `--line2` | hairlines · input borders |
| `--ok` / `--warn` / `--err` | status only (pills, inline results) — never decoration |
| `--bubble` / `--code` / `--hl` | the owner's chat bubble (warm: light `#f5ecdc`, dark `#3a3226`) · code blocks · search highlight |
| `--r` (12px) / `--r-sm` (8px) | cards · controls |
| `--font` / `--mono` | **Inter** (bundled, SIL OFL — same type on every device; `/fonts/InterVariable.woff2`) · the system monospace for code |

## Components
- **Buttons:** `button` = primary (one per area — the main action, e.g. Save). `.ghost` = secondary. `.danger` = destructive
  (outlined red). `.icon-btn` = icon-only. Labels say what happens: "Save changes", "Create", "Sign out".
- **Saving:** every save goes through `busy(button, fn)` — the button shows **"Saving…"**, then **"Saved ✓"** (or "Created ✓",
  "Done ✓") for 1.4 s; errors appear as a toast and the button returns to normal. No silent saves, no alert boxes.
- **Toasts:** one bottom-centre toast for errors and confirmations that don't belong to a button.
- **Forms:** `.field` = label above input; two-column with `.grid2` when fields pair up. Toggles (`input.toggle`) for on/off,
  never bare checkboxes. Placeholders show an example, not instructions.
- **Lists:** `.item` rows with `.t` (title) and `.m` (meta); hover wash, `.on` for the selected one.
- **Status:** `.pill` + the status name (`active`, `proposed`, `private` …).
- **Count badge:** `.count` — a small accent-soft number after a nav label (e.g. Needs you · 3); hidden at zero.
- **Decision cards (v0.25.1, Needs you):** one `.card` per item — pills (project, type) + id, the title, the quoted
  words if any (`.quote`), one line saying why it's here, then its answers as buttons: the main answer filled, the
  others `.ghost`, a destructive one `.danger`. A group's bulk answer ("Confirm all") sits beside the group title. v0.26.2: a "Big briefs" group (size, the parts
  that weigh most, one **Fine as is** `.ghost` answer) — the trims themselves arrive as ordinary Suggested fixes.
  v0.28.0 (D-0416): every card says in plain words what each answer does — one `.note` line under the buttons
  ("Approve: agents treat it as decided · Decline: …"). When the curator has a recommendation, a `.rec` box sits above the
  buttons (accent-soft wash, `--r-sm`): **Recommended: <answer>** + its one-sentence reason (and, for a question, the answer
  it would save); that answer's button is the filled one, the others `.ghost`. When any card has one, a `.card` at the top
  of the page says how many and offers **Apply recommendations** (primary); it asks first, listing the count per answer
  ("Approve 3 · Decline 2 · Accept 4"), then answers them all and the page reloads. A card without a recommendation looks as
  before.
- **Access (v0.26.0, Connections):** a connection's access shows as pills in its row. **Change access** (`.ghost`, beside
  Revoke) opens an editor right under that row: the same toggles as the approval card (`.scopes`; admin in `.risky`), one
  `.note` line saying what the powerful ones do ("Run jobs" spends the AI budget and still needs the owner's words per run;
  admin can revoke other connections), then **Save access** (primary) + **Cancel** (`.ghost`). Granting admin asks first. While
  an editor is open the page doesn't refresh itself. On a phone the connections table stacks (one card per connection).
- **Landing (v0.30.1):** `/console` opens **Needs you** (the one page that asks something of the owner); the chat viewer
  opens on the first tab that has conversations (Main, else Side, else Scheduled).
- **Surfaces:** `.card` for grouped settings, `.table-card` around tables, `.stat` tiles for numbers.
- **Shell:** `.app` = sidebar (`.side`: brand, nav with icons, footer with the user) + `.content`; `.topbar` for a sticky title;
  `.page` + `.page-head` (title + one-line explanation) on console pages.
- **Icons:** 24-px line icons drawn inline (stroke `currentColor`, 1.7 width); static strings in the page, never from data.
- **Empty states:** `.empty` with an icon and one helpful sentence.

## Responsive (v0.24.14 — every screen works on a phone, a tablet and a desktop)
The owner's rule (2026-12-18): "always responsive for the modern age".
- **One breakpoint, 820 px.** Below it the shell is one column: the page shows full-screen under a sticky top bar (menu button +
  the page's name); the menu button opens the sidebar full-screen; picking a page closes it. The chat viewer: thread list →
  tap a thread → the thread, with a back button. Both use `--side-display` / `--content-display`; `.mobile-only` shows
  phone-only controls.
- **Layouts collapse, never shrink:** two-column areas (`.split`, `.grid2`) become one column; stat tiles go two per row; a
  list/detail page puts the picked item below the list and scrolls to it.
- **Tables:** a table people act on (buttons in rows) gets `class="stack"` and a `data-label` on each cell → one card per
  row on a phone. Reference tables keep their columns and scroll sideways inside `.table-card`.
- **Touch:** on touch screens (`pointer: coarse`) buttons and nav rows are at least 40 px tall, icon buttons 40 × 40, and
  inputs use 16 px text (smaller text makes iOS zoom in on focus).
- **Heights:** `100dvh` where a panel fills the screen (mobile browser bars change the viewport).
- **Check before release:** every changed screen at ~390 px wide (a phone) and at desktop width, light and dark.

## Writing
Plain words, sentence case, no jargon in labels; one line under each page title saying what the page is for. Errors say what
to do next.

## Safety (non-negotiable)
Data is rendered with `textContent` / elements only — never `innerHTML` — so nothing stored in the brain can inject markup.
Before a release: `node --check` each page's script and click through every page in a browser (brain L-0197).
