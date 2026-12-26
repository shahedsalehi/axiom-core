# DESIGN.md — the UI system

**Read this before changing any page.** It is the contract for the shadcn-svelte
redesign. If you follow it, a change is small and consistent; if you don't, you
re-introduce the per-page drift this work existed to remove.

## The one rule

**Colours, spacing and radii come from tokens. Never from a hex value, and never
from a one-off `style=` attribute.**

Tokens live in exactly one file: `src/app.css`. Adding a colour anywhere else is
the bug this system exists to prevent.

## Tokens

`src/app.css` defines the shadcn contract plus our own domain tokens, and maps
them to Tailwind utilities in `@theme inline`. So these all work:

| Utility | Token | Means |
|---|---|---|
| `bg-background` `text-foreground` | `--background` `--foreground` | page surface |
| `bg-card` `border-border` | `--card` `--border` | panels |
| `bg-muted` `text-muted-foreground` | `--muted` `--muted-foreground` | subdued text/fills |
| `bg-primary` `text-primary-foreground` | `--primary` | brand blue, primary actions |
| `bg-accent` | `--accent` | **hover surface only** |
| `bg-secondary` | `--secondary` | secondary buttons/fills |
| `text-destructive` / `bg-destructive` | `--destructive` | errors, destructive actions |
| `text-gain` `bg-gain` | `--gain` | up, profitable, filled |
| `text-loss` `bg-loss` | `--loss` | down, losing, rejected |
| `text-warn` `bg-warn` | `--warn` | attention, partial, near-stop |
| `text-info` `bg-info` | `--info` | notable but neutral |

### Four traps worth knowing

1. **`--primary` is the brand blue. `--accent` is NOT.** shadcn's `--accent`
   means "subtle hover surface". The old stylesheet called the brand colour
   `--accent`, so a naive port silently breaks every button. Brand → `--primary`.
2. **The app is dark by default.** `class="dark"` is set on `<html>` by
   `app.html` *before first paint*, and `+layout.svelte` toggles it. This is the
   inverse of shadcn's own default (light in `:root`), which is why our dark
   values live in `.dark`. `data-theme` is set too, only because the legacy
   `styles.css` still keys light rules off it — delete that line when
   `styles.css` goes.
3. **`--chart-*` are tokens, not hex in a doc.** Charts must read them through
   `$lib/chart-theme.js` so they follow the theme.
4. **Data-attribute variants need the bracket form.** `data-horizontal:` and
   `data-vertical:` are **not** defined variants in Tailwind v4: they compile to
   nothing. Write `data-[orientation=horizontal]:`. This has now bitten twice — the
   `Tabs` primitives (the tab list rendered *beside* its content) and `Slider`, where
   `data-horizontal:h-1` meant the track had **no height** and `data-horizontal:h-full`
   on the range meant **no fill**, so a slider rendered as a faint line with no
   indicator at all. It was reported as a styling complaint. Both failed silently: no
   build error, no `svelte-check` error, no console error. **Prove the variant
   compiled** by counting the rule in the built stylesheet
   (`data-orientation=horizontal` under
   `.svelte-kit/output/client/_app/immutable/assets/*.css`) rather than trusting the
   class name. When a shared primitive depends on a variant, a plain `style=` on the
   one page that uses it is not a fix — repair the primitive.

   Related, and also silent: **an `AsyncState` loading branch and a render crash look
   identical.** If a page shows skeletons while `/api/*` returns 200, the bug is in
   the render. And **a result panel gated on the wrong condition hides success** — the
   economy page's briefing panel was gated on `!report.ok` while the deterministic
   endpoint returns `ok: true`, so the content was fetched, returned and thrown away,
   and the button appeared to do nothing. Render what you fetched, and make the empty
   branch say *why* it is empty.

## Layout

- **App shell**: `Sidebar` + a header inside `Sidebar.Inset`. The shell owns
  navigation, the command palette (⌘K / Ctrl-K), the theme toggle and the user
  menu. Pages own ONLY their content — never their own nav or page chrome.
- **Page structure**: `PageHeader` at the top, then `SectionCard`s or a
  `StatCard` grid. Consistent vertical rhythm comes from the shell's padding and
  `space-y-6`, not from per-page margins.
- **Density**: this is a trading dashboard — prefer compact. Tables `text-sm`,
  stat values `text-2xl`, meta text `text-xs`.

## Primitives (`$lib/components/app/`)

Use these instead of writing markup.

| Component | Use for |
|---|---|
| `PageHeader` | every page's title/description/actions |
| `SectionCard` | any titled panel (`flush` for tables) |
| `StatCard` | a headline number (optional `tone`) |
| `StatusBadge` | any state chip — `tone`: gain/loss/warn/info/muted |
| `AsyncState` | loading / error / empty / content, in one place |
| `EmptyState` | "nothing here, and what to do about it" |

`AsyncState` is the important one: it replaces four hand-written branches per
page. Prefer it over bespoke `{#if loading}` blocks.

```svelte
<PageHeader title="Plans" description="Saved trade plans">
	{#snippet actions()}<Button onclick={create}>New plan</Button>{/snippet}
</PageHeader>

<AsyncState {loading} {error} empty={!plans.length} retry={load}>
	{#snippet empty()}
		<EmptyState title="No plans yet" description="Create one to get started." />
	{/snippet}
	<SectionCard title="All plans" flush>
		<Table>…</Table>
	</SectionCard>
</AsyncState>
```

## Charts

`$lib/chart-theme.js` is the only place chart styling is decided.

```js
import { baseOption, chartTokens, seriesColors } from '$lib/chart-theme.js';
const option = { ...baseOption(), series: [{ type: 'line', data }] };
```

- Read colours **when building the option**, never at module load — the theme can
  change at runtime, and constants would freeze the old one.
- Keep using **ECharts** (`Chart.svelte`). Do not adopt shadcn's LayerChart
  charts; the app has one chart stack on purpose.
- Re-render the chart after a theme toggle so it re-reads the tokens.

## Rules

- **Svelte 5 runes.** `$state` / `$derived` / `$effect` / `$props`. `$:` is
  rejected in runes mode. Use `onclick`, not `on:click`.
- **`cn()`** from `$lib/utils.js` for conditional classes. Never concatenate
  class strings by hand.
- **`.tnum` on numbers.** Prices, percentages, P&L, table cells — tabular figures
  stop columns from jittering. `StatCard` already does this.
- **Semantic tone, not vibes.** Green means gain, red means loss, amber means
  attention. Do not use green because it looks nice.
- **Accessibility**: every `<label>` needs `for` + a matching `id` (or wrap the
  control). Every icon-only button needs an `aria-label`.
- **Kebab-case filenames**, lowercase.

## Migrating a page — the recipe

1. `PageHeader` with the real title + one-line description.
2. Loading/error/empty → `AsyncState`. Delete the bespoke branches.
3. Wrap blocks in `SectionCard`; put stat rows in `StatCard`s.
4. Raw `<table>` → shadcn `Table`; status text → `StatusBadge` with a tone.
5. Numbers get `.tnum`; money/percent get the right tone.
6. `confirm()` / ad-hoc modals → `Dialog` / `AlertDialog`; messages → `sonner`.
7. Charts → `chart-theme.js`.
8. **Remove the page's own `<style>` block** if it is now only restating tokens.
9. Verify: `npm run check && npm run build`.

## Theming

Two files, deliberately split:

- `src/app.css` — structure: the radius scale, the `@theme inline` mapping that turns
  tokens into Tailwind utilities, and the base layer.
- `src/themes.css` — colour values: shadcn-svelte's five palettes (neutral, slate,
  gray, zinc, stone), light and dark, imported by `+layout.svelte` *after* app.css so
  its values win.

Switching happens on `<html>`: `class="dark"` selects dark mode (it is the class
shadcn's `dark:` variants resolve against) and `data-base="zinc"` selects a palette.
Both are applied before first paint by a script in `app.html`, and changed at runtime
by `ThemePicker` in the shell header. Those two places, plus the pre-paint script, are
the only code that should write `axiom-theme` / `axiom-base`.

To add a palette: add a block to `themes.css` and an entry to `BASES` in
`theme-picker.svelte`. Nothing else needs to change — no component references a colour
directly.

## Verifying

```bash
cd web
npm run check     # must stay at 0 errors AND 0 warnings
npm run build     # must stay green — see the warning below
```

**Run the build, not just the type-check.** `tsconfig` sets `checkJs: false`, so
svelte-check does *not* resolve imports inside a JS `<script>` block. During the
migration a broken import path passed `check` cleanly and only the build caught it.

`src/lib/styles.css` (the old 1,115-line sheet) is **deleted**; nothing referenced its
classes. Don't reintroduce that pattern — use tokens and the primitives instead.
