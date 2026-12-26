<script>
	/**
	 * Doctor — the same checks as `axiom doctor`, composed from the API the page already has.
	 *
	 * The CLI built this client-side, so the UI can too: server reachability and version, the
	 * configured model, market-data provider health, the simulator, and the scheduler. Each row
	 * says what failed, not just that something did.
	 */
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import { fmtNum } from '$lib/format';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import { Button } from '$lib/components/ui/button/index.js';

	let checks = $state([]);
	let loading = $state(true);
	let error = $state('');

	async function load() {
		loading = true;
		error = '';
		const rows = [];
		const add = (check, ok, detail = '') => rows.push({ check, ok, detail });

		let health = null;
		try {
			health = await api.health();
			add('server reachable', true, `v${health.version ?? '?'} · ${health.git_sha ?? '?'}`);
			add(
				'market data',
				health.yahoo?.state === 'ok',
				`${health.yahoo?.state ?? 'unknown'} · ${fmtNum(health.cached_symbols ?? 0, 0)} symbols cached`
			);
			add('modules', (health.modules?.count ?? 0) > 0, `${health.modules?.count ?? 0} loaded`);
			add(
				'plugins',
				true,
				`${health.plugins?.count ?? 0} loaded` +
					(health.plugins?.count ? ` (${(health.plugins.loaded || []).join(', ')})` : '')
			);
			add('uptime', true, `${fmtNum((health.uptime_s ?? 0) / 3600, 1)} h`);
		} catch (e) {
			add('server reachable', false, e.message);
		}

		try {
			const cfg = await api.agent.config();
			add(
				'model configured',
				Boolean(cfg.provider),
				`${cfg.provider || '?'} / ${cfg.model || '?'}${cfg.api_key_set ? '' : ' (no key set)'}`
			);
			if (cfg.quick_model) add('quick model', true, `${cfg.quick_provider || cfg.provider} / ${cfg.quick_model}`);
			add('self-config', true, cfg.self_config || 'jobs');
		} catch (e) {
			add('model configured', false, e.message);
		}

		try {
			const prov = await api.dataProviders(24, 5);
			const unhealthy = (prov.providers || []).filter((p) => p.rate_limited > 0 || p.failed > 0);
			add(
				'provider telemetry',
				true,
				prov.providers?.length
					? (prov.providers || [])
							.map((p) => `${p.provider} ${p.ok}/${p.calls}${p.rate_limited ? ` (${p.rate_limited} rl)` : ''}`)
							.join(' · ')
					: 'no calls in 24 h'
			);
			if (unhealthy.length) {
				add(
					'provider failures',
					false,
					unhealthy.map((p) => `${p.provider}: ${p.last_error?.error_class || 'error'}`).join(' · ')
				);
			}
		} catch (e) {
			add('provider telemetry', false, e.message);
		}

		try {
			const econ = await api.econ.counts();
			add('economy simulator', true, `model ${econ.model_version ?? '?'} · ${JSON.stringify(econ.counts ?? {})}`);
		} catch (e) {
			add('economy simulator', false, e.message);
		}

		try {
			const jobs = await api.jobs.list();
			const enabled = (jobs.jobs || []).filter((j) => j.enabled !== false);
			add('scheduler', true, `${enabled.length} enabled of ${jobs.count ?? enabled.length}`);
		} catch (e) {
			add('scheduler', false, e.message);
		}

		// Q5-5: could this instance trade? `/health` says the process is alive; these rows say the
		// keys, broker, data, schedule and reconciliation are actually usable.
		try {
			const readiness = await api.portfolioReadiness();
			for (const item of readiness.items || []) add(item.label, item.ok, item.detail);
		} catch (e) {
			add('trading readiness', false, e.message);
		}

		checks = rows;
		loading = false;
	}

	onMount(load);

	const failing = $derived(checks.filter((c) => c.ok === false));
	const unknown = $derived(checks.filter((c) => c.ok === null || c.ok === undefined));
</script>

<PageHeader
	title="Doctor"
	description="The same checks as axiom doctor: server, model, providers, simulator, scheduler and trading readiness. A failing row names what to look at."
>
	{#snippet actions()}
		<Button variant="outline" size="sm" onclick={load} disabled={loading}>Re-run checks</Button>
	{/snippet}
</PageHeader>

<div class="space-y-6">
	{#if error}
		<div class="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
			{error}
		</div>
	{/if}

	<SectionCard title="Checks" description={loading ? 'Running…' : `${checks.length - failing.length - unknown.length}/${checks.length} passing${unknown.length ? ` · ${unknown.length} unknown` : ''}`}>
		{#snippet actions()}
			<StatusBadge tone={loading ? 'info' : failing.length ? 'loss' : unknown.length ? 'warn' : 'gain'}>
				{loading ? 'running' : failing.length ? `${failing.length} failing` : unknown.length ? `${unknown.length} unknown` : 'all pass'}
			</StatusBadge>
		{/snippet}
		<div class="divide-y">
			{#each checks as check (check.check)}
				<div class="flex flex-wrap items-baseline gap-2 py-2">
					<StatusBadge tone={check.ok === false ? 'loss' : check.ok ? 'gain' : 'info'}>
						{check.ok === false ? 'fail' : check.ok ? 'ok' : 'unknown'}
					</StatusBadge>
					<span class="w-40 text-sm font-medium">{check.check}</span>
					<span class="min-w-0 flex-1 break-words text-xs text-muted-foreground">{check.detail}</span>
				</div>
			{/each}
			{#if !checks.length && !loading}
				<p class="py-4 text-sm text-muted-foreground">No checks ran.</p>
			{/if}
		</div>
	</SectionCard>

	{#if failing.length}
		<SectionCard title="What a failing row usually means">
			<ul class="list-disc space-y-1 pl-5 text-xs text-muted-foreground">
				<li><b>server reachable</b> — the backend is down or the proxy is not pointing at it.</li>
				<li><b>market data</b> — Yahoo is unreachable; check the Data sources panel on /data.</li>
				<li><b>model configured</b> — Settings → provider/model, or the key is missing.</li>
				<li><b>provider failures</b> — a rate limit is transient; a repeating no_data is a bad ticker.</li>
				<li><b>scheduler</b> — the job store failed to open; check /logs.</li>
			</ul>
		</SectionCard>
	{/if}
</div>
