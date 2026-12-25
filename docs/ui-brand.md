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
- **Decision cards (Needs you; rewritten v0.31.0 after the owner couldn't tell what he was approving).** The rule: a person
  who has never seen the record must understand, from the card alone, what is being asked, what the evidence is and what
  each button will do. Anatomy, top to bottom:
  1. **Pills:** project · what it is · the date (`decision · Dec 21`). The record id is a small faint link at the end, never
     the headline.
  2. **The question** — ONE plain question in the card's title style (17 px, 650): *Did you decide this?* (an approval whose
     words weren't found as one message) · *Make this official?* (a proposed decision/rule/preference) · *These two say the
     same thing. Keep one?* (duplicate) · *These two disagree. Which is right?* (contradiction) · *Use the shorter wording?* ·
     *Retire this rule?* · *Add the tag X?* · *Keep this as a note?* (a curator question) · *Still wanted?* (stale) · *Is this
     brief too long?* (size). A card never asks two things.
  3. **One `.note` line of context:** why it's here, in a sentence ("An agent recorded this as your decision; your words were
     found, but in two messages").
  4. **`.subject` boxes** (outlined, `--r-sm`): what is being decided, in full — the record's title and text, labelled
     ("THE DECISION", "THE NOTE IT WANTS TO KEEP", "RULE R-0040 · Dec 12"). Two records (duplicate, contradiction, a rule and
     the global rule it repeats, before/after a shortening) sit **side by side** on desktop and stack on a phone, each with its
     id, type, date and the owner's quote if it has one.
  5. **`.evidence` boxes** (muted wash): the actual words from the conversation, each labelled by speaker and time ("YOU, DEC 21
     · HOMELAB", "AGENT") with an **open ›** link to that spot in the chat viewer. Never a bare `[201]` line number or a
     bare record id — a record is always shown with its title.
  6. **`.since` box** (dashed outline, the label in `--warn`): **Changed since:** / **Already recorded:** — newer records that
     affect the answer, each with id + title + date. It informs; it never replaces the card's question.
  7. **`.rec`** (accent-soft wash): **Recommended: <the button's label>** + one sentence that answers the card's question from
     what the card shows.
  8. **Buttons as outcomes:** each button is a two-line `.choice`: the answer in words ("Keep R-0040, retire P-0032") and, in a
     small second line, exactly what happens ("P-0032 stays in history; agents stop reading it"). The recommended one is filled,
     the others outlined; a "No" that changes a record's status is never red unless it deletes something. A button that needs
     words (reword a note, say what changed) opens a small inline editor prefilled with the suggestion, not a browser prompt.
  The **Apply recommendations** card at the top of the page stays (counts per answer, asks first). Groups keep their headings
  but name the question ("Did you decide these? · 4"). On a phone everything stacks in the same order.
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
