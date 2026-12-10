---
name: Plutus
description: A local personal-CFO dashboard set like a letter from the Dutch state; every figure dated and sourced.
colors:
  lint: "#154273"
  lint-hover: "#1d5089"
  lint-ink: "#ffffff"
  lint-ink-2: "#c6d6e8"
  hemelblauw: "#007bc7"
  oranje: "#e17000"
  donkergeel: "#ffb612"
  donkergeel-ink: "#2b2100"
  robijnrood: "#ca005d"
  robijnrood-text: "#a8004d"
  robijnrood-ink-2: "#ffe3ee"
  gain: "#2f7a0a"
  loss: "#c4261b"
  focus: "#01689b"
  ground: "#eef2f7"
  panel: "#ffffff"
  raised: "#e3eaf2"
  ink: "#14243a"
  ink-2: "#3a4f66"
  ink-3: "#56697e"
  rule: "#dbe3ec"
  rule-strong: "#a7b6c7"
  series-3: "#6cb6e0"
  series-4: "#b4d8ee"
  dark-ground: "#0b1624"
  dark-panel: "#12223a"
  dark-raised: "#1a2f4d"
  dark-ink: "#edf2f8"
  dark-ink-2: "#bccadb"
  dark-ink-3: "#93a6bc"
  dark-rule: "#22364f"
  dark-rule-strong: "#3a5573"
  dark-lint-hover: "#1f5590"
  dark-hemelblauw: "#45a6e6"
  dark-link: "#8cc8f2"
  dark-oranje: "#f08a24"
  dark-robijnrood: "#b3004f"
  dark-robijnrood-text: "#ff8fbf"
  dark-robijnrood-ink-2: "#ffd6e6"
  dark-gain: "#7fd05a"
  dark-loss: "#ff8a7d"
  dark-series-3: "#2b77b8"
typography:
  display:
    fontFamily: "-apple-system, BlinkMacSystemFont, Helvetica Neue, Segoe UI, Arial, sans-serif"
    fontSize: "3rem"
    fontWeight: 700
    lineHeight: 1.05
    letterSpacing: "-0.02em"
    fontFeature: "tnum"
  headline:
    fontFamily: "-apple-system, BlinkMacSystemFont, Helvetica Neue, Segoe UI, Arial, sans-serif"
    fontSize: "1.5rem"
    fontWeight: 700
    letterSpacing: "-0.01em"
  title-lg:
    fontFamily: "-apple-system, BlinkMacSystemFont, Helvetica Neue, Segoe UI, Arial, sans-serif"
    fontSize: "1.25rem"
    fontWeight: 700
  title:
    fontFamily: "-apple-system, BlinkMacSystemFont, Helvetica Neue, Segoe UI, Arial, sans-serif"
    fontSize: "1.0625rem"
    fontWeight: 700
    lineHeight: 1.3
  figure:
    fontFamily: "-apple-system, BlinkMacSystemFont, Helvetica Neue, Segoe UI, Arial, sans-serif"
    fontSize: "1.25rem"
    fontWeight: 600
    fontFeature: "tnum"
  body:
    fontFamily: "-apple-system, BlinkMacSystemFont, Helvetica Neue, Segoe UI, Arial, sans-serif"
    fontSize: "0.9375rem"
    fontWeight: 400
    lineHeight: 1.5
    fontFeature: "tnum"
  body-sm:
    fontFamily: "-apple-system, BlinkMacSystemFont, Helvetica Neue, Segoe UI, Arial, sans-serif"
    fontSize: "0.875rem"
    fontWeight: 400
  caption:
    fontFamily: "-apple-system, BlinkMacSystemFont, Helvetica Neue, Segoe UI, Arial, sans-serif"
    fontSize: "0.8125rem"
    fontWeight: 400
  label:
    fontFamily: "-apple-system, BlinkMacSystemFont, Helvetica Neue, Segoe UI, Arial, sans-serif"
    fontSize: "0.75rem"
    fontWeight: 600
    lineHeight: 1.4
rounded:
  bar-end: "2px"
  tag: "3px"
  panel: "4px"
spacing:
  hair: "2px"
  xs: "0.4rem"
  sm: "0.9rem"
  md: "1.25rem"
  lg: "1.5rem"
  gutter: "2rem"
  gutter-mobile: "1rem"
components:
  masthead:
    backgroundColor: "{colors.panel}"
    textColor: "{colors.lint}"
    height: "4rem"
  tab-bar:
    backgroundColor: "{colors.lint}"
    textColor: "{colors.lint-ink-2}"
    height: "3rem"
    padding: "0 1.1rem"
  tab-hover:
    backgroundColor: "{colors.lint-hover}"
    textColor: "{colors.lint-ink}"
  tab-selected:
    backgroundColor: "{colors.ground}"
    textColor: "{colors.lint}"
  button-tool:
    backgroundColor: "transparent"
    textColor: "{colors.lint-ink}"
    rounded: "{rounded.panel}"
    padding: "0.35rem 0.7rem"
    typography: "{typography.caption}"
  button-tool-pressed:
    backgroundColor: "{colors.donkergeel}"
    textColor: "{colors.donkergeel-ink}"
    rounded: "{rounded.panel}"
  panel:
    backgroundColor: "{colors.panel}"
    textColor: "{colors.ink}"
    rounded: "{rounded.panel}"
    padding: "1.25rem 1.5rem 1.5rem"
  attention-field:
    backgroundColor: "{colors.robijnrood}"
    textColor: "{colors.lint-ink}"
    rounded: "{rounded.panel}"
    padding: "1.25rem 1.5rem 1.5rem"
  tab-head-spending:
    backgroundColor: "{colors.oranje}"
    textColor: "{colors.ink}"
    rounded: "{rounded.panel}"
    padding: "1.4rem 1.75rem 1.5rem"
  tab-head-investments:
    backgroundColor: "{colors.hemelblauw}"
    textColor: "{colors.lint-ink}"
    rounded: "{rounded.panel}"
    padding: "1.4rem 1.75rem 1.5rem"
  tab-head-lint:
    backgroundColor: "{colors.lint}"
    textColor: "{colors.lint-ink}"
    rounded: "{rounded.panel}"
    padding: "1.4rem 1.75rem 1.5rem"
  date-tag:
    backgroundColor: "transparent"
    textColor: "{colors.ink}"
    rounded: "{rounded.tag}"
    padding: "0 0.4rem"
    typography: "{typography.label}"
  date-tag-stale:
    backgroundColor: "{colors.donkergeel}"
    textColor: "{colors.donkergeel-ink}"
    rounded: "{rounded.tag}"
    padding: "0 0.4rem"
  date-tag-missing:
    backgroundColor: "transparent"
    textColor: "{colors.ink-3}"
    rounded: "{rounded.tag}"
    padding: "0 0.4rem"
  link-action:
    textColor: "{colors.focus}"
    typography: "{typography.body-sm}"
---

# Design System: Plutus

## Overview

**Creative North Star: "The Letter from the State"**

The weekly money review is set like correspondence from the Dutch central government (Rijkshuisstijl). It has a plain system sans, a lint-blue shell, and flat white panels on a cool blue-grey ground. Every panel opens under its own reference line that gives the date and source of its figures. The page is administrative and calm. Its authority comes from order and from dating every figure, not from decoration. Colour is used the way a public map uses it: a region has a colour, and that colour means one thing everywhere. Lint owns the shell, robijnrood owns attention, hemelblauw carries holdings and income, oranje carries spending, and donkergeel marks anything out of date.

Density is that of a working document: tabular figures, hairline rules between rows, and twelve-column panels that fill the 90rem measure. Depth comes from a white panel sitting on a tinted ground, never from shadow. The light and dark themes share every role. Dark swaps the ground for a deep lint-navy and lifts the accents so they stay legible. The page follows the OS setting until the owner presses the toggle.

The world deliberately rejects the retired star-atlas plate and the KPI-tile-and-donut dashboard.

**Key Characteristics:**
- A lint ribbon hangs at the left of a white masthead and runs into a solid lint tab bar.
- Flat white panels with 4px corners on a blue-grey ground, with no shadows.
- A reference line ("As of", "Source") heads every panel, with a date tag in one of three states.
- Robijnrood is a full colour field for attention. It is never used as a stripe or a badge.
- Each tab opens on its own colour field.
- One system sans, with tabular figures everywhere.
- A 45-degree hatch means uncertain or incomplete data, wherever it appears.

## Colors

The palette is the Rijkshuisstijl set: lint blue for the shell, a few government signal colours for meaning, and cool blue-greys for everything else. Each theme defines every role under the same CSS custom property. The frontmatter keys prefixed `dark-` are the dark-theme values of the same roles.

### Primary
- **Lint Blue** (lint): the masthead ribbon, the tab bar, the first data series, and the heads of the Changes and Sources tabs. It keeps the same value in dark mode. There, the lint tab-head field steps up to lint-hover so that it separates from the navy ground.
- **Lint Hover** (lint-hover / dark-lint-hover): hover and press on tabs and tool buttons inside the bar.

### Secondary
- **Hemelblauw** (hemelblauw / dark-hemelblauw): the series colour for holdings, income, the net-worth line, mix bars, meters and goal capacity, and the date-tag outline. In light mode the series ramp is lint, hemelblauw, series-3, series-4, ink-3 and rule-strong. In dark mode it runs from light to deep: dark-link, dark-hemelblauw, dark-series-3, lint-hover, dark-ink-3, dark-rule-strong.
- **Oranje** (oranje / dark-oranje): spending, used for bars, the payment barcode and the Spending tab-head field.

### Tertiary
- **Robijnrood** (robijnrood / dark-robijnrood): the attention field and its out-of-limit marks (meter dot over its band, capacity over 100%). On the field, text is white and secondary text is robijnrood-ink-2. On a white panel, robijnrood-text is the readable form (alert tags, attention glyphs).
- **Donkergeel** (donkergeel): out of date. It fills the stale date tag, the pressed tool button, and the 55% hatch. Its ink is donkergeel-ink. It keeps the same value in both themes. In dark mode it also serves as the focus ring.

### Neutral
- **Ground** (ground / dark-ground): the page behind the panels. It is cool and tinted, never white.
- **Panel** (panel / dark-panel): every container and the masthead.
- **Raised** (raised / dark-raised): row hover, the selected chart column, and empty meter tracks.
- **Ink, Ink 2, Ink 3** (ink / ink-2 / ink-3 and dark equivalents): headings and figures, then running text, then captions and axis ticks. In light mode, headings use lint. In dark mode they use dark-ink.
- **Rule, Rule Strong** (rule / rule-strong): hairlines between rows and under reference lines, then totals, axes and the missing-date dash.
- **Gain, Loss** (gain / loss): green and red text for returns and changes. They are always paired with a sign, so colour is never the only signal.
- **Focus / Link** (focus; dark-link in dark): link-actions and the light-theme focus ring.

### Named Rules
**The Colour Owns a Region Rule.** Each signal colour has one meaning across the page. Lint is the shell, robijnrood is attention, hemelblauw is holdings and income, oranje is spending, and donkergeel is out of date. A new surface must not borrow one of these colours for a different meaning.

**The Robijnrood Field Rule.** Attention is a full robijnrood panel with white text. It is never a red stripe, a left border or a badge on a white card. On white, robijnrood appears only as text or outlines in robijnrood-text.

**The Yellow Means Old Rule.** Donkergeel fills only things that are out of date or a toggled-on state. It is never decoration.

## Typography

**Display Font:** the system sans (-apple-system, BlinkMacSystemFont, with Helvetica Neue, Segoe UI and Arial as fallbacks)
**Body Font:** the same family
**Label/Mono Font:** none; labels use the same sans

**Character:** One plain government sans for everything. Hierarchy comes from weight and size, never from a second family. Figures are tabular across the whole body so that columns of money line up.

### Hierarchy
- **Display** (700, 3rem, 1.05, -0.02em): the headline figure, which is net worth. It drops to 2.25rem on mobile and is 2.5rem on the year-review page.
- **Headline** (700, 1.5rem, -0.01em): tab-head and section-head titles on their colour fields.
- **Title Large** (700, 1.25rem): the wordmark and the attention-field heading.
- **Title** (700, 1.0625rem, 1.3): panel headings, in lint (light) or ink (dark).
- **Figure** (600, 1.25rem): secondary figures in key-value grids.
- **Body** (400, 0.9375rem, 1.5): running text and tab labels. Lead notes are capped at 70ch and sub-notes at 75ch.
- **Body Small** (400–600, 0.875rem): tables, bar lists, link-actions and attention text.
- **Caption** (400, 0.8125rem): figure labels, sub-notes, tool buttons, legends and the footer, in ink-3 or ink-2.
- **Label** (600, 0.75rem, 1.4): the reference line, table headers and date tags. Sentence case, no tracking, never uppercase. Chart ticks are 11px in ink-3.

### Named Rules
**The One Sans Rule.** Every role uses the single system stack. Do not add a display face, a serif or a mono.

**The Tabular Figures Rule.** `font-variant-numeric: tabular-nums` is set on the body and on chart ticks. Figures always align in columns.

## Layout

The page is a centred measure of 90rem with 2rem side gutters, or 1rem below 48rem. The masthead is 4rem tall. The lint ribbon is a 2.75rem-wide block (2.25rem on mobile) that hangs from the top edge at the left gutter, and the wordmark sits 4.25rem in from that gutter. The tab bar below is 3rem tall and sticky. Its tabs start in line with the wordmark, and the tool buttons sit at the right.

Content is a twelve-column grid with a 1.25rem gap. Panels span 4, 5, 6, 7, 8 or 12 columns. On Overview, row one is net worth at 7 beside the attention field at 5, and row two is three panels at 4. Below 68rem every panel spans the full width. Below 48rem panel padding tightens to 1rem / 1rem / 1.25rem, key-value grids go to two columns, and the tab strip scrolls under a right-edge fade mask.

The spacing rhythm is 0.4rem inside tags and chips, 0.9rem below the reference line and between key-value rows, 1.25rem for grid gaps and the top of panels, and 1.5rem for panel sides and bottom. Tab heads sit 1.5rem below the bar.

**The Reference Line Rule.** Every panel opens with a reference line: a bold label and a date tag (for example "As of", "Bank data through", "Checked" or "Prices"), then "Source" with the producing tool. It is 0.75rem, separated from the content below by a 1px rule. A panel that shows figures without this line is incomplete.

## Elevation & Depth

The system is flat. Panels, fields and the masthead have no shadow. Depth comes only from tone: a white (or panel-navy) surface on a tinted ground, with raised for hover and selection. The one shadow in the build is on the chart tooltip, a transient layer that floats over the content.

### Shadow Vocabulary
- **Tooltip float** (`box-shadow: 0 6px 18px -6px rgba(11, 22, 36, .35)`): only on the pointer tooltip, which also has a 1px rule-strong border and a 4px radius.

### Named Rules
**The Flat Panel Rule.** Panels, colour fields and buttons never get a shadow. If something needs separating, use the ground tint or a 1px rule.

## Shapes

Corners are small and administrative. Panels, colour fields, tool buttons, the tooltip and dashed "not available" boxes use 4px. Tags, chips, the stacked mix bar and the selected chart column use 3px. The ends of horizontal bars, legend keys and capacity meters use 2px. Bars are square at their origin and rounded only at the far end. The meter's actual-value dot is the only circle (12px, ringed in the panel colour). Rules are 1px hairlines. Totals add a 2px rule-strong underline.

**The Hatch Rule.** A 45-degree hatch means the data behind it is uncertain or incomplete: a month that has not finished, or spending with no category yet. A fact such as being over budget is not uncertain: it gets the alert tag, never the hatch. On table cells it is a donkergeel hatch at 55% (5px gap, 2px line) behind the content. On a figure it runs as a 0.3em hatched band under the digits, so the number stays readable in both themes. On bars it is an outlined bar hatched in its own series colour. Use it for nothing else, and always pair it with words that say why ("not finished", "no category yet").

**The Three-State Date Rule.** A date tag is outlined in hemelblauw when current, filled donkergeel with ", out of date" appended when stale, and dashed in rule-strong and struck through when missing. One mark serves every state. Do not add icons, dots or colours beside it.

## Components

### Buttons
Quiet, and they live inside the lint bar.
- **Shape:** gently squared (4px).
- **Tool button:** transparent with white text, a 1px border at 34% white, caption size, a 15px stroked inline-SVG icon and a label. Below 68rem the label hides and only the icon remains.
- **Hover:** lint-hover fill with a lint-ink-2 border, only on fine pointers (`@media (hover: hover) and (pointer: fine)`).
- **Pressed toggle** (Hide amounts on): donkergeel fill with donkergeel-ink text.
- **Active:** `transform: scale(.97)` over 160ms with the ease-out curve.
- **Link-action** ("All spending", "Details"): 0.875rem, weight 600, link colour, underlined with a 0.2em offset. It gets the same .97 press.

### Chips
- **Date tag:** see the Three-State Date Rule. It uses the label type and a 3px radius.
- **Neutral tag** ("synthetic demo data", "old price"): weight 500, rule-strong border, ink-2 text. The alert variant uses robijnrood-text for both border and text.
- **Attention chip:** on the robijnrood field, a 1px border at 30% white, a 3px radius and caption-size white text. It names the instruments in a grouped item.

### Cards / Containers
- **Corner Style:** 4px.
- **Background:** panel. The attention field is robijnrood.
- **Shadow Strategy:** none (Flat Panel Rule).
- **Border:** none. "Not available" boxes use a 1px dashed rule-strong border.
- **Internal Padding:** 1.25rem top, 1.5rem sides and bottom.

### Navigation
Six tabs at body size on the solid lint bar, in lint-ink-2. Hover fills lint-hover with white text (fine pointers only). The selected tab takes the ground colour with lint text in weight 600, so it reads as a tab cut into the page below. Focus inside the bar is a donkergeel outline inset 3px. Arrow keys, Home and End move between tabs. A tab chosen with the pointer enters with a 200ms ease-out rise (6px, from opacity 0). A tab chosen with the keyboard appears at once.

### Tab-head colour field
Every tab except Overview opens on a full-width 4px field with 1.4rem / 1.75rem padding, carrying the headline title and a lead note. Spending uses oranje with ink text. Investments and Net worth use hemelblauw with white text. Changes and Sources use lint with white text. In dark mode every field steps to a shade that sits on the navy ground, each with white text at AA or better: oranje to #a85400, hemelblauw to #01689b, lint up to lint-hover (#1d5089).

### Tables and bar lists
Tables are body-small. Headers are label-size ink-3 text over a rule-strong line, sortable with a CSS triangle. Rows are separated by rule hairlines, and the first and last columns sit flush with the panel's inner edge. Row hover is raised (fine pointers only). The total row has a rule-strong rule above and a 2px rule below. Inline value bars are 10px tall with 2px ends. When the pointer hovers a row, its bar brightens (`brightness(1.25) saturate(1.1)`), so row and bar light together.

### Charts
Inline SVG drawn in the system sans. Grid lines are rule, axes rule-strong, and ticks 11px ink-3. In the monthly chart, income is an outlined bar and spending a filled oranje bar, so the two are told apart by form as well as colour. The selected month sits on a raised column. Every payment is drawn as a one-pixel oranje line on a single baseline (the payment barcode). Target meters show a 2px rail, a band at 30% hemelblauw, a 2px ink target tick and the actual-value dot, which turns robijnrood when it falls outside the band. Every chart is backed by a table with the same figures.

### Motion
- Tab entrance: 200ms `cubic-bezier(.23, 1, .32, 1)`, on pointer choice only.
- Press: scale .97 over 160ms on tool buttons and link-actions.
- Colour transitions: 150ms ease on tabs, buttons and rows. Hover states are gated to fine pointers.
- Theme switch: a `document.startViewTransition` cross-fade of 220ms on the root. The page boots with transitions disabled so nothing animates into its first state.
- Tooltip: 125ms fade with a scale up from .97.
- Reduced motion: only opacity and colour transition, the tab entrance becomes a 150ms fade, and the press scale, tooltip scale and view transition are removed.

## Do's and Don'ts

### Do:
- **Do** open every panel with the reference line and a three-state date tag.
- **Do** keep panels flat white (or panel-navy) at 4px on the tinted ground, with no shadow.
- **Do** put attention on a full robijnrood field with white text, grouping related items into one row with chips.
- **Do** give each new tab a head on one of the three fields (oranje, hemelblauw, lint) that matches its subject's colour.
- **Do** mark uncertain data with the 45-degree hatch and words that say why.
- **Do** define every colour as a role token in both themes, and follow `prefers-color-scheme` until the toggle is pressed.
- **Do** gate hover to `(hover: hover) and (pointer: fine)`, and give every animation a reduced-motion fallback.
- **Do** pair gain and loss colours with a sign, and pair series colours with form (outline versus fill) or a table.

### Don't:
- **Don't** add shadows to panels, fields or buttons. The tooltip float is the only shadow.
- **Don't** add a second typeface, uppercase tracked labels, or kickers above headings. The reference line is the only line above a title.
- **Don't** use robijnrood as a stripe, side border or decorative accent.
- **Don't** use donkergeel or the hatch for anything other than out-of-date or uncertain data (and the pressed toggle).
- **Don't** bring back the star-atlas plate, KPI tiles or donut charts.
- **Don't** animate a keyboard-chosen tab, or animate anything into its first painted state.
