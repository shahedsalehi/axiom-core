<script>
	/**
	 * Research Plans — saved market reports + trade plans.
	 *
	 * Same api.plans / api.alpaca / api.agent calls, the same sort/filter/view
	 * state and the same `?focus=` deep-link behaviour. Restructured onto the
	 * design system: PageHeader (briefs action bar), SectionCard panels, StatCards,
	 * StatusBadge chips, shadcn Table for the list view, and AlertDialog instead of
	 * `confirm()` for delete and for placing orders.
	 */
	import { onMount, tick } from 'svelte';
	import { page } from '$app/state';
	import { afterNavigate } from '$app/navigation';
	import { api } from '$lib/api';
	import { fmtMoney, fmtNum, fmtPct } from '$lib/format';
	import { reportText } from '$lib/report-text.js';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import SortHeader from '$lib/components/app/sort-header.svelte';
	import { byPath, sortRows } from '$lib/sort-rows.js';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Switch } from '$lib/components/ui/switch/index.js';
	import { cn } from '$lib/utils.js';
	import {
		AlertDialog,
		AlertDialogAction,
		AlertDialogCancel,
		AlertDialogContent,
		AlertDialogDescription,
		AlertDialogFooter,
		AlertDialogHeader,
		AlertDialogTitle
	} from '$lib/components/ui/alert-dialog/index.js';
	import {
		Table,
		TableBody,
		TableCell,
		TableHead,
		TableHeader,
		TableRow
	} from '$lib/components/ui/table/index.js';

	let plans = $state([]);
	let loaded = $state(false);
	let error = $state('');
	let info = $state('');
	let running = $state(false);
	let runningKind = $state('');
	let calibration = $state(null);
	let diff = $state(null);
	let diffing = $state(false);
	let historyBusy = $state(false);

	// organizing: view / sort / date filter
	let view = $state('grid');
	let sortBy = $state('newest');
	// Header sorting is presentation only: it reorders the filtered list below.
	let sortKey = $state('none');
	let sortDirection = $state('desc');
	let from = $state('');
	let to = $state('');
	let range = $state('all');

	const SORTS = [
		{ key: 'newest', label: 'Newest first' },
		{ key: 'oldest', label: 'Oldest first' },
		{ key: 'ideas', label: 'Most ideas' },
		{ key: 'eval', label: 'Most recent eval' },
		{ key: 'title', label: 'Title A–Z' }
	];
	const RANGES = [
		{ key: 'all', label: 'All time' },
		{ key: 'week', label: 'Last 7 days' },
		{ key: 'month', label: 'Last 30 days' }
	];

	function today() {
		return new Date().toISOString().slice(0, 10);
	}

	function daysAgo(n) {
		const d = new Date();
		d.setDate(d.getDate() - n);
		return d.toISOString().slice(0, 10);
	}

	function getFocusId() {
		try {
			return new URL(page.url).searchParams.get('focus');
		} catch {
			try { return new URL(window.location.href).searchParams.get('focus'); } catch { return null; }
		}
	}

	// The deep-link highlight is a focus ring built from tokens (the old
	// `.focus-highlight` rule in this page's style block was six hex/rgba values).
	let focusId = $state(null);

	function applyFocus() {
		const fid = getFocusId();
		if (!fid) return;
		focusId = fid;
		tick().then(() => {
			const el = document.getElementById('plan-' + fid);
			if (el) el.scrollIntoView({ behavior: 'smooth', block: 'center' });
			setTimeout(() => {
				if (focusId === fid) focusId = null;
			}, 2500);
		});
	}

	// P1-4 memory partition: mine | shared | heritage, reusing the existing badge
	// tints (no new colors). ``owner_user`` is the partition bucket, not a learning's
	// provenance ``owner``.
	function ownerBadge(p) {
		const o = (p?.owner_user || 'legacy').toLowerCase();
		if (o === 'global') return 'shared';
		if (o === 'legacy') return 'heritage';
		return 'mine';
	}

	async function load() {
		error = '';
		try {
			const r = await api.plans.list();
			plans = r.plans || [];
			applyFocus();
			try {
				calibration = await api.plans.calibration();
			} catch (e) {
				calibration = null;
			}
		} catch (e) {
			error = e.message;
		} finally {
			// The first paint must leave the loading branch even when the request fails,
			// or AsyncState shows skeletons forever and hides the error.
			loaded = true;
		}
	}

	function setRange(key) {
		range = key;
		from = key === 'week' ? daysAgo(7) : key === 'month' ? daysAgo(30) : '';
		to = '';
	}

	async function weeklyBrief(kind) {
		error = '';
		info = '';
		running = true;
		runningKind = kind;
		try {
			const s = kind === 'morning'
				? await api.agent.morningBrief({ run: true })
				: await api.agent.weeklyBrief({ run: true });
			info = `${kind === 'morning' ? 'Morning brief' : 'Weekly research brief'} "${s.title}" queued — it runs with live market context and produces a report + trade plan.`;
		} catch (e) {
			error = e.message;
		} finally {
			running = false;
			runningKind = '';
		}
	}

	let deleting = $state(new Set());

	async function del(id) {
		const p = plans.find((x) => x.id === id);
		const ok = await confirmAction({
			title: 'Delete this plan?',
			description: `"${p?.title || id}" will be removed permanently. This cannot be undone.`,
			confirmLabel: 'Delete',
			destructive: true
		});
		if (!ok) return;
		if (deleting.has(id)) return;
		error = '';
		deleting.add(id);
		try {
			await api.plans.del(id);
		} catch (e) {
			const msg = String((e && e.message) || '');
			const gone = e?.status === 404 || /not found|http 404/i.test(msg);
			if (!gone) error = msg;
		}
		await load();
		deleting.delete(id);
	}

	let execInfo = $state('');
	let execBusy = $state(false);
	let brokerDeskEnabled = $state(false);

	async function refreshBrokerDeskStatus() {
		try {
			const res = await api.extPlugins.uiNav();
			const list = Array.isArray(res?.plugins) ? res.plugins : [];
			brokerDeskEnabled = list.some((p) => p.slug === 'axiom_broker_desk');
		} catch {
			brokerDeskEnabled = false;
		}
	}

	let briefPreview = $state(null);
	let buyBusy = $state(false);
	let reviewScheduled = $state(false);
	let reviewHours = $state(24);
	let reviewBusy = $state(false);

	async function buyLatestMorningBrief(confirm = false) {
		error = '';
		execInfo = '';
		buyBusy = true;
		try {
			if (!confirm) {
				// step 1: dry-run preview
				briefPreview = await api.alpaca.buyMorningBrief({ dry_run: true, skip_existing: true });
				if (briefPreview.orders && !briefPreview.orders.some((o) => o.placed)) {
					execInfo = 'Preview ready — nothing sent yet. Click "Confirm & buy on paper" to place.';
				}
			} else {
				// step 2: actually place on paper
				const r = await api.alpaca.buyMorningBrief({ dry_run: false, skip_existing: true });
				const placed = (r.orders || []).filter((o) => o.placed);
				const skipped = (r.orders || []).filter((o) => o.action === 'skip' || o.error);
				execInfo = `Paper: placed ${placed.length}/${r.summary?.total}${r.dry_run ? ' (preview only)' : ''}` +
					(placed.length ? ` — ${placed.map((o) => `${(o.side || o.action || '').toUpperCase()} ${o.qty} ${o.symbol}`).join(', ')}` : '') +
					(skipped.length ? ` | Skipped: ${skipped.map((o) => `${o.symbol} — ${o.error || o.reason}`).join('; ')}` : '');
				briefPreview = null;
			}
		} catch (e) {
			error = e.message;
		} finally {
			buyBusy = false;
		}
	}

	async function runPortfolioReview() {
		error = '';
		execInfo = '';
		reviewBusy = true;
		try {
			const s = await api.agent.portfolioReview({ schedule_enabled: reviewScheduled, schedule_hours: reviewHours });
			execInfo = `Portfolio review "${s.title}" queued — it reviews the last 3 days of research against the paper book${reviewScheduled ? ` and is scheduled every ${reviewHours}h` : ''}.`;
		} catch (e) {
			error = e.message;
		} finally {
			reviewBusy = false;
		}
	}

	let executed = $state({});

	async function executePlan(p, paper = true) {
		error = '';
		execInfo = '';
		if (executed[p.id]) {
			execInfo = 'This plan has already been sent to the broker.';
			return;
		}
		execBusy = true;
		try {
			const plan = await api.plans.get(p.id);
			const count = plan.n_for_order_review;
			if (!count) {
				execInfo = `No proposals from "${plan.title}" are available for order review. Open the plan to see the saved verdicts.`;
				return;
			}
			const ok = await confirmAction({
				title: paper ? 'Send to the PAPER account?' : 'Send to the LIVE account?',
				description: `Submit ${count} ${count === 1 ? 'proposal' : 'proposals'} from "${plan.title}" for order checks on the ${paper ? 'paper' : 'live'} Alpaca account.`,
				confirmLabel: paper ? 'Place paper orders' : 'Place LIVE orders',
				destructive: !paper
			});
			if (!ok) return;
			const r = await api.alpaca.executePlan({ plan_id: p.id }, paper);
			const placed = (r.orders || []).filter((o) => o.placed);
			const skipped = (r.orders || []).filter((o) => !o.placed);
			if (placed.length) executed[p.id] = true;
			execInfo = `${paper ? 'Paper' : 'Live'}: placed ${placed.length}/${r.summary?.total} order(s)${r.dry_run ? ' (preview only)' : ''}. ` +
				(placed.length ? ` ${placed.map((o) => `${(o.side || o.action || '').toUpperCase()} ${o.qty} ${o.symbol}`.trim()).join(', ')}` : '') +
				(skipped.length ? ` Skipped: ${skipped.map((o) => `${o.symbol} — ${o.error || o.reason}`).join('; ')}` : '');
			if (r.error) error = r.error;
		} catch (e) {
			error = e.message;
		} finally {
			execBusy = false;
		}
	}

	// confirm() → AlertDialog. The action returns a promise that the dialog
	// buttons resolve, so the callers keep their old "if (!ok) return" shape.
	let confirmState = $state(null);
	let confirmResolve = null;

	function confirmAction(opts) {
		if (confirmResolve) confirmResolve(false);
		return new Promise((resolve) => {
			confirmResolve = resolve;
			confirmState = opts;
		});
	}

	function answerConfirm(value) {
		const r = confirmResolve;
		confirmResolve = null;
		confirmState = null;
		if (r) r(value);
	}

	function onConfirmOpenChange(open) {
		if (!open) answerConfirm(false);
	}

	async function evaluateHistory() {
		const ok = await confirmAction({
			title: 'Evaluate historical plans',
			description:
				'Run the open→close evaluation for every past plan that does not have one. Today’s plans are skipped; cached bars are used, so this is a local backfill.',
			confirmLabel: 'Evaluate history'
		});
		if (!ok) return;
		historyBusy = true;
		error = '';
		info = '';
		try {
			const r = await api.plans.evaluateHistory({ limit: 500 });
			const bits = [
				`Evaluated ${r.evaluated} plan(s)`,
				`${r.skipped} skipped`,
				r.errors ? `${r.errors} error(s)` : ''
			].filter(Boolean);
			info = bits.join(' · ') + '.';
			if (r.truncated) info += ' The scan was capped — run it again to continue.';
			await load();
		} catch (e) {
			error = e.message;
		} finally {
			historyBusy = false;
		}
	}

	async function runDiff() {		error = '';
		diffing = true;
		try {
			const sorted = plans.slice().sort((a, b) => (b.date || '').localeCompare(a.date || ''));
			if (sorted.length < 2) {
				error = 'Need at least 2 plans to diff.';
				diff = null;
				return;
			}
			diff = await api.plans.diff({ a: sorted[1].id, b: sorted[0].id });
		} catch (e) {
			error = e.message;
			diff = null;
		} finally {
			diffing = false;
		}
	}

	const visiblePlans = $derived.by(() => {
		let list = plans.slice();
		if (from) list = list.filter((p) => (p.date || '') >= from);
		if (to) list = list.filter((p) => (p.date || '') <= to);
		switch (sortBy) {
			case 'oldest':
				list.sort((a, b) => (a.date || '').localeCompare(b.date || ''));
				break;
			case 'newest':
				list.sort((a, b) => (b.date || '').localeCompare(a.date || ''));
				break;
			case 'ideas':
				list.sort((a, b) => (b.n_ideas || 0) - (a.n_ideas || 0));
				break;
			case 'eval':
				list.sort((a, b) => (b.latest_evaluation?.date || '').localeCompare(a.latest_evaluation?.date || ''));
				break;
			case 'title':
				list.sort((a, b) => (a.title || '').localeCompare(b.title || ''));
				break;
		}
		return list;
	});

	const SORT_FIELDS = {
		date: 'date',
		run: 'run_started_at',
		type: 'kind',
		plan: 'title',
		symbols: 'symbol',
		ideas: 'n_ideas',
		evaluation: 'latest_evaluation.date',
		source: 'session_id'
	};

	const sortField = $derived(SORT_FIELDS[sortKey] ?? null);
	const sortedPlans = $derived(
		sortField ? sortRows(visiblePlans, byPath(sortField), { direction: sortDirection }) : visiblePlans
	);

	function onSort(column, direction) {
		sortKey = column;
		sortDirection = direction;
	}

	/** Evaluation outcome → StatusBadge tone. */
	function evalTone(e) {
		if (e?.plan_would_have === 'profit') return 'gain';
		if (e?.plan_would_have === 'loss') return 'loss';
		return 'muted';
	}

	/** Plan kind → StatusBadge tone (identity, not good/bad). */
	function kindTone(kind) {
		if (kind === 'morning') return 'info';
		if (kind === 'weekly') return 'muted';
		return 'muted';
	}

	function pct2(v) {
		return v == null ? '—' : `${fmtNum(v, 2)}%`;
	}

	function money2(v) {
		return v == null ? '—' : fmtMoney(v, 2);
	}

	function fmtDt(ts) {
		if (!ts) return '';
		const d = new Date(ts * 1000);
		const pad = (n) => String(n).padStart(2, '0');
		return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
	}

	// afterNavigate registers via onMount internally, so it must be called during
	// component initialisation — calling it from inside an onMount callback throws
	// lifecycle_outside_component. Keep it at the top level.
	afterNavigate(() => applyFocus());
	onMount(() => {
		load();
		refreshBrokerDeskStatus();
		window.addEventListener('axiom:plugins-changed', refreshBrokerDeskStatus);
		return () => window.removeEventListener('axiom:plugins-changed', refreshBrokerDeskStatus);
	});
</script>

<PageHeader
	title="Research Plans"
	description="Saved market reports + trade plans, ready for your trading day. Generate the weekly brief (runs the research agent with live market context) or view a plan by link."
>
	{#snippet actions()}
		<div class="flex flex-wrap items-center gap-2">
			<Button onclick={() => weeklyBrief('morning')} disabled={running}>
				{running && runningKind === 'morning' ? 'Queuing…' : 'Run Morning Brief'}
			</Button>
			<Button variant="secondary" onclick={() => weeklyBrief('weekly')} disabled={running}>
				{running && runningKind === 'weekly' ? 'Queuing…' : 'Run Weekly Brief'}
			</Button>
			<Button variant="secondary" onclick={runDiff} disabled={diffing || !loaded}>
				{diffing ? 'Diffing…' : 'Diff last two'}
			</Button>
			<Button variant="secondary" onclick={evaluateHistory} disabled={historyBusy || !loaded}>
				{historyBusy ? 'Evaluating…' : 'Evaluate history'}
			</Button>
			{#if brokerDeskEnabled}
				<Button variant="secondary" onclick={() => buyLatestMorningBrief(false)} disabled={buyBusy}>
					{buyBusy ? 'Working…' : 'Buy latest morning brief on paper'}
				</Button>
				<Button variant="secondary" onclick={runPortfolioReview} disabled={reviewBusy || running}>
					{reviewBusy ? 'Queuing…' : 'Run portfolio review'}
				</Button>
				<div class="flex items-center gap-2">
					<Switch id="plans-review-scheduled" bind:checked={reviewScheduled} size="sm" />
					<Label for="plans-review-scheduled" class="text-xs text-muted-foreground">schedule daily</Label>
				</div>
			{/if}
		</div>
	{/snippet}

	<p class="max-w-3xl text-xs text-muted-foreground">
		Morning = today's pre-open view · Weekly = last week recap + this week's outlook. Both run the research
		agent and auto-publish the report + trade plan here.
	</p>
</PageHeader>

<div class="space-y-6">
	{#if error}
		<div class="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">{error}</div>
	{/if}
	{#if info}
		<div class="rounded-lg border bg-muted/40 px-3 py-2 text-xs text-muted-foreground" aria-live="polite">{info}</div>
	{/if}
	{#if execInfo}
		<div class="rounded-lg border bg-muted/40 px-3 py-2 text-xs text-muted-foreground" aria-live="polite">{execInfo}</div>
	{/if}

	{#if brokerDeskEnabled && reviewScheduled}
		<div class="flex flex-wrap items-center gap-3">
			<Label for="plans-review-hours" class="text-xs text-muted-foreground">Portfolio review every</Label>
			<Input id="plans-review-hours" type="number" min="1" max="168" bind:value={reviewHours} class="w-[90px]" />
			<span class="text-xs text-muted-foreground">hours (scheduled)</span>
		</div>
	{/if}

	<!-- Morning-brief buy preview -->
	{#if brokerDeskEnabled && briefPreview}
		<SectionCard
			title="Preview — buying {briefPreview.source_date} morning brief on PAPER"
			description="Nothing has been sent yet."
		>
			{#snippet actions()}
				<div class="flex items-center gap-2">
					<Button size="sm" onclick={() => buyLatestMorningBrief(true)} disabled={buyBusy}>
						{buyBusy ? 'Placing…' : 'Confirm & buy on paper'}
					</Button>
					<Button variant="secondary" size="sm" onclick={() => (briefPreview = null)}>Cancel</Button>
				</div>
			{/snippet}
			{#if (briefPreview.orders || []).length}
				<div class="overflow-x-auto">
					<Table>
						<TableHeader>
							<TableRow>
								<TableHead>Symbol</TableHead>
								<TableHead>Action</TableHead>
								<TableHead class="text-right">Qty</TableHead>
								<TableHead>Order</TableHead>
								<TableHead class="text-right">Limit</TableHead>
								<TableHead>Reason</TableHead>
							</TableRow>
						</TableHeader>
						<TableBody>
							{#each briefPreview.orders as o (o.symbol + o.index)}
								<TableRow>
									<TableCell class="font-mono font-semibold">{o.symbol}</TableCell>
									<TableCell>{o.action}</TableCell>
									<TableCell class="tnum text-right">{o.action === 'skip' ? '—' : fmtNum(o.qty, 0)}</TableCell>
									<TableCell>{o.order_type || '—'}</TableCell>
									<TableCell class="tnum text-right">{money2(o.limit_price)}</TableCell>
									<TableCell class="text-xs">{o.reason || o.error || ''}</TableCell>
								</TableRow>
							{/each}
						</TableBody>
				</Table>
				</div>
			{:else}
				<EmptyState
					title="Nothing to preview"
					description="No morning brief with trade ideas, or every idea is already held."
				/>
			{/if}
		</SectionCard>
	{/if}

	<!-- Plan diff -->
	{#if diff}
		<SectionCard title="What changed — {diff.a.date} → {diff.b.date}">
			<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
				<StatCard label="Ideas added" value="+{fmtNum(diff.summary.ideas_added, 0)}" tone="gain" />
				<StatCard label="Ideas dropped" value="−{fmtNum(diff.summary.ideas_dropped, 0)}" tone="loss" />
				<StatCard label="Ideas changed" value={fmtNum(diff.summary.ideas_changed, 0)} />
				<StatCard label="Report lines changed" value={fmtNum(diff.summary.report_lines_changed, 0)} />
			</div>

			<div class="mt-4 space-y-4">
				{#if diff.new_ideas.length}
					<div>
						<h3 class="mb-1 text-xs font-semibold text-gain">New ideas</h3>
						{#each diff.new_ideas as i (i.symbol + i.side)}
							<div class="tnum py-1 text-xs">
								{i.side} {i.symbol} · entry {i.entry} · target {i.target} · conf {i.confidence}
							</div>
						{/each}
					</div>
				{/if}
				{#if diff.dropped_ideas.length}
					<div>
						<h3 class="mb-1 text-xs font-semibold text-loss">Dropped ideas</h3>
						{#each diff.dropped_ideas as i (i.symbol + i.side)}
							<div class="tnum py-1 text-xs text-muted-foreground">→ {i.symbol} · {i.side}</div>
						{/each}
					</div>
				{/if}
				{#if diff.changed_ideas.length}
					<div>
						<h3 class="mb-1 text-xs font-semibold text-warn">Changed ideas</h3>
						{#each diff.changed_ideas as c (c.idea.symbol + c.idea.side)}
							<div class="tnum py-1 text-xs">
								{c.idea.side} {c.idea.symbol} —
								{#each Object.entries(c.diffs) as [f, d] (f)}
									<span class="text-muted-foreground">{f}: {d.from} → <b class="text-foreground">{d.to}</b></span>
									{''}
								{/each}
							</div>
						{/each}
					</div>
				{/if}
				{#if diff.report_line_changes.length}
					<div>
						<h3 class="mb-1 text-xs font-semibold text-muted-foreground">Report diff (first lines)</h3>
						<pre class="tnum max-h-[200px] overflow-auto rounded-lg border bg-muted/40 p-2.5 text-[11px] text-muted-foreground">{diff.report_line_changes.join('\n')}</pre>
					</div>
				{/if}
			</div>
		</SectionCard>
	{/if}

	<!-- Filters -->
	<SectionCard title="Filter & sort">
		<div class="flex flex-wrap items-end justify-between gap-4">
			<div class="flex flex-wrap items-end gap-3">
				<div class="flex flex-col gap-1.5">
					<Label for="plans-from" class="text-xs text-muted-foreground">From</Label>
					<Input id="plans-from" type="date" bind:value={from} max={to || today()} class="w-[150px]" onchange={() => (range = '')} />
				</div>
				<div class="flex flex-col gap-1.5">
					<Label for="plans-to" class="text-xs text-muted-foreground">To</Label>
					<Input id="plans-to" type="date" bind:value={to} min={from} max={today()} class="w-[150px]" onchange={() => (range = '')} />
				</div>
				<div class="flex items-center gap-1 rounded-lg border p-0.5" role="group" aria-label="Date range">
					{#each RANGES as r (r.key)}
						<Button size="xs" variant={r.key === range ? 'secondary' : 'ghost'} aria-pressed={r.key === range} onclick={() => setRange(r.key)}>
							{r.label}
						</Button>
					{/each}
				</div>
				{#if from || to}
					<Button variant="secondary" size="sm" onclick={() => { from = ''; to = ''; range = 'all'; }}>Clear dates</Button>
				{/if}
			</div>

			<div class="flex flex-wrap items-end gap-3">
				<div class="flex flex-col gap-1.5">
					<Label for="plans-sort" class="text-xs text-muted-foreground">Sort</Label>
					<select
						id="plans-sort"
						bind:value={sortBy}
						class="h-8 w-[170px] rounded-lg border border-input bg-transparent px-2 text-sm text-foreground outline-none focus-visible:border-ring"
					>
						{#each SORTS as s (s.key)}
							<option value={s.key}>{s.label}</option>
						{/each}
					</select>
				</div>
				<div class="flex items-center gap-1 rounded-lg border p-0.5" role="group" aria-label="View mode">
					<Button size="xs" variant={view === 'grid' ? 'secondary' : 'ghost'} aria-pressed={view === 'grid'} onclick={() => (view = 'grid')} title="Card grid">
						▦ Grid
					</Button>
					<Button size="xs" variant={view === 'list' ? 'secondary' : 'ghost'} aria-pressed={view === 'list'} onclick={() => (view = 'list')} title="Dense table">
						☰ List
					</Button>
				</div>
				<StatusBadge tone="muted">{visiblePlans.length} plans</StatusBadge>
			</div>
		</div>
	</SectionCard>

	<!-- Confidence calibration -->
	{#if calibration && calibration.n_evaluated > 0}
		<SectionCard
			title="Confidence calibration"
			description="Based on {calibration.n_evaluated} simulated open→close trades across evaluated plans. If hit rates don't rise with confidence, weight low/med/high ideas equally."
		>
			<p class="mb-3 text-xs text-muted-foreground">Does the LLM's confidence actually predict outcomes?</p>
			<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
				{#each Object.entries(calibration.by_confidence) as [c, v] (c)}
					<StatCard
						label="{c} confidence"
						value={fmtPct(v.hit_rate, 0)}
						sub="hit rate · avg {pct2(v.avg_return_pct)} · n={fmtNum(v.n, 0)}"
						tone={v.hit_rate >= 0.5 ? 'gain' : 'warn'}
					/>
				{/each}
			</div>
		</SectionCard>
	{/if}

	<!-- Plans -->
	<AsyncState
		loading={!loaded}
		error=""
		isEmpty={loaded && !visiblePlans.length}
		rows={4}
		retry={load}
	>
		{#snippet empty()}
			<EmptyState
				title="No plans match"
				description="Run the Weekly Brief to generate one, or clear the date filter."
			/>
		{/snippet}

		{#if view === 'grid'}
			<div class="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
				{#each visiblePlans as p (p.id)}
					<div
						id={'plan-' + p.id}
						class={cn(
							'flex flex-col rounded-lg border bg-card p-4 transition-shadow',
							focusId === p.id && 'ring-2 ring-ring ring-offset-2 ring-offset-background'
						)}
					>
						<div class="flex items-start justify-between gap-2">
							<div class="min-w-0">
								<a href={`/plans/${p.id}`} class="text-sm font-semibold leading-snug hover:text-primary hover:underline">
									{p.title}
								</a>
								<div class="tnum mt-1 truncate text-[11px] text-muted-foreground">
									{p.date}{p.symbol ? ` · ${p.symbol}` : ''}{#if p.run_started_at} · {fmtDt(p.run_started_at)}{/if}
								</div>
							</div>
							<div class="flex shrink-0 flex-col items-end gap-1">
								<StatusBadge tone={kindTone(p.kind)}>{p.kind === 'manual' ? 'manual' : p.kind}</StatusBadge>
								<StatusBadge tone={p.n_ideas ? 'muted' : 'warn'}>
									{p.n_ideas ? `${fmtNum(p.n_ideas, 0)} ${p.n_ideas === 1 ? 'proposal' : 'proposals'}` : 'no trade'}
								</StatusBadge>
							</div>
						</div>

						{#if p.report_preview}
							<p class="mt-2.5 line-clamp-2 text-xs leading-relaxed text-muted-foreground">{reportText(p.report_preview)}</p>
						{/if}

						<div class="mt-2.5 flex flex-wrap items-center gap-1.5">
							{#if p.latest_evaluation}
								<StatusBadge tone={evalTone(p.latest_evaluation)}>
									eval {p.latest_evaluation.date}: {p.latest_evaluation.plan_would_have}
									({pct2(p.latest_evaluation.plan_avg_return_pct)})
								</StatusBadge>
							{:else}
								<StatusBadge tone="muted" title="No open→close simulation yet. Open the plan and run Simulate open → close, or use Evaluate history.">not evaluated</StatusBadge>
							{/if}
							{#if p.session_id}
								<StatusBadge tone="info">research</StatusBadge>
							{/if}
							<StatusBadge tone="muted">
								<span title="memory partition: {p.owner_user || 'legacy'}">{ownerBadge(p)}</span>
							</StatusBadge>
						</div>

						<div class="mt-3 flex flex-wrap gap-2">
							<Button size="sm" variant="secondary" href={`/plans/${p.id}`}>Open plan →</Button>
							{#if brokerDeskEnabled}
								<Button
									size="sm"
									onclick={() => executePlan(p, true)}
									disabled={execBusy || executed[p.id] || !p.n_ideas}
									title={executed[p.id]
										? 'This plan has already been sent to the broker'
										: !p.n_ideas
											? 'This run recorded no trade — there is nothing to send'
											: 'Review the saved proposals for paper orders'}
									>{executed[p.id] ? 'Sent' : p.n_ideas ? 'Review paper orders' : 'No trade'}</Button
								>
							{/if}
							<!-- Live trade is hidden until live trading is armed (plan P4-2).
							     The API also answers 403 for a live order path, so this is
							     a UI courtesy, not the gate. -->
							<Button
								size="sm"
								variant="ghost"
								onclick={() => del(p.id)}
								disabled={deleting.has(p.id)}
								aria-label="Delete plan {p.title}">Delete</Button
							>
						</div>
					</div>
				{/each}
			</div>
		{:else}
			<SectionCard title="All plans" flush overflow="visible">
				<Table sticky class="min-w-[900px]">
					<TableHeader>
						<TableRow>
							<SortHeader column="date" label="Date" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="run" label="Run" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="type" label="Type" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="plan" label="Plan" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="symbols" label="Symbols" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="ideas" label="Ideas" align="right" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="evaluation" label="Evaluation" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="source" label="Source" {sortKey} {sortDirection} onsort={onSort} />
							<TableHead></TableHead>
						</TableRow>
					</TableHeader>
					<TableBody>
						{#each sortedPlans as p (p.id)}
							<TableRow
								id={'plan-' + p.id}
								class={focusId === p.id ? 'ring-2 ring-ring ring-inset' : undefined}
							>
								<TableCell class="tnum whitespace-nowrap">{p.date}</TableCell>
								<TableCell class="tnum text-[11.5px] whitespace-nowrap">
									{#if p.run_started_at}{fmtDt(p.run_started_at)}{:else}—{/if}
								</TableCell>
								<TableCell><StatusBadge tone={kindTone(p.kind)}>{p.kind || 'manual'}</StatusBadge></TableCell>
								<TableCell class="max-w-[480px] whitespace-normal">
									<a href={`/plans/${p.id}`} class="font-semibold text-primary hover:underline">{p.title}</a>
									{#if p.report_preview}
										<div class="mt-0.5 truncate text-[11.5px] text-muted-foreground" title={reportText(p.report_preview)}>{reportText(p.report_preview)}</div>
									{/if}
								</TableCell>
								<TableCell class="text-xs">{p.symbol || '—'}</TableCell>
								<TableCell class="text-right">
									{#if p.n_ideas}
										<span class="tnum">{fmtNum(p.n_ideas, 0)}</span>
									{:else}
										<StatusBadge tone="warn">no trade</StatusBadge>
									{/if}
								</TableCell>
								<TableCell>
									{#if p.latest_evaluation}
										<StatusBadge tone={evalTone(p.latest_evaluation)}>
											{p.latest_evaluation.plan_would_have} ({pct2(p.latest_evaluation.plan_avg_return_pct)})
										</StatusBadge>
										<div class="tnum mt-0.5 text-[11px]">
											{p.latest_evaluation.date} · SPY {pct2(p.latest_evaluation.spy_return_pct)}
										</div>
									{:else}
										<StatusBadge tone="muted" title="No open→close simulation yet. Open the plan and run Simulate open → close, or use Evaluate history.">not evaluated</StatusBadge>
									{/if}
								</TableCell>
								<TableCell>
									<StatusBadge tone={p.session_id ? 'info' : 'muted'}>
										{p.session_id ? 'research' : 'manual'}
									</StatusBadge>
								</TableCell>
								<TableCell class="text-right">
									<Button
										variant="ghost"
										size="icon-xs"
										onclick={() => del(p.id)}
										disabled={deleting.has(p.id)}
										aria-label="Delete plan {p.title}"
										title="Delete plan">✕</Button
									>
								</TableCell>
							</TableRow>
						{/each}
					</TableBody>
			</Table>
			</SectionCard>
		{/if}
	</AsyncState>
</div>

<!-- confirm() → AlertDialog: delete a plan, or place orders on paper/live. -->
<AlertDialog open={confirmState !== null} onOpenChange={onConfirmOpenChange}>
	<AlertDialogContent>
		<AlertDialogHeader>
			<AlertDialogTitle>{confirmState?.title || ''}</AlertDialogTitle>
			<AlertDialogDescription>{confirmState?.description || ''}</AlertDialogDescription>
		</AlertDialogHeader>
		<AlertDialogFooter>
			<AlertDialogCancel onclick={() => answerConfirm(false)}>Cancel</AlertDialogCancel>
			<AlertDialogAction
				variant={confirmState?.destructive ? 'destructive' : 'default'}
				onclick={() => answerConfirm(true)}
			>
				{confirmState?.confirmLabel || 'Confirm'}
			</AlertDialogAction>
		</AlertDialogFooter>
	</AlertDialogContent>
</AlertDialog>
