---
name: SureShift
description: A clear wayfinding system for CRM and spreadsheet migrations.
colors:
  primary: "#356bd1"
  navy: "#10254a"
  navy-deep: "#0a1935"
  navy-active: "#1b3767"
  source: "#b54251"
  mapping: "#356bd1"
  checks: "#8b550d"
  completion: "#14785c"
  ink: "#17243b"
  muted: "#5a6a83"
  paper: "#f2f5fa"
  surface: "#ffffff"
  line: "#dce4ef"
  source-soft: "#fceef0"
  mapping-soft: "#eaf1ff"
  checks-soft: "#fff4df"
  completion-soft: "#e8f5ef"
typography:
  display:
    fontFamily: "Inter, Segoe UI, system-ui, sans-serif"
    fontSize: "clamp(2.5rem, 4.4vw, 4.25rem)"
    fontWeight: 720
    lineHeight: 1.05
    letterSpacing: "-0.045em"
  title:
    fontFamily: "Inter, Segoe UI, system-ui, sans-serif"
    fontSize: "1.8rem"
    fontWeight: 740
    lineHeight: 1.2
    letterSpacing: "-0.035em"
  body:
    fontFamily: "Inter, Segoe UI, system-ui, sans-serif"
    fontSize: "0.9375rem"
    fontWeight: 400
    lineHeight: 1.55
  label:
    fontFamily: "Inter, Segoe UI, system-ui, sans-serif"
    fontSize: "0.82rem"
    fontWeight: 650
rounded:
  sm: "0.55rem"
  md: "0.65rem"
  lg: "0.9rem"
  xl: "1rem"
spacing:
  xs: "0.5rem"
  sm: "0.75rem"
  md: "1rem"
  lg: "1.5rem"
  xl: "2.25rem"
components:
  button-primary:
    backgroundColor: "{colors.primary}"
    textColor: "{colors.surface}"
    rounded: "{rounded.md}"
    height: "2.5rem"
    padding: "0 1rem"
  input-default:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.sm}"
    height: "2.65rem"
    padding: "0 0.85rem"
  card-default:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.lg}"
    padding: "1.5rem"
  nav-item-active:
    backgroundColor: "{colors.navy-active}"
    textColor: "{colors.surface}"
    rounded: "{rounded.sm}"
    height: "2.9rem"
    padding: "0.65rem 0.85rem"
  route-node-source:
    backgroundColor: "{colors.source}"
    rounded: "50%"
    size: "1rem"
  route-node-mapping:
    backgroundColor: "{colors.mapping}"
    rounded: "50%"
    size: "1rem"
  route-node-checks:
    backgroundColor: "{colors.checks}"
    rounded: "50%"
    size: "1rem"
  route-node-completion:
    backgroundColor: "{colors.completion}"
    rounded: "50%"
    size: "1rem"
---
# Design System: SureShift

## Overview
**Creative North Star: "The Migration Atlas."**

SureShift should make a complex migration feel navigable. A midnight workspace frame establishes where the specialist is; bright, calm work surfaces make each decision legible; a fine route line keeps source, mapping, checks, and completion connected. This replaces generic admin-template chrome with purposeful wayfinding while retaining familiar controls.

The interface serves client administrators and migration specialists across connection, spreadsheet, mapping, validation, execution, reporting, and guidance tasks. Keep the next action clear, show meaningful progress, and let the existing product workflow—not decorative novelty—supply the visual interest.

**Key Characteristics:**
- Midnight workspace chrome around ice-white working surfaces.
- Four functional route inks: coral source, cobalt mapping, amber checks, green completion.
- Crisp station nodes and fine connecting lines.
- Humanist sans-serif typography with compact, scannable operational data.
- Responsive layouts, visible keyboard focus, and reduced-motion support.

## Colors
The palette pairs a stable navy frame with clear working surfaces and stage colors that communicate migration position.

### Primary
- **Signal Blue** (#356bd1): primary actions, focus indicators, links, mapping stages, and progress.
- **Midnight Navy** (#10254a): sign-in story panel and primary workspace framing.
- **Deep Navy** (#0a1935): sidebar, overlays, and the deepest shell surfaces.
- **Active Navy** (#1b3767): selected navigation item against the deep sidebar.

### Secondary
- **Source Coral** (#b54251): source-system route nodes and source identity.
- **Mapping Cobalt** (#356bd1): field mapping and transformation stage.
- **Check Amber** (#8b550d): validation and review stage.
- **Completion Green** (#14785c): connected, successful, and completed states.

### Neutral
- **Ink** (#17243b): primary text on light surfaces.
- **Muted Slate** (#5a6a83): supporting text and secondary labels.
- **Ice Paper** (#f2f5fa): page canvas.
- **Surface White** (#ffffff): cards, forms, and reading surfaces.
- **Line Gray** (#dce4ef): quiet boundaries and separators.

### Named Rules
**The Route Ink Rule.** Color communicates stage or state, not decoration: coral for source, cobalt for mapping, amber for checks, and green for completion.

**The Work-Surface Rule.** Keep detailed work on white or ice surfaces; reserve navy for the workspace frame and focused brand moments.

## Typography
**Display / Body / Label Fonts:** Inter, Segoe UI, system-ui, sans-serif. Use a single humanist UI family so headings, controls, and dense operational data feel related; rely on the system stack rather than remote font dependencies.

### Hierarchy
- **Display** (720, responsive 2.5–4.25rem, 1.05 line height, tight tracking): sign-in story headline and rare high-level statements.
- **Title** (740, 1.8rem, 1.2 line height, tight tracking): form and section titles.
- **Body** (400, 0.9375rem, 1.55 line height): instructions, descriptions, and general interface copy.
- **Label** (650, 0.82rem): compact controls, stage labels, and short supporting actions.

## Layout
The authenticated workspace uses a 256px navigation rail and a 76px utility header on wide screens. Content remains on a light canvas with responsive inner padding (about 1.2–2.25rem); cards group a task or related data rather than fragmenting it into unnecessary panels.

At 1024px and below, the navigation becomes an overlay and content uses the full width. Sign-in stacks its story and form at 800px; the connection route preview reflows into a single column at 640px and its stages become a two-column list at 540px. Use the existing compact spacing rhythm (0.5, 0.75, 1, 1.5, and 2.25rem) and preserve readable touch targets.

## Elevation & Depth
Depth is restrained and mostly tonal: a fine border defines card edges, a low ambient shadow separates white surfaces from the page canvas, and a stronger shadow is reserved for dialogs or the sign-in card. Keep utility and navigation chrome quieter than the current task.

**Shadow Vocabulary**
- `0 4px 14px rgba(16, 37, 74, 0.035)`: ordinary cards and work panels.
- `0 16px 42px rgba(16, 37, 74, 0.1)`: sign-in form against the page canvas.
- `0 24px 70px rgba(10, 25, 53, 0.22)`: modal separation from a dimmed workspace.

## Shapes
Use gently curved corners (0.55–0.65rem) for controls and navigation, broader corners (0.9–1rem) for cards and dialogs, and circular nodes for route stations. Borders are thin and cool-toned; avoid thick accent outlines on rounded cards. Route lines stay fine and continuous, with stage color carried by the nodes.

## Components
**Buttons.** Primary actions use signal blue with white text, a 0.65rem radius, and at least a 2.5rem height. Keep hover and pressed states darker, disabled controls visibly subdued, and focus rings clear and offset.

**Inputs.** White fields use ink text, a quiet blue-gray border, and a 0.55–0.6rem radius. On focus, strengthen the border and add a translucent blue ring; retain visible labels and error feedback.

**Cards.** White surfaces use a thin line-gray border, a 0.9rem radius, and a very light ambient shadow. Group related decisions and data; reserve stronger elevation for overlays.

**Chips.** Stage and filter chips use short labels and restrained soft fills. Selected controls use the relevant stage ink with sufficient contrast; never rely on color alone to communicate selection or status.

**Navigation.** The deep-navy rail uses clear text and icon labels. The active row receives a navy-blue surface, a subtle blue boundary, and white text; hover and keyboard focus remain visibly distinct.

**Migration Route.** The signature path uses four named stages—connect, map, validate, and migrate—joined by a fine line and circular stations. Keep stage labels visible at desktop and reflow them without clipping on narrow screens.

## Do's and Don'ts
### Do:
- **Do** use the established route inks for source, mapping, checks, and completion.
- **Do** keep body copy at the established 0.9375rem size and 1.55 line height where space permits.
- **Do** preserve visible focus, semantic labels, responsive reflow, and reduced-motion behavior.
- **Do** use tonal layering and thin borders before adding stronger shadows.

### Don't:
- **Don't** reintroduce generic admin-template branding or competing color systems.
- **Don't** use stage colors as decoration without a meaningful workflow relationship.
- **Don't** communicate state by color alone or suppress keyboard focus.
- **Don't** add remote font dependencies or motion that ignores reduced-motion preferences.
