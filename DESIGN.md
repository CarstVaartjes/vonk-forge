---
name: Vonk Forge Control
description: A precision Spark workcell for inspecting live and desired local AI state.
colors:
  bg: "#090a09"
  recess: "#060706"
  panel: "#121412"
  panel-2: "#0f110f"
  raised: "#1a1d19"
  hover: "#20231e"
  line: "#262924"
  line-strong: "#3a3e36"
  line-control: "#666b5f"
  ink: "#f2efe8"
  muted: "#aaa396"
  faint: "#958e80"
  green: "#76b900"
  green-text: "#a3d93a"
  green-ink: "#0b0d08"
  gold: "#d9b56f"
  gold-text: "#d9b56f"
  ok: "#a3d93a"
  warn: "#ffb347"
  bad: "#ff7a6b"
  info: "#8fc4ff"
  model-ink: "#f2efe8"
  mem-model: "#f2efe8"
  mem-system: "#7f7a6e"
  track: "#2a2e27"
  series-1: "#6aa82e"
  series-2: "#4a8ae6"
  series-3: "#c4862c"
  series-4: "#c765ac"
  neutral-series: "#8d877a"
  grid: "#23261f"
  axis: "#958e80"
typography:
  display:
    fontFamily: "Onest Variable, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif"
    fontSize: "clamp(1.55rem, 3vw, 2.2rem)"
    fontWeight: 700
    lineHeight: 1
    letterSpacing: "-0.04em"
  headline:
    fontFamily: "Onest Variable, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif"
    fontSize: "1.15rem"
    fontWeight: 760
    lineHeight: 1.15
    letterSpacing: "-0.035em"
  title:
    fontFamily: "Onest Variable, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif"
    fontSize: "1rem"
    fontWeight: 800
    lineHeight: 1.2
    letterSpacing: "normal"
  body:
    fontFamily: "Onest Variable, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif"
    fontSize: "0.875rem"
    fontWeight: 400
    lineHeight: 1.5
    letterSpacing: "normal"
  label:
    fontFamily: "Onest Variable, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif"
    fontSize: "0.7rem"
    fontWeight: 800
    lineHeight: 1.2
    letterSpacing: "0.08em"
rounded:
  card: "1rem"
  inner: "0.625rem"
  control: "0.5rem"
  pill: "999px"
spacing:
  compact: "0.35rem"
  control: "0.65rem"
  fixture: "0.75rem"
  section: "1rem"
  shell: "1.25rem"
components:
  button-primary:
    backgroundColor: "{colors.green}"
    textColor: "{colors.green-ink}"
    rounded: "{rounded.control}"
    padding: "0.7rem 1rem"
  button-secondary:
    backgroundColor: "transparent"
    textColor: "{colors.ink}"
    rounded: "{rounded.control}"
    padding: "0.7rem 1rem"
  search-input:
    backgroundColor: "{colors.recess}"
    textColor: "{colors.ink}"
    rounded: "{rounded.control}"
    padding: "0.7rem"
  nav-link-active:
    backgroundColor: "{colors.raised}"
    textColor: "{colors.green-text}"
    rounded: "{rounded.inner}"
    padding: "0.65rem 0.75rem"
  status-pill-healthy:
    backgroundColor: "{colors.raised}"
    textColor: "{colors.green-text}"
    rounded: "{rounded.pill}"
    padding: "0.25rem 0.55rem"
  spark-workcell:
    backgroundColor: "{colors.panel}"
    textColor: "{colors.ink}"
    rounded: "{rounded.card}"
    padding: "1rem"
---

# Design System: Vonk Forge Control

## Overview

**Creative North Star: "The Spark Workcell"**

Vonk Forge feels like a local AI CNC-machine inspection board: a powder-coated graphite control shell with restrained champagne hardware cues. The shell is calm and compact; live fleet state, installed and running models, and discrepancies read like a job sheet of aligned rows.

Precision comes from rows, rails, thin dividers, tabular measurements, and exact state language rather than ornamental dashboard chrome. NVIDIA green is deliberately scarce and belongs to positive health, readiness, and safe primary action. Amber requests attention, red proves failure, and blue identifies installed or informational state; text and structure always repeat the meaning.

**Key Characteristics:**

- Graphite hardware shell with champagne separators and labels.
- One graphite surface family; state is carried by words, dots, and edges.
- Dense, aligned operating rows with generous local whitespace.
- Green reserved for positive health, readiness, and safe action.
- Flat fixtures first; ambient depth only where hierarchy requires it.

## Colors

The palette is one graphite operating shell with a small state vocabulary that text and shape reinforce.

**Themes.** Dark is the first theme and light is a designed one (warm paper, darker green, gold, warning and series steps, not an inversion). Every colour token is one `light-dark(light, dark)` pair in `:root` of `control/web/src/styles.css`, the single owner of both values. The system setting decides until the owner picks with the top-bar switch; `lib/theme.ts` then stores the pick per browser and sets `data-theme`; the blocking `public/theme-init.js` applies the stored pick before first paint so a light-mode owner never sees a dark flash. Glows (the live-dot halo) are dark only. A new colour is added as a pair, never as a hex outside `:root`.

### Primary

- **NVIDIA Action Green:** The scarce primary accent for healthy, ready, or safe-to-apply states and the main affirmative action.
- **Charged Green:** A lighter green for legible positive text and active detail against graphite.
- **Green Ink:** The near-black foreground used on solid green controls.

### Secondary

- **Champagne Titanium:** A restrained hardware cue for authority notes, separators, and quiet contextual metadata; never an operational state.
- **Aged Titanium:** The muted companion for low-priority shell copy.

### Tertiary

- **Attention Amber:** Drift, delay, capacity concern, and operator attention.
- **Proven Failure Red:** Offline, blocked, degraded, or failed evidence only.
- **Installed Blue:** Installed state and neutral informational evidence.

### Neutral

- **Graphite Base:** The page ground behind the controller.
- **Sidebar Graphite:** The distinct header bar behind the navigation.
- **Panel Graphite:** The default dark fixture and form surface.
- **Raised Graphite:** Selected or hovered structural layers that remain subordinate to state color.
- **Recessed Graphite:** Search wells, metric cells, and inset evidence areas.
- **Structural Line / Strong Structural Line:** Thin separators and control outlines that carry most grouping.
- **Primary Text / Muted Text / Subtle Text:** The three-level graphite-surface text hierarchy.

### Light theme

The front-matter above is the dark set. The light set follows the system setting until the owner picks one (theme switch in the top bar); every token is one `light-dark(light, dark)` pair in `:root`, so the two never drift. Tokens not listed here (`green`, `green-ink`, `gold`) are the same in both themes.

| Token | Light | Dark |
|---|---|---|
| `bg` | `#f3f1ea` | `#090a09` |
| `recess` | `#ebe8df` | `#060706` |
| `panel` | `#ffffff` | `#121412` |
| `panel-2` | `#fbfaf6` | `#0f110f` |
| `raised` | `#f6f4ee` | `#1a1d19` |
| `hover` | `#efece4` | `#20231e` |
| `line` | `#e1ddd1` | `#262924` |
| `line-strong` | `#cbc5b6` | `#3a3e36` |
| `line-control` | `#857f70` | `#666b5f` |
| `ink` | `#171813` | `#f2efe8` |
| `muted` | `#55524a` | `#aaa396` |
| `faint` | `#6b675d` | `#958e80` |
| `green-text` | `#3d6a00` | `#a3d93a` |
| `gold-text` | `#7d5c12` | `#d9b56f` |
| `ok` | `#3d6a00` | `#a3d93a` |
| `warn` | `#8f5200` | `#ffb347` |
| `bad` | `#b3261e` | `#ff7a6b` |
| `info` | `#1c5fb0` | `#8fc4ff` |
| `model-ink` | `#171813` | `#f2efe8` |
| `mem-model` | `#1f201b` | `#f2efe8` |
| `mem-system` | `#7d786c` | `#7f7a6e` |
| `track` | `#e6e2d8` | `#2a2e27` |
| `series-1` | `#4f8a1a` | `#6aa82e` |
| `series-2` | `#2f6fd0` | `#4a8ae6` |
| `series-3` | `#a86a12` | `#c4862c` |
| `series-4` | `#b04a94` | `#c765ac` |
| `neutral-series` | `#8b867a` | `#8d877a` |
| `grid` | `#ebe8df` | `#23261f` |
| `axis` | `#6b675d` | `#958e80` |

### Named Rules

**The Green Means Go Rule.** Reserve green for positive health, readiness, and safe primary action; never use it as general decoration or as the only state signal.

**The Free Memory Rule.** Unified memory warns on what is left, not on what is used: a model that owns the Spark makes it 92 % full, which is normal. Under 8 GiB free is a warning and under 4 GiB serious, each with its own word and shape. GPU and disk meters keep the 90 % rule. The memory bar splits Models, System and Free; when the Spark does not report the split it is Used and Free.

## Typography

**Display Font:** UI Sans (with system-ui and platform sans-serif fallbacks)
**Body Font:** UI Sans (with system-ui and platform sans-serif fallbacks)
**Label/Mono Font:** UI Monospace (with SFMono-Regular, Consolas, and monospace fallbacks) for identifiers and exact technical evidence only.

**Character:** The system uses one hard-working sans family, tight headings, compact body text, and tabular numerals. Hierarchy comes from weight, alignment, and density rather than a decorative display face.

### Hierarchy

- **Display** (700, fluid compact display, tight line-height): Library-level titles and the rare page title that must orient a whole workspace.
- **Headline** (760, compact, tight tracking): Command titles, workcell headings, and primary section names.
- **Title** (800, compact): Spark names, recipe names, and decisive fixture labels.
- **Body** (400, compact, 1.45 line-height): Operational explanations, helper text, and result context; keep paragraphs narrow enough to scan inside their fixture.
- **Label** (800, widely tracked, uppercase): Measurement headings, field labels, table axes, and small control categories.

### Named Rules

**The Measure Before Decorate Rule.** Use tabular numerals for counts, capacity, percentages, versions, and timestamps; use monospace only for identifiers, digests, and commands.

## Layout

The shell is a sticky graphite header above a centered content frame capped at 88rem. Main padding is fluid, and working surfaces favor grid rows, aligned facts, and dividers over independent floating cards. Overview (`/`, `/fleet`, `/overview`) leads with the workload: one unit per running workload with a card for each Spark that carries it (idle Sparks as cards of their own), the fleet summary line above, Needs attention and Serving now in the right column (first on a phone). Workloads (`/workloads`) is one line per workload (alias, title, state, its Sparks, speed now with a 30-minute trace, requests running and waiting at the engine, tokens in 24 hours, the models memory of each Spark); its title opens the unit without repeating the row (no header or figures again, only the Spark strip) and, under it, the engine panel: one chart per catalogue metric the engine (or gateway, marked "est.") reports for that alias, with one range and one cursor; a metric with no samples for the alias is not drawn. Below, "All Sparks": a Spark search and one sortable table with a row per Spark (state, unified memory, GPU, disk, running recipes), then the fleet trends. A workload's speed is the first of the engine's measured decode throughput, the gateway's generated tokens per second, then requests per second that the Controller has a latest value for (one rule, `leadReading`, shared with the Overview hero). Needs-attention items carry no buttons. The Overview status line (the same text `vonkctl fleet` prints) is joined by a link "N unsuccessful" to Activity filtered to unsuccessful events (`/activity?status=unsuccessful`) when the operations the Activity rail reads include unsuccessful ones. A fleet figure with no reading is a muted dash; once the read has finished it carries a plain reason ("No inference traffic" when the gateway answers without traffic, "Gateway metrics unavailable" when it does not), never a display-size "Not reported". On Workloads the Trends heading, range switch and Refresh share one header row; the Spark search appears only with more than four Sparks; a certificate that has expired (renewal failed) is one warning banner under the page header, and time left alone is never a warning. A Spark's page lists storage rows as name and size on one baseline (the size never wraps), leaves its cards top-aligned, offers "Load a workload from Library" on an empty Serving card, draws a sparkline only from three samples, and shows the Logs command as a copyable command block. Activity puts the Timeline | Table switch in the page header, offers Refresh operation only on an unfinished operation that does not update itself (an operation that says "Updates automatically" has no button), makes Refresh activity a secondary button (green is for the page's affirmative action, not a re-read), shows no category kicker above event titles (the Area filter carries it), draws each timeline event as one compact line of title, status, operator, target and time (details stay in the disclosures), summarises counts with the tiles only (no outcome bar), and keeps search, Area, Status and "More filters" (which counts Sort) on one row; the Controller cuts failure summaries at a word.

At 54rem the shell becomes a compact top bar and action groups stack. Below 54rem each Spark row of the fleet table becomes a stacked block (label beside value) instead of a table row, so labels are never shrunk past legibility. At 34rem primary actions become full-width and dense legends become two columns. Horizontal overflow is confined to explicit data regions; the document itself never scrolls sideways.

Spacing follows a compact operating rhythm: small control gaps, roughly three-quarter-rem fixture padding, one-rem section separation, and 1.25rem shell spacing. Touch targets remain at least 2.75rem (44px) where interaction is primary.

### Named Rules

**The Rows Before Cards Rule.** Use rows, rails, and dividers for repeated operational facts; introduce a card only when it represents a complete inspectable fixture.


## Elevation & Depth

The system is flat by default. Tonal layering, a one-pixel structural line, and an occasional strong top or left edge do most of the hierarchy work. Ambient shadows are reserved for complete fixtures, selected workcells, and modal overlays; they never substitute for grouping or state.

### Shadow Vocabulary

- **Fixture Ambient** (`0 1.4rem 4rem #0002, inset 0 1px #ffffff0b`): Dark Spark and recipe fixtures that need quiet separation from the shell.
- **Overlay Ambient** (`0 2rem 6rem #000b`): Dialogs and consequential control overlays only.

### Named Rules

**The Ambient Only Rule.** Keep shadows soft and material; structure comes from tonal planes, lines, and strong edges rather than hard offsets.

## Shapes

Controls use gently machined corners, repeated fixtures use medium curves, and complete boards use the broadest corners. Pills are reserved for compact status, counts, and state filters. Tables and their cells stay square inside their enclosing fixture so the grid reads as one instrument rather than a pile of cards.

### Named Rules

**The Fixture Corners Rule.** Apply curvature to the outside silhouette; keep internal rows and table cells square and separated by lines.

## Components

### Buttons

- **Shape:** Compact machined control corners with a 44px minimum interactive height.
- **Primary:** NVIDIA green with dark green ink and compact horizontal padding; one clear affirmative action per local decision area.
- **Hover / Focus:** Secondary controls lift tonally on hover; all variants use the one focus ring, `outline: 3px solid var(--focus)` at a three-pixel offset (`--focus` is `--gold-text`; the public site uses the same ring and values). Ghost (`.button.quiet`) is the style for secondary row actions: muted text, no border, a tonal fill on hover; the site's `.button.quiet` matches.
- **Secondary:** Transparent graphite control with a strong structural border; use for inspection, cancellation, and alternate paths.

### Chips

- **Style:** Status is a small shape and the word, never a filled pill: filled circle with a soft ring is ok (green), diamond is warning (amber), square is failure (red), triangle is information (blue), hollow circle is neutral or unknown. Tones are named `ok`, `warn`, `bad`, `info`, `neutral`.
- **State:** The word always repeats the meaning; the shape and colour never carry it alone.
- **Hardware status:** The Library's qualification badge is green for every status the release vocabulary counts as verified (Working, and Re-check: worked on hardware, updated since, awaiting a re-test); a dashed border marks one updated since its last pass (`qualification.changed`), and the "Last passed" line names what changed. Fix to verify is amber, Failed: recipe is red, Not yet verified (never tested here) is neutral.
- **Expired:** An API key whose expiry has passed shows a `bad` Expired chip in its Expires cell and its other cells are dimmed (actions stay full strength). Absent times read `Never`, in that one casing.

### Links

- **Ink:** Plain in-text links use the `--link` token (warm champagne in the dark theme, deep champagne brown in the light theme, AA on every surface) with a one-pixel underline at a three-pixel offset. Hover and focus move to `--link-hover` (the green text token) and thicken the underline; the three-pixel focus outline stays. Links inside components keep their component colour; the browser default blue is never used.

### Cards / Containers

- **Corner Style:** Medium fixture corners for inspectable Spark and recipe units; broad panel corners for complete workspaces.
- **Background:** Graphite panels in the shell.
- **Shadow Strategy:** Flat at rest unless the component is a complete fixture or overlay.
- **Border:** One-pixel structural lines, with a state-colored strong edge when the whole fixture carries health.
- **Internal Padding:** Three-quarter-rem to one-rem density, increasing only for complete workcells.

### Inputs / Fields

- **Style:** Recessed graphite background, strong one-pixel border, compact control corner, and full-width treatment inside search/filter rails.
- **Focus:** High-contrast three-pixel focus outline with offset; selection and caret use green without removing the visible structural border.
- **Error / Disabled:** Error copy and border use proven-failure red; disabled controls remain readable and visibly muted, never merely hidden.

### Library Toolbar

**The shared Spark-count bar** (Library and the site's Recipes and Models are one pattern, aligned by values because the repos cannot share code): one `segmented` group of 50px height (a 1px `--line-strong` border, 2px padding on `--recess`, 44px segments at `--r-ctl`); each segment is its label (0.875rem) with the recipe or model count inline after it in `--muted` (0.6875rem), never a numeral twice; the selected segment is `--raised` with `--ink` text and a 1px `--line-control` inset ring; the operator's fleet size carries a gold "yours". Segments sit 0.2rem apart. The site's `SparkPicker` (compact) uses the same values except that its segment width stays flexible (the segments share the row), with a screen-reader-only noun after the count. A segment's accessible name contains its visible text ("yours").

The Library (Models and Recipes) has one toolbar, never two filter zones: a wide search with a fully visible placeholder, one segmented Spark-count control (the shared `segmented` class, the operator's fleet size marked "yours"), two 44px pill toggles ("Fits fleet", "Cached only") with ordinary-size checkboxes, and one Filters disclosure holding Family, Engine, Creator, Quantization, Capabilities, Version, Publisher, Alignment, Exact model, Updated and Sort. No filter appears twice; the URL stays the single owner of filter state. Release, sync state and storage-polling cadence are one quiet status line in the page header ("Recipe library v5.2.0 current, synced 2 hours ago") with commit, counters and storage cadence in a Details disclosure that opens by itself when the sync is not current. Long lists show one page and a "Show more" button. Model counts count Models: quantization variants fold into their Model by the display lineage (`family/line/model`); a model without lineage (helper, drafter, encoder) is not a Model and is left out of every count.

### Navigation

The header holds the brand mark (a link to Overview), Overview, Workloads, Library, and Activity as primary destinations, and the administrator menu. Links are compact; the active location uses a tonal field, while hover changes the graphite plane. On narrow screens the header stays one compact row with the icons hidden.

The administrator menu is four uniform left-aligned rows (download CLI token, API keys, Documentation, Logout) with a tonal hover fill and no row borders; a one-pixel separator sits above Logout. The avatar initial is centred in its circle. The programmatic heading focus on route change draws no outline for mouse navigation and keeps the focus ring for keyboard focus.

### Named Rules

**The State Before Control Rule.** Show health, current workload, capacity, and live-versus-desired evidence before presenting the action that changes them.

## Glossary

One word per thing, in the Controller, `vonkctl`, the site and the docs (owner decision, 20 Nov 2026).

- **Load**: the profile verb. A profile is loaded onto the fleet (`profile load`).
- **Refresh / Retry**: Refresh is a manual re-read of data that is correct but may be stale (it may carry the noun: "Refresh status"). Retry is the action offered after a read or an operation failed. No other verb ("Try again", "Check", "Review again") stands for either one. A surface that updates itself offers neither unless its last read failed.
- **Remove / Delete / Revoke**: Remove is for anything stored or enrolled (cached models and recipes, installations, Sparks). Delete is only for user-authored saved profiles. Revoke is only for credentials (client keys, enrollment grants). The Controller, `vonkctl` and the web interface use the same word for the same thing.
- **Controller**: the host that runs the control plane and serves the web interface.
- **Overview / Workloads**: the two views of where things run. Overview leads with the workload per Spark; Workloads is one line per workload.
- **Capabilities**: what a model or recipe can do.
- **Family**: the model lineage a model belongs to (Family, Line, Model, Variant).
- **Quantization**: the weight precision of a variant.
- **Creator**: who published the model or recipe.
- **Dates**: written "20 Nov 2026" (day, abbreviated month, year).

## Do's and Don'ts

### Do:

- **Do** keep operational text on solid graphite surfaces with WCAG 2.2 AA contrast.
- **Do** pair every color-coded state with explicit words and, where useful, a dot, border, or edge.
- **Do** preserve exact alignment and tabular numerals across counts, measurements, and table cells.
- **Do** confine horizontal scrolling to an explicit data region and provide a stacked mobile representation where a table would not fit.
- **Do** honor reduced motion and keep visible focus unobscured.

### Don't:

- **Don't** use green as ambient decoration, a generic brand wash, or an unsupported success claim.
- **Don't** put texture, metallic noise, or champagne fields behind operational text.
- **Don't** use shadow as the primary grouping device or scatter floating rounded cards across dense data.
- **Don't** compress a desktop table until labels or touch targets become illegible.
- **Don't** encode healthy, warning, blocked, installed, or running state through color alone.
- **Don't** introduce eyebrow or kicker labels above headings, or glyph-style icons in place of the established icon system; use direct headings and recognizable visual controls.
