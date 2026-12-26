<script>
	/**
	 * Audit & tracing (#91/#92/#94).
	 *
	 * The read surface over the ledger: every LLM call with its exact request and
	 * response, every outbound API call, every trade decision, and the settings
	 * that decide what gets recorded. This page is the reason the ledger exists —
	 * an audit trail nobody can read is not an audit trail.
	 *
	 * Layout follows web/DESIGN.md: PageHeader, StatCard grid, SectionCards with
	 * `flush` tables, tokens only, `.tnum` on numbers.
	 */
	import { onMount } from 'svelte';
	import { toast } from 'svelte-sonner';
	import { api } from '$lib/api';
	import { fmtNum } from '$lib/format';
	import { cn } from '$lib/utils.js';

	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';

	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Switch } from '$lib/components/ui/switch/index.js';
	import { ScrollArea } from '$lib/components/ui/scroll-area/index.js';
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
	import {
		Tabs,
		TabsContent,
		TabsList,
		TabsTrigger
	} from '$lib/components/ui/tabs/index.js';
	import {
		Sheet,
		SheetContent,
		SheetDescription,
		SheetHeader,
		SheetTitle
	} from '$lib/components/ui/sheet/index.js';

	// --- shared state -------------------------------------------------------

	let tab = $state('overview');
	let days = $state(7);
	let stats = $state(null);
	let config = $state(null);
	let error = $state('');

	// confirm() → AlertDialog. A native confirm can be suppressed by the browser,
	// which makes a destructive button silently do nothing.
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
	let loaded = $state(false);

	const WINDOWS = [
		{ key: 1, label: '24h' },
		{ key: 7, label: '7d' },
		{ key: 30, label: '30d' },
		{ key: 90, label: '90d' },
		{ key: 0, label: 'All' }
	];

	function windowArg() {
		return days === 0 ? { days: null } : { days };
	}

	// --- calls --------------------------------------------------------------

	let calls = $state([]);
	let callsTotal = $state(0);
	let callsLoading = $state(false);
	let callFilters = $state({ role: '', provider: '', model: '', q: '', ok: '', prompt_id: '', session_id: '' });
	let callsLimit = $state(100);

	async function loadCalls() {
		callsLoading = true;
		try {
			const r = await api.audit.calls({
				...windowArg(),
				role: callFilters.role,
				provider: callFilters.provider,
				model: callFilters.model,
				q: callFilters.q,
				prompt_id: callFilters.prompt_id,
				session_id: callFilters.session_id,
				ok: callFilters.ok === '' ? null : callFilters.ok === '1',
				limit: callsLimit
			});
			calls = r.calls || [];
			callsTotal = r.total ?? calls.length;
		} catch (e) {
			error = e.message;
		} finally {
			callsLoading = false;
		}
	}

	// --- the call inspector -------------------------------------------------

	let selectedId = $state(null);
	let selected = $state(null);
	let detailTab = $state('request');
	let detailLoading = $state(false);

	async function inspect(id) {
		selectedId = id;
		selected = null;
		detailTab = 'request';
		detailLoading = true;
		try {
			selected = await api.audit.call(id);
		} catch (e) {
			error = e.message;
		} finally {
			detailLoading = false;
		}
	}

	// --- http ---------------------------------------------------------------

	let http = $state([]);
	let httpsLoading = $state(false);
	let httpFilters = $state({ provider: '', kind: '', q: '', ok: '' });

	async function loadHttp() {
		httpsLoading = true;
		try {
			const r = await api.audit.http({
				...windowArg(),
				provider: httpFilters.provider,
				kind: httpFilters.kind,
				q: httpFilters.q,
				ok: httpFilters.ok === '' ? null : httpFilters.ok === '1'
			});
			http = r.requests || [];
		} catch (e) {
			error = e.message;
		} finally {
			httpsLoading = false;
		}
	}

	// --- decisions ----------------------------------------------------------

	let decisions = $state([]);
	let decisionsLoading = $state(false);
	let decisionFilters = $state({ subject: '', outcome: '', kind: '' });

	async function loadDecisions() {
		decisionsLoading = true;
		try {
			const r = await api.audit.decisions({
				...windowArg(),
				subject: decisionFilters.subject,
				outcome: decisionFilters.outcome,
				kind: decisionFilters.kind
			});
			decisions = r.decisions || [];
		} catch (e) {
			error = e.message;
		} finally {
			decisionsLoading = false;
		}
	}

	// --- config -------------------------------------------------------------

	let saving = $state(false);
	// The Switch primitive binds `checked` rather than exposing an
	// onCheckedChange callback, so the toggles own local state that is seeded
	// from the server config and pushed back on change. `seeded` guards the
	// first run, so loading the page does not immediately "save" the values it
	// just read.
	let storeBodies = $state(true);
	let rawMirror = $state(true);
	let seeded = $state(false);

	function seedConfig(next) {
		config = next;
		seeded = false;
		storeBodies = !!next?.store_bodies;
		rawMirror = !!next?.raw_mirror;
		// Let the effect observe the new values before it starts writing.
		queueMicrotask(() => (seeded = true));
	}

	$effect(() => {
		const want = { store_bodies: storeBodies, raw_mirror: rawMirror };
		if (!seeded || !config) return;
		if (want.store_bodies === !!config.store_bodies && want.raw_mirror === !!config.raw_mirror) return;
		saveConfig(want);
	});

	async function saveConfig(patch) {
		saving = true;
		try {
			seedConfig(await api.audit.saveConfig(patch));
			toast.success('Audit settings saved.');
		} catch (e) {
			error = e.message;
			// Put the toggles back where the server still thinks they are.
			await refreshConfig();
		} finally {
			saving = false;
		}
	}

	async function refreshConfig() {
		try {
			seedConfig(await api.audit.config());
		} catch (e) {
			error = e.message;
		}
	}

	async function purge() {
		const ok = await confirmAction({
			title: 'Purge ledger rows',
			description: `Delete ledger rows older than ${days === 0 ? 'the whole history' : days + ' days'}? This cannot be undone.`,
			confirmLabel: 'Purge',
			destructive: true
		});
		if (!ok) return;
		try {
			const r = await api.audit.purge(days === 0 ? { before: '1970-01-01T00:00:00' } : { days });
			const total = Object.values(r.deleted || {}).reduce((a, b) => a + b, 0);
			toast.success(`Purged ${total} ledger row(s).`);
			await loadAll();
		} catch (e) {
			error = e.message;
		}
	}

	// --- exports (publication bundles, feature #95) -------------------------

	let exports = $state([]);
	let exportsLoading = $state(false);
	let building = $state(false);
	let exportScope = $state('all');
	let exportSession = $state('');
	let exportIncludeBodies = $state(true);
	let lastBundle = $state(null);

	async function loadExports() {
		exportsLoading = true;
		try {
			const r = await api.audit.exports();
			exports = r.exports || [];
		} catch (e) {
			error = e.message;
		} finally {
			exportsLoading = false;
		}
	}

	async function buildExport() {
		building = true;
		error = '';
		info = '';
		try {
			const payload =
				exportScope === 'session'
					? { scope: 'session', scope_id: exportSession.trim(), include_bodies: exportIncludeBodies }
					: { scope: exportScope, include_bodies: exportIncludeBodies, ...windowArg() };
			const r = await api.audit.buildExport(payload);
			lastBundle = r;
			info = `Bundle built: ${r.files.length} files, ${Math.round(r.bytes / 1024)} KB.`;
			toast.success('Audit bundle ready to download.');
			await loadExports();
		} catch (e) {
			error = e.message;
		} finally {
			building = false;
		}
	}

	async function delExport(id) {
		const ok = await confirmAction({
			title: 'Delete bundle',
			description: 'Delete this bundle file? The provenance row stays in the ledger.',
			confirmLabel: 'Delete',
			destructive: true
		});
		if (!ok) return;
		try {
			await api.audit.deleteExport(id);
			await loadExports();
		} catch (e) {
			error = e.message;
		}
	}

	// --- load ---------------------------------------------------------------

	onMount(async () => {
		// Deep links. The Activity Log (/logs) emits these, and Prompt Studio emits
		// the prompt one, so all four have to be handled or the link silently lands
		// on the Overview tab and looks broken:
		//   /audit?prompt=critic.system   filter the calls to one prompt template
		//   /audit?session=<sid>          filter to one research session
		//   /audit?call=<id>              open that call's inspector
		//   /audit?tab=http|decisions|exports|settings|calls
		const q = new URLSearchParams(location.search);
		const promptId = q.get('prompt');
		const sessionId = q.get('session');
		const callId = q.get('call');
		const wanted = q.get('tab');
		// Only accept a tab the page actually has, so a stale or hand-typed link
		// cannot set `tab` to a value with no TabsContent (a blank panel).
		const TABS = ['overview', 'calls', 'http', 'decisions', 'exports', 'settings'];
		if (wanted && TABS.includes(wanted)) tab = wanted;
		if (promptId) {
			callFilters.prompt_id = promptId;
			tab = 'calls';
		}
		if (sessionId) {
			callFilters.session_id = sessionId;
			tab = 'calls';
		}
		await loadAll();
		// After the list is in, so the inspector opens over populated data and the
		// close handler has a list to return to.
		if (callId) await inspect(callId);
	});

	async function loadAll() {
		error = '';
		try {
			const [s, c] = await Promise.all([api.audit.stats(windowArg()), api.audit.config()]);
			stats = s;
			seedConfig(c);
			await Promise.all([loadCalls(), loadHttp(), loadDecisions(), loadExports()]);
		} catch (e) {
			error = e.message;
		} finally {
			loaded = true;
		}
	}

	async function reload() {
		try {
			stats = await api.audit.stats(windowArg());
		} catch (e) {
			error = e.message;
		}
	}

	// --- formatting ---------------------------------------------------------

	function fmtTs(ts) {
		if (!ts) return '—';
		const d = new Date(ts * 1000);
		return (
			d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) +
			' ' +
			d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', second: '2-digit' })
		);
	}

	function fmtUsd(v) {
		const n = Number(v ?? 0);
		if (!n) return '$0.00';
		if (n < 0.01) return `$${n.toFixed(5)}`;
		return `$${n.toFixed(2)}`;
	}

	function fmtTokens(v) {
		const n = Number(v ?? 0);
		if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
		if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
		return String(n);
	}

	function fmtMs(v) {
		const n = Number(v ?? 0);
		return n >= 1000 ? `${(n / 1000).toFixed(1)}s` : `${Math.round(n)}ms`;
	}

	function pretty(v) {
		try {
			return JSON.stringify(v, null, 2);
		} catch {
			return String(v);
		}
	}

	/** A short, readable label for which pass a call belonged to. */
	function roleTone(role) {
		if (!role) return 'muted';
		if (role === 'brief') return 'info';
		if (role === 'critic') return 'warn';
		if (role.startsWith('debate')) return 'info';
		if (role === 'panel_moderator') return 'info';
		return 'muted';
	}

	async function copyText(text, what) {
		try {
			await navigator.clipboard.writeText(text);
			toast.success(`${what} copied.`);
		} catch {
			toast.error('Copy failed — select the text instead.');
		}
	}

	/** A curl command for a call, so it can be replayed by hand. */
	function asCurl(call) {
		const url = call.endpoint || call.base_url;
		const body = pretty(call.request);
		return `curl -X POST '${url}' \\\n  -H 'Content-Type: application/json' \\\n  -H 'Authorization: Bearer $API_KEY' \\\n  -d '${body.replace(/'/g, "'\\''")}'`;
	}

	const spendTone = $derived((stats?.cost_usd ?? 0) > 0 ? 'neutral' : 'muted');
	const errorTone = $derived((stats?.error_rate ?? 0) > 0 ? 'warn' : 'gain');
</script>

<PageHeader
	title="Audit & Calls"
	description="Every LLM call and every outbound API call Axiom made, with the exact request and response. This is the record that makes research publishable — it is append-only."
>
	{#snippet actions()}
		<div class="inline-flex rounded-lg border border-border p-0.5">
			{#each WINDOWS as w (w.key)}
				<button
					type="button"
					class={cn(
						'rounded-md px-2.5 py-1 text-xs font-medium transition-colors',
						w.key === days ? 'bg-primary text-primary-foreground' : 'text-muted-foreground hover:bg-accent'
					)}
					aria-pressed={w.key === days}
					onclick={() => {
						days = w.key;
						loadAll();
					}}
				>
					{w.label}
				</button>
			{/each}
		</div>
		<Button variant="outline" size="sm" onclick={loadAll}>↻ Refresh</Button>
	{/snippet}
</PageHeader>

{#if error}
	<div class="mb-6 rounded-lg border border-destructive/40 bg-destructive/5 px-4 py-3 text-sm text-destructive">
		{error}
	</div>
{/if}

{#if config && !config.enabled}
	<div class="mb-6 flex items-start gap-2.5 rounded-lg border border-warn/35 bg-warn/10 px-3 py-2.5 text-xs leading-relaxed text-warn">
		<span>
			<b>Audit recording is switched off</b> (<code>AXIOM_AUDIT_ENABLED=0</code>). New calls will not
			be recorded. Existing rows below are still readable.
		</span>
	</div>
{/if}

<AsyncState loading={!loaded} {error} retry={loadAll}>
	<Tabs bind:value={tab}>
		<TabsList>
			<TabsTrigger value="overview">Overview</TabsTrigger>
			<TabsTrigger value="calls">LLM calls</TabsTrigger>
			<TabsTrigger value="http">API calls</TabsTrigger>
			<TabsTrigger value="decisions">Decisions</TabsTrigger>
			<TabsTrigger value="exports">Exports</TabsTrigger>
			<TabsTrigger value="settings">Settings</TabsTrigger>
		</TabsList>

		<!-- ============================ OVERVIEW ============================ -->
		<TabsContent value="overview" class="mt-4 space-y-6">
			{#if stats}
				<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
					<StatCard label="LLM calls" value={fmtNum(stats.calls, 0)} sub={`${stats.failed_calls} failed`} />
					<StatCard label="Tokens" value={fmtTokens(stats.tokens_total)}
						sub={`${fmtTokens(stats.tokens_prompt)} in · ${fmtTokens(stats.tokens_completion)} out`} />
					<StatCard label="Cost" value={fmtUsd(stats.cost_usd)}
						sub={stats.tokens_estimated_calls ? `${stats.tokens_estimated_calls} estimated` : 'all measured'}
						tone={spendTone} />
					<StatCard label="Error rate" value={`${(stats.error_rate * 100).toFixed(1)}%`}
						sub={`p50 ${fmtMs(stats.p50_ms)} · p95 ${fmtMs(stats.p95_ms)}`} tone={errorTone} />
				</div>

				<div class="grid gap-4 lg:grid-cols-2">
					<SectionCard title="Calls by model" description="where the spend actually goes" flush>
						{#if (stats.by_model || []).length}
							<Table>
								<TableHeader>
									<TableRow>
										<TableHead>Model</TableHead>
										<TableHead class="text-right">Calls</TableHead>
										<TableHead class="text-right">Tokens</TableHead>
										<TableHead class="text-right">Cost</TableHead>
										<TableHead class="text-right">Avg</TableHead>
									</TableRow>
								</TableHeader>
								<TableBody>
									{#each stats.by_model as m (m.key)}
										<TableRow>
											<TableCell class="font-medium">{m.key || '—'}</TableCell>
											<TableCell class="tnum text-right">{m.calls}</TableCell>
											<TableCell class="tnum text-right">{fmtTokens(m.tokens)}</TableCell>
											<TableCell class="tnum text-right">{fmtUsd(m.cost_usd)}</TableCell>
											<TableCell class="tnum text-right text-muted-foreground">{fmtMs(m.avg_ms)}</TableCell>
										</TableRow>
									{/each}
								</TableBody>
							</Table>
						{:else}
							<EmptyState title="No calls in this window" description="Run a research brief, or widen the time window." />
						{/if}
					</SectionCard>

					<SectionCard title="Calls by pass" description="the brief, the critic, each debate persona, the moderator" flush>
						{#if (stats.by_role || []).length}
							<Table>
								<TableHeader>
									<TableRow>
										<TableHead>Pass</TableHead>
										<TableHead class="text-right">Calls</TableHead>
										<TableHead class="text-right">Tokens</TableHead>
										<TableHead class="text-right">Cost</TableHead>
									</TableRow>
								</TableHeader>
								<TableBody>
									{#each stats.by_role as r (r.key)}
										<TableRow>
											<TableCell><StatusBadge tone={roleTone(r.key)}>{r.key || 'unattributed'}</StatusBadge></TableCell>
											<TableCell class="tnum text-right">{r.calls}</TableCell>
											<TableCell class="tnum text-right">{fmtTokens(r.tokens)}</TableCell>
											<TableCell class="tnum text-right">{fmtUsd(r.cost_usd)}</TableCell>
										</TableRow>
									{/each}
								</TableBody>
							</Table>
						{:else}
							<EmptyState title="Nothing recorded yet" description="Every LLM pass is recorded once a run starts." />
						{/if}
					</SectionCard>
				</div>

				<div class="grid gap-4 lg:grid-cols-2">
					<SectionCard title="Outbound API calls" description="news, sentiment, search, crypto, macro, broker" flush>
						<div class="grid grid-cols-2 gap-3 border-b border-border px-4 py-3 sm:grid-cols-4">
							<div>
								<div class="text-[11px] uppercase tracking-wider text-muted-foreground">Calls</div>
								<div class="tnum text-lg font-semibold">{stats.http.calls}</div>
							</div>
							<div>
								<div class="text-[11px] uppercase tracking-wider text-muted-foreground">Failed</div>
								<div class={cn('tnum text-lg font-semibold', stats.http.failed ? 'text-loss' : '')}>
									{stats.http.failed}
								</div>
							</div>
							<div>
								<div class="text-[11px] uppercase tracking-wider text-muted-foreground">Downloaded</div>
								<div class="tnum text-lg font-semibold">{fmtTokens(stats.http.response_bytes)}B</div>
							</div>
							<div>
								<div class="text-[11px] uppercase tracking-wider text-muted-foreground">Avg</div>
								<div class="tnum text-lg font-semibold">{fmtMs(stats.http.avg_duration_ms)}</div>
							</div>
						</div>
						{#if (stats.http.by_provider || []).length}
							<Table>
								<TableHeader>
									<TableRow>
										<TableHead>Provider</TableHead>
										<TableHead>Kind</TableHead>
										<TableHead class="text-right">Calls</TableHead>
										<TableHead class="text-right">Failed</TableHead>
									</TableRow>
								</TableHeader>
								<TableBody>
									{#each stats.http.by_provider as p (p.provider + p.kind)}
										<TableRow>
											<TableCell class="font-medium">{p.provider || '—'}</TableCell>
											<TableCell class="text-muted-foreground">{p.kind || '—'}</TableCell>
											<TableCell class="tnum text-right">{p.calls}</TableCell>
											<TableCell class={cn('tnum text-right', p.failed ? 'text-loss' : 'text-muted-foreground')}>
												{p.failed}
											</TableCell>
										</TableRow>
									{/each}
								</TableBody>
							</Table>
						{:else}
							<EmptyState title="No external calls in this window" />
						{/if}
					</SectionCard>

					<SectionCard title="Decisions & integrity" description="what the research concluded, and how trustworthy the record is">
						<div class="grid grid-cols-2 gap-3 px-4 py-3 sm:grid-cols-3">
							<div>
								<div class="text-[11px] uppercase tracking-wider text-muted-foreground">Decisions</div>
								<div class="tnum text-lg font-semibold">{stats.decisions.total}</div>
							</div>
							<div>
								<div class="text-[11px] uppercase tracking-wider text-muted-foreground">Hits</div>
								<div class="tnum text-lg font-semibold text-gain">{stats.decisions.hits}</div>
							</div>
							<div>
								<div class="text-[11px] uppercase tracking-wider text-muted-foreground">Misses</div>
								<div class="tnum text-lg font-semibold text-loss">{stats.decisions.misses}</div>
							</div>
							<div>
								<div class="text-[11px] uppercase tracking-wider text-muted-foreground">Truncated bodies</div>
								<div class="tnum text-lg font-semibold">{stats.bodies_truncated}</div>
							</div>
							<div>
								<div class="text-[11px] uppercase tracking-wider text-muted-foreground">Redactions</div>
								<div class="tnum text-lg font-semibold">{stats.redactions}</div>
							</div>
							<div>
								<div class="text-[11px] uppercase tracking-wider text-muted-foreground">Ledger rows</div>
								<div class="tnum text-lg font-semibold">
									{fmtNum(
										(config?.counts?.audit_llm_calls || 0) +
											(config?.counts?.audit_http || 0) +
											(config?.counts?.audit_decisions || 0),
										0
									)}
								</div>
							</div>
						</div>
						<p class="border-t border-border px-4 py-3 text-xs leading-relaxed text-muted-foreground">
							<b>{stats.redactions}</b> secret value(s) were removed before storage. Keys are never
							written — only a <span class="tnum">sha256</span> fingerprint, so key rotation stays
							auditable without the key itself.
						</p>
					</SectionCard>
				</div>
			{/if}
		</TabsContent>

		<!-- ============================== CALLS ============================== -->
		<TabsContent value="calls" class="mt-4">
			<SectionCard title="LLM calls" description="newest first — click a row to see the exact request and response" flush>
				{#snippet actions()}
					<Button variant="outline" size="sm" onclick={loadCalls} disabled={callsLoading}>
						{callsLoading ? 'loading…' : '↻'}
					</Button>
				{/snippet}

				<div class="flex flex-wrap items-center gap-2 border-b border-border px-4 py-3">
					<Input class="w-40" placeholder="Search error/model…" bind:value={callFilters.q}
						aria-label="Search calls" onkeydown={(e) => e.key === 'Enter' && loadCalls()} />
					<Input class="w-36" placeholder="Pass (brief…)" bind:value={callFilters.role} aria-label="Filter by pass" />
					<Input class="w-36" placeholder="Provider" bind:value={callFilters.provider} aria-label="Filter by provider" />
					<Input class="w-40" placeholder="Model" bind:value={callFilters.model} aria-label="Filter by model" />
					<select
						class="h-9 rounded-lg border border-input bg-transparent px-2.5 text-xs outline-none focus-visible:border-ring"
						bind:value={callFilters.ok}
						aria-label="Filter by outcome"
					>
						<option value="">Any outcome</option>
						<option value="1">Succeeded</option>
						<option value="0">Failed</option>
					</select>
					<select
						class="h-9 rounded-lg border border-input bg-transparent px-2.5 text-xs outline-none focus-visible:border-ring"
						bind:value={callsLimit}
						aria-label="Rows to show"
					>
						<option value={50}>50 rows</option>
						<option value={100}>100 rows</option>
						<option value={250}>250 rows</option>
						<option value={500}>500 rows</option>
					</select>
					<Button size="sm" onclick={loadCalls} disabled={callsLoading}>Apply</Button>
					<span class="ml-auto text-[11.5px] text-muted-foreground">{calls.length} of {callsTotal}</span>
				</div>

				{#if callFilters.prompt_id || callFilters.session_id}
					<div class="flex flex-wrap items-center gap-2 border-b border-border px-4 py-2">
						<span class="text-[11px] uppercase tracking-wider text-muted-foreground">filtered to</span>
						{#if callFilters.prompt_id}
							<StatusBadge tone="info">prompt {callFilters.prompt_id}</StatusBadge>
						{/if}
						{#if callFilters.session_id}
							<StatusBadge tone="info">session {callFilters.session_id}</StatusBadge>
						{/if}
						<Button
							variant="link"
							size="xs"
							onclick={() => {
								callFilters.prompt_id = '';
								callFilters.session_id = '';
								loadCalls();
							}}
						>
							clear
						</Button>
					</div>
				{/if}

				{#if calls.length}
					<div class="overflow-x-auto">
						<Table>
							<TableHeader>
								<TableRow>
									<TableHead>When</TableHead>
									<TableHead>Pass</TableHead>
									<TableHead>Model</TableHead>
									<TableHead>Session</TableHead>
									<TableHead class="text-right">Tokens</TableHead>
									<TableHead class="text-right">Cost</TableHead>
									<TableHead class="text-right">Latency</TableHead>
									<TableHead>Status</TableHead>
								</TableRow>
							</TableHeader>
							<TableBody>
								{#each calls as c (c.id)}
									<TableRow
										class={cn('cursor-pointer', selectedId === c.id && 'bg-accent')}
										onclick={() => inspect(c.id)}
									>
										<TableCell class="tnum whitespace-nowrap text-xs text-muted-foreground">{fmtTs(c.ts)}</TableCell>
										<TableCell>
											<StatusBadge tone={roleTone(c.role)}>{c.role || '—'}</StatusBadge>
											{#if c.round}<span class="tnum ml-1 text-[10px] text-muted-foreground">r{c.round}</span>{/if}
										</TableCell>
										<TableCell class="text-xs">{c.model || '—'}</TableCell>
										<TableCell class="text-xs">
											{#if c.session_id}
												<a class="text-primary hover:underline" href={`/research?session=${c.session_id}`}>{c.session_id}</a>
											{:else}
												<span class="text-muted-foreground">—</span>
											{/if}
										</TableCell>
										<TableCell class="tnum text-right text-xs">
											{fmtTokens(c.tokens_total)}
											{#if c.tokens_estimated}<span class="text-warn" title="estimated — provider reported no usage">~</span>{/if}
										</TableCell>
										<TableCell class="tnum text-right text-xs">{fmtUsd(c.cost_usd)}</TableCell>
										<TableCell class="tnum text-right text-xs text-muted-foreground">{fmtMs(c.duration_ms)}</TableCell>
										<TableCell>
											{#if c.ok}
												<StatusBadge tone="gain">{c.status}</StatusBadge>
											{:else}
												<StatusBadge tone="loss">{c.status || 'ERR'}</StatusBadge>
											{/if}
											{#if c.attempt > 1}
												<span class="tnum ml-1 text-[10px] text-warn" title="this call was retried">try {c.attempt}</span>
											{/if}
											{#if c.body_truncated}
												<span class="ml-1 text-[10px] text-warn" title="the body exceeded AXIOM_AUDIT_MAX_BODY">trunc</span>
											{/if}
										</TableCell>
									</TableRow>
								{/each}
							</TableBody>
						</Table>
					</div>
				{:else}
					<EmptyState
						title="No LLM calls recorded"
						description="Calls appear here as soon as a research session runs. Widen the time window if you expect older ones."
					/>
				{/if}
			</SectionCard>
		</TabsContent>

		<!-- ============================== HTTP =============================== -->
		<TabsContent value="http" class="mt-4">
			<SectionCard title="Outbound API calls" description="every external request, with its provider, size and latency" flush>
				{#snippet actions()}
					<Button variant="outline" size="sm" onclick={loadHttp} disabled={httpsLoading}>
						{httpsLoading ? 'loading…' : '↻'}
					</Button>
				{/snippet}

				<div class="flex flex-wrap items-center gap-2 border-b border-border px-4 py-3">
					<Input class="w-40" placeholder="Provider" bind:value={httpFilters.provider} aria-label="Filter by provider" />
					<Input class="w-36" placeholder="Kind (news…)" bind:value={httpFilters.kind} aria-label="Filter by kind" />
					<Input class="w-56" placeholder="Search URL / error" bind:value={httpFilters.q}
						aria-label="Search requests" onkeydown={(e) => e.key === 'Enter' && loadHttp()} />
					<select
						class="h-9 rounded-lg border border-input bg-transparent px-2.5 text-xs outline-none focus-visible:border-ring"
						bind:value={httpFilters.ok}
						aria-label="Filter by outcome"
					>
						<option value="">Any outcome</option>
						<option value="1">Succeeded</option>
						<option value="0">Failed</option>
					</select>
					<Button size="sm" onclick={loadHttp} disabled={httpsLoading}>Apply</Button>
					<span class="ml-auto text-[11.5px] text-muted-foreground">{http.length} shown</span>
				</div>

				{#if http.length}
					<div class="overflow-x-auto">
						<Table>
							<TableHeader>
								<TableRow>
									<TableHead>When</TableHead>
									<TableHead>Provider</TableHead>
									<TableHead>Kind</TableHead>
									<TableHead>URL</TableHead>
									<TableHead class="text-right">Size</TableHead>
									<TableHead class="text-right">Latency</TableHead>
									<TableHead>Status</TableHead>
								</TableRow>
							</TableHeader>
							<TableBody>
								{#each http as h (h.id)}
									<TableRow>
										<TableCell class="tnum whitespace-nowrap text-xs text-muted-foreground">{fmtTs(h.ts)}</TableCell>
										<TableCell class="text-xs font-medium">{h.provider || '—'}</TableCell>
										<TableCell class="text-xs text-muted-foreground">{h.kind || '—'}</TableCell>
										<TableCell class="max-w-[28rem] truncate text-xs text-muted-foreground" title={h.url}>
											{h.method} {h.url}
										</TableCell>
										<TableCell class="tnum text-right text-xs">{fmtTokens(h.response_bytes)}B</TableCell>
										<TableCell class="tnum text-right text-xs text-muted-foreground">{fmtMs(h.duration_ms)}</TableCell>
										<TableCell>
											{#if h.ok}
												<StatusBadge tone="gain">{h.status}</StatusBadge>
											{:else}
												<StatusBadge tone="loss">{h.status || 'ERR'}</StatusBadge>
											{/if}
										</TableCell>
									</TableRow>
								{/each}
							</TableBody>
						</Table>
					</div>
				{:else}
					<EmptyState
						title="No external calls in this window"
						description="News, sentiment, search, crypto and macro calls are recorded here as the agent makes them."
					/>
				{/if}
			</SectionCard>
		</TabsContent>

		<!-- ============================ DECISIONS ============================ -->
		<TabsContent value="decisions" class="mt-4">
			<SectionCard title="Decision ledger" description="what was decided, why, and what came of it" flush>
				{#snippet actions()}
					<Button variant="outline" size="sm" onclick={loadDecisions} disabled={decisionsLoading}>
						{decisionsLoading ? 'loading…' : '↻'}
					</Button>
				{/snippet}

				<div class="flex flex-wrap items-center gap-2 border-b border-border px-4 py-3">
					<Input class="w-32" placeholder="Symbol" bind:value={decisionFilters.subject}
						aria-label="Filter by symbol" onkeydown={(e) => e.key === 'Enter' && loadDecisions()} />
					<select
						class="h-9 rounded-lg border border-input bg-transparent px-2.5 text-xs outline-none focus-visible:border-ring"
						bind:value={decisionFilters.kind}
						aria-label="Filter by decision kind"
					>
						<option value="">Any kind</option>
						<option value="idea">Trade idea</option>
						<option value="plan">Plan</option>
						<option value="skip">Skipped</option>
						<option value="no_trade">No trade</option>
						<option value="execution">Execution</option>
						<option value="risk">Risk</option>
						<option value="gate">HITL gate</option>
					</select>
					<select
						class="h-9 rounded-lg border border-input bg-transparent px-2.5 text-xs outline-none focus-visible:border-ring"
						bind:value={decisionFilters.outcome}
						aria-label="Filter by outcome"
					>
						<option value="">Any outcome</option>
						<option value="hit">Hit</option>
						<option value="miss">Miss</option>
						<option value="pending">Pending</option>
					</select>
					<Button size="sm" onclick={loadDecisions} disabled={decisionsLoading}>Apply</Button>
					<span class="ml-auto text-[11.5px] text-muted-foreground">{decisions.length} shown</span>
				</div>

				{#if decisions.length}
					<div class="divide-y divide-border">
						{#each decisions as d (d.id)}
							<div class="px-4 py-3">
								<div class="flex flex-wrap items-center gap-2">
									<span class="text-sm font-semibold">{d.subject || '—'}</span>
									{#if d.side}<StatusBadge tone={d.side === 'long' ? 'gain' : 'loss'}>{d.side}</StatusBadge>{/if}
									{#if d.instrument}<StatusBadge tone="muted">{d.instrument}</StatusBadge>{/if}
									<StatusBadge tone="muted">{d.kind}</StatusBadge>
									{#if d.confidence}<span class="text-xs text-muted-foreground">confidence {d.confidence}</span>{/if}
									{#if d.sizing}<span class="text-xs text-muted-foreground">· size {d.sizing}</span>{/if}
									{#if d.risk_score != null}
										<StatusBadge tone={d.risk_score >= 7 ? 'loss' : d.risk_score >= 4 ? 'warn' : 'gain'}>
											risk {d.risk_score}/10
										</StatusBadge>
									{/if}
									{#if d.outcome}
										<StatusBadge tone={d.outcome === 'hit' ? 'gain' : d.outcome === 'miss' ? 'loss' : 'muted'}>
											{d.outcome}{d.outcome_pct != null ? ` ${d.outcome_pct > 0 ? '+' : ''}${d.outcome_pct.toFixed(2)}%` : ''}
										</StatusBadge>
									{/if}
									<span class="tnum ml-auto text-[11px] text-muted-foreground">{fmtTs(d.ts)}</span>
								</div>
								{#if d.reason}
									<p class="mt-1.5 max-w-[90ch] text-xs leading-relaxed text-muted-foreground">{d.reason}</p>
								{/if}
								<div class="mt-2 flex flex-wrap items-center gap-3 text-[11px] text-muted-foreground">
									{#if d.session_id}
										<a class="text-primary hover:underline" href={`/research?session=${d.session_id}`}>session {d.session_id}</a>
									{/if}
									{#if d.plan_id}
										<a class="text-primary hover:underline" href={`/plans/${d.plan_id}`}>plan →</a>
									{/if}
									{#if (d.call_ids || []).length}
										<button type="button" class="text-primary hover:underline"
											onclick={() => { tab = 'calls'; inspect(d.call_ids[0]); }}>
											{(d.call_ids || []).length} source call(s) →
										</button>
									{/if}
									{#if (d.evidence_refs || []).length}
										<span>{d.evidence_refs.length} evidence link(s)</span>
									{/if}
									{#if d.prompt_id}
										<span class="tnum">{d.prompt_id} v{d.prompt_version}</span>
									{/if}
								</div>
							</div>
						{/each}
					</div>
				{:else}
					<EmptyState
						title="No decisions recorded yet"
						description="Every trade idea a brief produces is written here with its reasoning and its evidence."
					/>
				{/if}
			</SectionCard>
		</TabsContent>

		<!-- ============================ EXPORTS ============================= -->
		<TabsContent value="exports" class="mt-4 space-y-6">
			<SectionCard
				title="Build a publication bundle"
				description="one self-describing, hash-verified zip a reviewer can check without Axiom"
			>
				<div class="space-y-4 px-4 py-4">
					<p class="max-w-[80ch] text-xs leading-relaxed text-muted-foreground">
						A bundle contains the report, every LLM call with its exact redacted request and
						response, every outbound API call, the decision rows, the tool steps, the prompt
						versions <b>actually used</b> with their bodies, a config snapshot, and a
						<code>manifest.json</code> holding a SHA-256 for every file. The
						<code>README.md</code> inside is written for someone who has never seen Axiom.
					</p>

					<div class="flex flex-wrap items-end gap-3">
						<div class="grid gap-1.5">
							<Label for="exp-scope">Scope</Label>
							<select
								id="exp-scope"
								class="h-9 rounded-lg border border-input bg-transparent px-2.5 text-xs outline-none focus-visible:border-ring"
								bind:value={exportScope}
							>
								<option value="all">Everything in the ledger</option>
								<option value="range">The selected time window</option>
								<option value="session">One research session</option>
							</select>
						</div>
						{#if exportScope === 'session'}
							<div class="grid min-w-[18rem] flex-1 gap-1.5">
								<Label for="exp-session">Session ID</Label>
								<Input id="exp-session" bind:value={exportSession}
									placeholder="e.g. e4bdc376-89e" />
							</div>
						{/if}
						<label class="flex items-center gap-2 pb-2 text-xs">
							<input type="checkbox" bind:checked={exportIncludeBodies} class="size-4" />
							include request/response bodies
						</label>
						<Button
							onclick={buildExport}
							disabled={building || (exportScope === 'session' && !exportSession.trim())}
						>
							{building ? 'building…' : 'Build bundle'}
						</Button>
					</div>

					{#if !exportIncludeBodies}
						<p class="text-[11px] text-warn">
							Without bodies the bundle keeps metadata only (model, tokens, cost, timing). Much
							smaller — and you lose the ability to read back what the model was asked.
						</p>
					{/if}

					{#if lastBundle}
						<div class="rounded-md border border-gain/35 bg-gain/5 px-3 py-2.5 text-xs">
							<div class="flex flex-wrap items-center gap-2">
								<StatusBadge tone="gain">ready</StatusBadge>
								<span class="tnum">{lastBundle.files.length} files · {Math.round(lastBundle.bytes / 1024)} KB</span>
								<a
									class="text-primary hover:underline"
									href={api.audit.exportDownloadUrl(lastBundle.export_id)}
									download={`axiom-audit-${lastBundle.export_id}.zip`}
								>
									Download {lastBundle.export_id}.zip →
								</a>
							</div>
							<p class="tnum mt-1 break-all text-[11px] text-muted-foreground">
								sha256 {lastBundle.sha256}
							</p>
							<p class="mt-1 text-[11px] text-muted-foreground">
								{lastBundle.manifest.counts.calls} calls ·
								{lastBundle.manifest.counts.decisions} decisions ·
								{lastBundle.manifest.counts.steps} steps ·
								{lastBundle.manifest.tokens.total} tokens ·
								${lastBundle.manifest.cost_usd}
							</p>
						</div>
					{/if}
				</div>
			</SectionCard>

			<SectionCard title="Bundle history" description="every bundle built, newest first" flush>
				{#snippet actions()}
					<Button variant="outline" size="sm" onclick={loadExports} disabled={exportsLoading}>
						{exportsLoading ? 'loading…' : '↻'}
					</Button>
				{/snippet}
				{#if exports.length}
					<div class="overflow-x-auto">
						<Table>
							<TableHeader>
								<TableRow>
									<TableHead>Built</TableHead>
									<TableHead>Scope</TableHead>
									<TableHead>Size</TableHead>
									<TableHead>SHA-256</TableHead>
									<TableHead class="text-right">Actions</TableHead>
								</TableRow>
							</TableHeader>
							<TableBody>
								{#each exports as x (x.id)}
									<TableRow>
										<TableCell class="tnum whitespace-nowrap text-xs text-muted-foreground">
											{fmtTs(x.ts)}
										</TableCell>
										<TableCell class="text-xs">
											<StatusBadge tone="muted">{x.scope}</StatusBadge>
											{#if x.scope_id}<span class="tnum ml-1 text-[10px] text-muted-foreground">{x.scope_id}</span>{/if}
										</TableCell>
										<TableCell class="tnum text-xs">{Math.round((x.bytes || 0) / 1024)} KB</TableCell>
										<TableCell class="tnum text-[11px] text-muted-foreground">
											{x.sha256 ? x.sha256.slice(0, 16) + '…' : '—'}
										</TableCell>
										<TableCell class="text-right">
											<a
												class="text-xs text-primary hover:underline"
												href={api.audit.exportDownloadUrl(x.id)}
												download={`axiom-audit-${x.id}.zip`}
											>
												Download
											</a>
											<Button variant="ghost" size="xs" class="ml-2" onclick={() => delExport(x.id)}>
												Delete file
											</Button>
										</TableCell>
									</TableRow>
								{/each}
							</TableBody>
						</Table>
					</div>
				{:else}
					<EmptyState
						title="No bundles built yet"
						description="Build one to hand a reviewer a checkable record of what the desk did."
					/>
				{/if}
			</SectionCard>
		</TabsContent>

		<!-- ============================ SETTINGS ============================= -->
		<TabsContent value="settings" class="mt-4 space-y-6">
			{#if config}
				<SectionCard title="What gets recorded" description="these control the ledger's size and its fidelity">
					<div class="space-y-4 px-4 py-4">
						<div class="flex items-start justify-between gap-6">
							<div class="min-w-0">
								<Label for="audit-bodies">Store request & response bodies</Label>
								<p class="mt-0.5 text-xs text-muted-foreground">
									Off records metadata only (model, tokens, cost, timing) — much smaller, but you
									lose the ability to read back what the model was actually asked.
								</p>
							</div>
							<Switch id="audit-bodies" bind:checked={storeBodies} />
						</div>

						<div class="flex items-start justify-between gap-6">
							<div class="min-w-0">
								<Label for="audit-mirror">Write the JSONL survival copy</Label>
								<p class="mt-0.5 text-xs text-muted-foreground">
									One line per call under <code>{config.raw_dir}</code>. This is what lets the ledger
									be rebuilt, and what a reviewer can read with <code>jq</code>.
								</p>
							</div>
							<Switch id="audit-mirror" bind:checked={rawMirror} />
						</div>

						<div class="flex items-end justify-between gap-6">
							<div class="min-w-0 flex-1">
								<Label for="audit-max-body">Max body size (bytes, per side)</Label>
								<p class="mt-0.5 text-xs text-muted-foreground">
									Larger bodies are truncated and the row is flagged. Default 262144 (256 KB).
								</p>
								<Input id="audit-max-body" class="mt-2 w-48" type="number" min="1024"
									value={config.max_body}
									onchange={(e) => saveConfig({ max_body: Number(e.currentTarget.value) })} />
							</div>
						</div>

						<div class="flex items-end justify-between gap-6">
							<div class="min-w-0 flex-1">
								<Label for="audit-retain">Retention (days)</Label>
								<p class="mt-0.5 text-xs text-muted-foreground">
									0 keeps everything. A positive value is a default for the purge button below —
									nothing is deleted automatically.
								</p>
								<Input id="audit-retain" class="mt-2 w-32" type="number" min="0"
									value={config.retain_days}
									onchange={(e) => saveConfig({ retain_days: Number(e.currentTarget.value) })} />
							</div>
						</div>
					</div>
				</SectionCard>

				<SectionCard title="Ledger contents" description="what is actually stored right now">
					<div class="grid grid-cols-2 gap-3 px-4 py-3 sm:grid-cols-3 lg:grid-cols-6">
						<div>
							<div class="text-[11px] uppercase tracking-wider text-muted-foreground">LLM calls</div>
							<div class="tnum text-lg font-semibold">{config.counts.audit_llm_calls}</div>
						</div>
						<div>
							<div class="text-[11px] uppercase tracking-wider text-muted-foreground">API calls</div>
							<div class="tnum text-lg font-semibold">{config.counts.audit_http}</div>
						</div>
						<div>
							<div class="text-[11px] uppercase tracking-wider text-muted-foreground">Decisions</div>
							<div class="tnum text-lg font-semibold">{config.counts.audit_decisions}</div>
						</div>
						<div>
							<div class="text-[11px] uppercase tracking-wider text-muted-foreground">Exports</div>
							<div class="tnum text-lg font-semibold">{config.counts.audit_exports}</div>
						</div>
						<div>
							<div class="text-[11px] uppercase tracking-wider text-muted-foreground">Prompts</div>
							<div class="tnum text-lg font-semibold">{config.counts.prompt_templates}</div>
						</div>
						<div>
							<div class="text-[11px] uppercase tracking-wider text-muted-foreground">Oldest</div>
							<div class="text-xs">{fmtTs(config.counts.oldest_ts)}</div>
						</div>
					</div>
					<div class="flex flex-wrap items-center gap-3 border-t border-border px-4 py-3 text-xs text-muted-foreground">
						<StatusBadge tone={config.available ? 'gain' : 'warn'}>
							{config.available ? 'ledger reachable' : 'ledger unavailable'}
						</StatusBadge>
						<StatusBadge tone={config.enabled ? 'gain' : 'warn'}>
							recording {config.enabled ? 'on' : 'off'}
						</StatusBadge>
						<span>database <code>{config.db || 'application database'}</code></span>
						<span>replay mode <code>{config.replay_mode}</code></span>
						{#if saving}<span class="text-info">saving…</span>{/if}
					</div>
				</SectionCard>

				<SectionCard title="Purge" description="delete ledger rows. There is deliberately no one-click 'delete everything'.">
					<div class="flex flex-wrap items-center justify-between gap-4 px-4 py-3">
						<p class="max-w-[70ch] text-xs leading-relaxed text-muted-foreground">
							Deletes rows older than the selected time window
							(<b>{days === 0 ? 'the entire history' : `the last ${days} day(s) are kept`}</b>).
							The record of what the desk did is the point of this feature, so this is a deliberate
							two-step action. Export a bundle first if you may need it.
						</p>
						<Button variant="destructive" size="sm" onclick={purge}>Purge older rows</Button>
					</div>
				</SectionCard>
			{/if}
		</TabsContent>
	</Tabs>
</AsyncState>

<!-- ============================ THE INSPECTOR ============================ -->
<Sheet open={selectedId !== null} onOpenChange={(v) => !v && (selectedId = null)}>
	<SheetContent class="w-full overflow-y-auto sm:max-w-3xl">
		<SheetHeader>
			<SheetTitle>LLM call</SheetTitle>
			<SheetDescription>
				{#if selected}
					<span class="tnum">{selected.provider || '—'} / {selected.model || '—'}</span>
					· {selected.role || 'unattributed'}
					{#if selected.round}· round {selected.round}{/if}
					· attempt {selected.attempt}
				{:else}
					Loading…
				{/if}
			</SheetDescription>
		</SheetHeader>

		{#if detailLoading}
			<p class="mt-4 text-sm text-muted-foreground" aria-busy="true">Loading call…</p>
		{:else if selected}
			<div class="mt-4 space-y-4">
				<div class="grid grid-cols-2 gap-3 sm:grid-cols-4">
					<div>
						<div class="text-[11px] uppercase tracking-wider text-muted-foreground">Status</div>
						<StatusBadge tone={selected.ok ? 'gain' : 'loss'}>{selected.status || 'ERR'}</StatusBadge>
					</div>
					<div>
						<div class="text-[11px] uppercase tracking-wider text-muted-foreground">Tokens</div>
						<div class="tnum text-sm font-medium">
							{selected.tokens_total}
							{#if selected.tokens_estimated}<span class="text-warn" title="estimated">~</span>{/if}
						</div>
					</div>
					<div>
						<div class="text-[11px] uppercase tracking-wider text-muted-foreground">Cost</div>
						<div class="tnum text-sm font-medium">{fmtUsd(selected.cost_usd)}</div>
					</div>
					<div>
						<div class="text-[11px] uppercase tracking-wider text-muted-foreground">Latency</div>
						<div class="tnum text-sm font-medium">{fmtMs(selected.duration_ms)}</div>
					</div>
				</div>

				{#if selected.error}
					<div class="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs text-destructive">
						{selected.error}
					</div>
				{/if}

				{#if selected.prompt_id}
					<div class="flex flex-wrap items-center gap-2 text-xs">
						<StatusBadge tone="info">prompt {selected.prompt_id} v{selected.prompt_version}</StatusBadge>
						<a class="text-primary hover:underline" href={`/prompts?template=${selected.prompt_id}&version=${selected.prompt_version}`}>
							open in Prompt Studio →
						</a>
					</div>
				{/if}

				{#if selected.tool_names?.length}
					<div class="flex flex-wrap items-center gap-1.5">
						<span class="text-[11px] uppercase tracking-wider text-muted-foreground">asked for</span>
						{#each selected.tool_names as t (t)}<StatusBadge tone="info">{t}</StatusBadge>{/each}
					</div>
				{/if}

				<div class="flex flex-wrap items-center gap-2">
					<Button variant="outline" size="sm" onclick={() => copyText(pretty(selected.request), 'Request')}>
						Copy request
					</Button>
					<Button variant="outline" size="sm" onclick={() => copyText(pretty(selected.response), 'Response')}>
						Copy response
					</Button>
					<Button variant="outline" size="sm" onclick={() => copyText(asCurl(selected), 'curl command')}>
						Copy as cURL
					</Button>
				</div>

				<div class="inline-flex rounded-lg border border-border p-0.5">
					{#each [['request', 'Request'], ['response', 'Response'], ['messages', 'Messages'], ['meta', 'Metadata']] as [k, label] (k)}
						<button
							type="button"
							class={cn(
								'rounded-md px-2.5 py-1 text-xs font-medium transition-colors',
								detailTab === k ? 'bg-primary text-primary-foreground' : 'text-muted-foreground hover:bg-accent'
							)}
							aria-pressed={detailTab === k}
							onclick={() => (detailTab = k)}
						>
							{label}
						</button>
					{/each}
				</div>

				{#if detailTab === 'messages'}
					<ScrollArea class="max-h-[28rem] rounded-md border border-border">
						<div class="flex flex-col gap-2 p-3">
							{#each selected.request?.messages || [] as m, i (i)}
								<div class="rounded-md border border-border bg-muted/30 px-3 py-2">
									<StatusBadge tone={m.role === 'system' ? 'warn' : m.role === 'assistant' ? 'info' : 'muted'}>
										{m.role}
									</StatusBadge>
									<p class="mt-1.5 text-xs whitespace-pre-wrap break-words">{m.content || '(no text)'}</p>
								</div>
							{:else}
								<p class="text-xs text-muted-foreground">
									This provider's request has no OpenAI-style <code>messages</code> array — see the
									Request tab for its native shape.
								</p>
							{/each}
						</div>
					</ScrollArea>
				{:else if detailTab === 'meta'}
					<pre class="tnum max-h-[28rem] overflow-auto rounded-md border border-border bg-muted/30 p-3 text-[11px] whitespace-pre-wrap break-words">{pretty(
						{
							id: selected.id,
							ts: selected.ts,
							session_id: selected.session_id,
							parent_id: selected.parent_id,
							plan_id: selected.plan_id,
							role: selected.role,
							round: selected.round,
							attempt: selected.attempt,
							provider: selected.provider,
							api: selected.api,
							model: selected.model,
							base_url: selected.base_url,
							endpoint: selected.endpoint,
							key_id: selected.key_id,
							system_sha: selected.system_sha,
							finish_reason: selected.finish_reason,
							body_truncated: selected.body_truncated,
							redactions: selected.redactions,
							request_id: selected.request_id
						}
					)}</pre>
				{:else}
					<pre class="tnum max-h-[28rem] overflow-auto rounded-md border border-border bg-muted/30 p-3 text-[11px] whitespace-pre-wrap break-words">{pretty(
						detailTab === 'request' ? selected.request : selected.response
					)}</pre>
				{/if}

				{#if selected.body_truncated}
					<p class="text-[11px] text-warn">
						This body exceeded the configured cap and was truncated. Raise
						<code>AXIOM_AUDIT_MAX_BODY</code> or switch off the cap for full fidelity.
					</p>
				{/if}
			</div>
		{/if}
	</SheetContent>
</Sheet>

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
