<script>
	/**
	 * Event Calendar.
	 *
	 * Forward calendar of market-moving events with overlap alerts. The event-type
	 * colours are now semantic tones (`StatusBadge`) instead of the inline hex the
	 * page used to hardcode, so they follow light/dark like everything else.
	 * Data loading, the localStorage history, the 7/14/30-day window and the
	 * all/upcoming/past view are unchanged.
	 */
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import LoaderCircleIcon from '@lucide/svelte/icons/loader-circle';
	import TriangleAlertIcon from '@lucide/svelte/icons/triangle-alert';

	let days = $state(30);
	let events = $state([]);
	let alerts = $state([]);
	let note = $state('');
	let loading = $state(true);
	let refreshing = $state(false);
	let error = $state('');
	let restoredAt = $state('');
	let view = $state('all');

	const DAY_OPTIONS = [7, 14, 30];

	const HISTORY_KEY = 'axiom-events-history';

	function formatUpdated(iso) {
		if (!iso) return '';
		try {
			const d = new Date(iso);
			if (!Number.isNaN(d.getTime())) return d.toLocaleTimeString();
		} catch {}
		return iso;
	}

	function persistHistory(fresh) {
		try {
			if (typeof localStorage === 'undefined') return;
			let existing = [];
			try {
				const raw = localStorage.getItem(HISTORY_KEY);
				if (raw) {
					const parsed = JSON.parse(raw);
					if (parsed && Array.isArray(parsed.events)) existing = parsed.events;
				}
			} catch {}
			const combined = [...(fresh || []), ...existing];
			// dedupe by (date, type, symbol||'', name)
			const seen = new Map();
			for (const ev of combined) {
				const key = `${ev.date || ''}|${ev.type || ''}|${ev.symbol || ''}|${ev.name || ''}`;
				if (!seen.has(key)) seen.set(key, ev);
			}
			let deduped = [...seen.values()];
			// drop events older than 180 days (UTC date math)
			const cutoff = new Date();
			cutoff.setUTCHours(0, 0, 0, 0);
			cutoff.setUTCDate(cutoff.getUTCDate() - 180);
			const cutoffStr = cutoff.toISOString().slice(0, 10);
			deduped = deduped.filter((ev) => {
				if (!ev.date) return true;
				return ev.date >= cutoffStr;
			});
			// cap at 2000 keeping newest dates first
			deduped.sort((a, b) => (b.date || '').localeCompare(a.date || ''));
			if (deduped.length > 2000) deduped = deduped.slice(0, 2000);
			localStorage.setItem(HISTORY_KEY, JSON.stringify({ events: deduped, updated_at: new Date().toISOString() }));
		} catch {
			/* storage full or unavailable — ignore */
		}
	}

	function restoreHistory() {
		try {
			if (typeof localStorage === 'undefined') return null;
			const raw = localStorage.getItem(HISTORY_KEY);
			if (!raw) return null;
			const saved = JSON.parse(raw);
			if (!saved || !Array.isArray(saved.events)) return null;
			return saved;
		} catch {
			return null;
		}
	}

	// restore snapshot synchronously before mount so first render shows cached data
	if (typeof localStorage !== 'undefined') {
		const saved = restoreHistory();
		if (saved && saved.events.length > 0) {
			events = saved.events;
			loading = false;
			restoredAt = formatUpdated(saved.updated_at);
		}
	}

	onMount(() => {
		load();
	});

	async function load() {
		const hasSnapshot = events.length > 0;
		if (hasSnapshot) {
			refreshing = true;
		} else {
			loading = true;
		}
		error = '';
		try {
			const body = await api.events(days, 90);
			const fresh = body.events || [];
			alerts = body.alerts || [];
			note = body.note || '';
			events = fresh;
			if (body.generated_at) restoredAt = formatUpdated(body.generated_at);
			else restoredAt = new Date().toLocaleTimeString();
			persistHistory(fresh);
		} catch (e) {
			const msg = e.message || String(e);
			if (events.length > 0) {
				error = `Refresh failed — showing saved data from ${restoredAt || 'earlier'}`;
			} else {
				error = msg;
				events = [];
				alerts = [];
			}
		} finally {
			loading = false;
			refreshing = false;
		}
	}

	function pickDays(d) {
		days = d;
		load();
	}

	const todayStr = $derived(new Date().toISOString().slice(0, 10));

	const displayed = $derived.by(() => {
		if (view === 'all') return events;
		if (view === 'past') return events.filter((ev) => (ev.date || '') < todayStr);
		if (view === 'upcoming') return events.filter((ev) => (ev.date || '') >= todayStr);
		return events;
	});

	const grouped = $derived.by(() => {
		const map = new Map();
		for (const ev of displayed) {
			const d = ev.date || 'unknown';
			if (!map.has(d)) map.set(d, []);
			map.get(d).push(ev);
		}
		return [...map.entries()].sort((a, b) => a[0].localeCompare(b[0]));
	});

	const alertCount = $derived(alerts.length);
	const upcomingCount = $derived(events.filter((ev) => (ev.date || '') >= todayStr).length);

	function fmtDate(d) {
		const dt = new Date(`${d}T00:00:00`);
		if (Number.isNaN(dt.getTime())) return d;
		return dt.toLocaleDateString(undefined, {
			weekday: 'short',
			month: 'short',
			day: 'numeric'
		});
	}

	function relative(d) {
		const today = new Date();
		today.setHours(0, 0, 0, 0);
		const dt = new Date(`${d}T00:00:00`);
		const diff = Math.round((dt - today) / 86400000);
		if (diff === 0) return 'Today';
		if (diff === 1) return 'Tomorrow';
		if (diff < 0) return `${-diff} days ago`;
		return `${diff} days`;
	}

	/** event type -> semantic StatusBadge tone (was a hardcoded hex/bg/border triple) */
	const TYPE_META = {
		earnings: { label: 'Earnings', tone: 'warn' },
		macro: { label: 'Macro', tone: 'info' },
		exdiv: { label: 'Ex-Div', tone: 'info' }
	};

	function typeMeta(t) {
		return TYPE_META[t] || { label: t, tone: 'muted' };
	}
</script>

<svelte:head>
	<title>Event Calendar — Axiom Research Desk</title>
</svelte:head>

<PageHeader
	title="Event Calendar"
	description="Forward calendar of market-moving events (earnings, Fed/CPI macro releases, ex-dividend dates) with overlap alerts when an open plan or watchlist symbol holds through one."
>
	{#snippet actions()}
		<Button variant="secondary" onclick={load} disabled={refreshing || loading}>
			{#if refreshing || loading}
				<LoaderCircleIcon class="animate-spin" aria-hidden="true" />
			{/if}
			{refreshing ? 'Refreshing…' : 'Refresh'}
		</Button>
	{/snippet}
</PageHeader>

<div class="space-y-6">
	<div class="flex flex-wrap items-center gap-2">
		{#each DAY_OPTIONS as d (d)}
			<Button size="sm" variant={days === d ? 'default' : 'secondary'} onclick={() => pickDays(d)}>
				{d} days
			</Button>
		{/each}
		<span class="mx-1 h-5 w-px bg-border" aria-hidden="true"></span>
		<Button size="sm" variant={view === 'upcoming' ? 'default' : 'secondary'} onclick={() => (view = 'upcoming')}>
			Upcoming
		</Button>
		<Button size="sm" variant={view === 'past' ? 'default' : 'secondary'} onclick={() => (view = 'past')}>
			Past
		</Button>
		<Button size="sm" variant={view === 'all' ? 'default' : 'secondary'} onclick={() => (view = 'all')}>
			All
		</Button>
		{#if restoredAt}
			<span class="ml-auto text-xs text-muted-foreground">Updated {restoredAt}</span>
		{/if}
	</div>

	<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
		<StatCard label="Events shown" value={displayed.length} sub="after the view filter" />
		<StatCard label="Upcoming" value={upcomingCount} sub="today or later" />
		<StatCard
			label="Overlap alerts"
			value={alertCount}
			sub="open plan / watchlist exposure"
			tone={alertCount > 0 ? 'loss' : 'neutral'}
		/>
		<StatCard label="Window" value="{days}d" sub="forward, 90d past" />
	</div>

	{#if error}
		<div class="rounded-lg border border-warn/40 bg-warn/10 px-3 py-2 text-xs text-warn" role="alert">
			{error}
		</div>
	{/if}

	{#if loading && events.length === 0}
		<SectionCard>
			<div class="flex items-center gap-2 text-sm text-muted-foreground">
				<LoaderCircleIcon class="size-4 animate-spin" aria-hidden="true" />
				Loading events…
			</div>
		</SectionCard>
	{:else}
		{#if alertCount > 0}
			<SectionCard class="border-loss/35">
				{#snippet actions()}
					<StatusBadge tone="loss">{alertCount} overlap alert{alertCount === 1 ? '' : 's'}</StatusBadge>
				{/snippet}
				<div class="space-y-3">
					<p class="flex items-center gap-1.5 text-xs text-muted-foreground">
						<TriangleAlertIcon class="size-3.5 text-loss" aria-hidden="true" />
						An event coincides with a symbol an open plan or watchlist is exposed to.
					</p>
					{#each alerts as a (a.event.date + a.event.symbol + a.event.type)}
						<div class="rounded-lg border bg-muted/40 px-3 py-2">
							<div class="flex flex-wrap items-center gap-2">
								<StatusBadge tone={typeMeta(a.event.type).tone}>{typeMeta(a.event.type).label}</StatusBadge>
								<span class="font-mono text-sm font-semibold">{a.event.symbol}</span>
								<span class="text-xs text-muted-foreground">{fmtDate(a.event.date)}</span>
							</div>
							<div class="mt-1 text-sm">{a.message}</div>
						</div>
					{/each}
				</div>
			</SectionCard>
		{/if}

		{#if note}
			<p class="text-xs text-muted-foreground">{note}</p>
		{/if}

		{#if displayed.length === 0}
			<SectionCard>
				<EmptyState
					title={events.length === 0
						? `No events in the next ${days} days`
						: view === 'past'
							? 'No past events saved yet'
							: 'No events match the current filter'}
					description={events.length === 0
						? 'Try a wider window, or refresh once the calendar source responds.'
						: view === 'past'
							? 'Past events accumulate as you visit the page.'
							: 'Switch the view back to All to see every event in the window.'}
				/>
			</SectionCard>
		{:else}
			<div class="space-y-4">
				{#each grouped as [date, dayEvents] (date)}
					<SectionCard title={fmtDate(date)} description={`Scheduled for ${date}`}>
						{#snippet actions()}
							<StatusBadge tone="muted">{relative(date)}</StatusBadge>
						{/snippet}
						<div class="space-y-0.5">
							{#each dayEvents as ev (ev.type + ev.symbol + ev.name)}
								<div
									class="flex flex-wrap items-center gap-2.5 rounded-md border border-transparent px-2.5 py-1.5 hover:border-border hover:bg-muted/40"
								>
									<span class="w-20 shrink-0">
										<StatusBadge tone={typeMeta(ev.type).tone}>{typeMeta(ev.type).label}</StatusBadge>
									</span>
									<span class="w-14 shrink-0 font-mono text-sm font-semibold">{ev.symbol || ''}</span>
									<span class="text-sm">{ev.name}</span>
									<span class="min-w-32 flex-1 text-xs text-muted-foreground">{ev.note}</span>
									<span class="text-[11px] text-muted-foreground">{ev.source}</span>
								</div>
							{/each}
						</div>
					</SectionCard>
				{/each}
			</div>
		{/if}
	{/if}
</div>
