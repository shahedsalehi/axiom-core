<script>
	/**
	 * Jobs — scheduled work with a cadence and a run history (P2).
	 *
	 * The page is deliberately honest about the two different questions: a job's
	 * *configuration* (what will run and when) and its *runs* (what actually happened).
	 * A failed run links to the session and to the diagnostics skill, because "it failed"
	 * without a reason is the state this page exists to end.
	 */
	import { onMount } from 'svelte';
	import { toast } from 'svelte-sonner';
	import { api } from '$lib/api';
	import { cn } from '$lib/utils.js';

	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';

	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Badge } from '$lib/components/ui/badge/index.js';

	let jobs = $state([]);
	let stats = $state(null);
	let recentRuns = $state([]);
	let loading = $state(true);
	let error = $state('');
	let selectedId = $state('');
	let runs = $state([]);
	let busy = $state('');

	let creating = $state(false);
	let form = $state({
		name: '',
		job_kind: 'report',
		report_kind: 'morning',
		symbol: '',
		prompt: '',
		command: '',
		plan_id: '',
		schedule_kind: 'cron',
		schedule_expr: '0 13 * * 1-5',
		close_days: 'session',
		close_delay: 30,
		timezone: '',
		skills: '',
		catch_up: false
	});

	const selected = $derived(jobs.find((j) => j.id === selectedId) || null);
	const closeDrafts = {
		evening: { legacyName: 'Evening Brief (16:30 Mon-Thu)', name: 'Evening Brief', schedule: 'earlier_sessions+30m' },
		weekly: { legacyName: 'Weekly review (Fri 16:30)', name: 'Weekly review', schedule: 'week_end+30m' }
	};
	const selectedCloseDraft = $derived(selected?.schedule_kind === 'cron' && selected?.job_kind === 'report' &&
		closeDrafts[selected?.payload?.kind]);

	const SCHEDULE_HINTS = {
		interval: "'6h', '30m', '1d' — anchored to the previous run",
		cron: "'0 13 * * 1-5' — minute hour day month weekday, in the timezone",
		once: 'ISO-8601, e.g. 2026-10-21T07:00:00'
	};

	function toneFor(status) {
		if (status === 'ok') return 'gain';
		if (status === 'error') return 'loss';
		if (status === 'skipped') return 'warn';
		if (status === 'running') return 'info';
		return 'muted';
	}

	function when(iso) {
		if (!iso) return '—';
		try {
			return new Date(iso).toLocaleString();
		} catch {
			return iso;
		}
	}

	async function load() {
		error = '';
		try {
			const body = await api.jobs.list();
			jobs = body.jobs || [];
			stats = body.stats || null;
			recentRuns = body.recent_runs || [];
			if (!selectedId && jobs.length) selectedId = jobs[0].id;
			if (selectedId) await openRuns(selectedId);
		} catch (e) {
			error = e?.message || String(e);
		} finally {
			loading = false;
		}
	}

	async function openRuns(id) {
		selectedId = id;
		try {
			const body = await api.jobs.runs(id);
			runs = body.runs || [];
		} catch {
			runs = [];
		}
	}

	function buildPayload() {
		let payload = {};
		if (form.job_kind === 'report') {
			payload = { kind: form.report_kind };
			if (form.report_kind === 'stock') payload.symbol = form.symbol.trim().toUpperCase();
		} else if (form.job_kind === 'skill') payload = { prompt: form.prompt };
		else if (form.job_kind === 'command') payload = { command: form.command };
		else if (form.job_kind === 'plan') payload = { plan_id: form.plan_id };
		return {
			name: form.name || undefined,
			job_kind: form.job_kind,
			payload,
			schedule_kind: form.schedule_kind,
			schedule_expr: form.schedule_kind === 'market_close' ? `${form.close_days}+${form.close_delay}m` : form.schedule_expr,
			timezone: form.schedule_kind === 'market_close' ? 'America/New_York' : form.timezone,
			skills: form.skills
				.split(',')
				.map((s) => s.trim())
				.filter(Boolean),
			catch_up: form.catch_up
		};
	}

	async function create() {
		busy = 'create';
		try {
			const res = await api.jobs.create(buildPayload());
			if (res.ok === false) throw new Error(res.error || 'Could not create the job');
			toast.success(`Created ${res.job.name}`);
			creating = false;
			form.name = '';
			selectedId = res.job.id;
			await load();
		} catch (e) {
			toast.error(e?.message || 'Could not create the job');
		} finally {
			busy = '';
		}
	}

	async function act(job, action) {
		busy = job.id + action;
		try {
			const res =
				action === 'pause'
					? await api.jobs.pause(job.id)
					: action === 'resume'
						? await api.jobs.resume(job.id)
						: action === 'run'
							? await api.jobs.runNow(job.id)
							: await api.jobs.remove(job.id);
			if (res.ok === false) throw new Error(res.error || `${action} failed`);
			toast.success(
				action === 'run' ? 'Run started' : action === 'remove' ? 'Job deleted' : `Job ${action}d`
			);
			if (action === 'remove') selectedId = '';
			await load();
		} catch (e) {
			toast.error(e?.message || `${action} failed`);
		} finally {
			busy = '';
		}
	}

	async function useCloseSchedule(job, cadence) {
		busy = job.id + 'schedule';
		try {
			const result = await api.jobs.update(job.id, {
				name: job.name === cadence.legacyName ? cadence.name : job.name,
				schedule_kind: 'market_close',
				schedule_expr: cadence.schedule,
				timezone: 'America/New_York'
			});
			if (result.ok === false) throw new Error(result.error || 'Could not update schedule');
			toast.success('NYSE close schedule saved');
			await load();
		} catch (e) {
			toast.error(e?.message || 'Could not update schedule');
		} finally {
			busy = '';
		}
	}

	onMount(load);
</script>

<PageHeader
	title="Jobs"
	description="Scheduled work the desk runs on its own: briefs, skill tasks, DAG plans and zero-token plugin watchdogs."
>
	{#snippet actions()}
		<Button variant="outline" onclick={() => (creating = !creating)}>New job</Button>
		<Button variant="outline" onclick={load} disabled={loading}>Refresh</Button>
	{/snippet}
</PageHeader>

{#if creating}
	<SectionCard title="New job" description="Validated on save — a job that cannot run is refused, not stored." class="mb-4">
		<div class="grid gap-3">
			<div class="grid gap-3 sm:grid-cols-3">
				<div class="grid gap-1.5">
					<Label for="job-name">Name</Label>
					<Input id="job-name" bind:value={form.name} placeholder="Pre-market brief" />
				</div>
				<div class="grid gap-1.5">
					<Label for="job-kind">What runs</Label>
					<select
						id="job-kind"
						bind:value={form.job_kind}
						class="h-9 rounded-md border border-input bg-background px-3 text-sm"
					>
						<option value="report">A pre-built report</option>
						<option value="skill">A skill / prompt</option>
						<option value="plan">A DAG plan</option>
						<option value="command">A plugin command (no model)</option>
					</select>
				</div>
				<div class="grid gap-1.5">
					<Label for="sch-kind">Cadence</Label>
					<select
						id="sch-kind"
						bind:value={form.schedule_kind}
						class="h-9 rounded-md border border-input bg-background px-3 text-sm"
					>
						<option value="cron">Cron</option>
						<option value="market_close">After NYSE close</option>
						<option value="interval">Every N</option>
						<option value="once">Once</option>
					</select>
				</div>
			</div>

			{#if form.job_kind === 'report'}
				<div class="grid gap-1.5">
					<Label for="rep">Report</Label>
					<select
						id="rep"
						bind:value={form.report_kind}
						class="h-9 rounded-md border border-input bg-background px-3 text-sm"
					>
						<option value="morning">Morning brief</option>
						<option value="evening">Evening brief</option>
						<option value="weekly">Weekly recap</option>
						<option value="portfolio_review">Portfolio review</option>
						<option value="crypto">Crypto brief</option>
						<option value="desk">Desk run</option>
						<option value="stock">Stock research</option>
						<option value="economy">Economy report</option>
					</select>
					{#if form.report_kind === 'stock'}
						<Label for="rep-symbol">Ticker</Label>
						<Input
							id="rep-symbol"
							bind:value={form.symbol}
							placeholder="GOOGL"
							autocomplete="off"
							class="tnum uppercase"
						/>
					{/if}

				</div>
			{:else if form.job_kind === 'skill'}
				<div class="grid gap-1.5">
					<Label for="prompt">Task instruction</Label>
					<Input id="prompt" bind:value={form.prompt} placeholder="Triage yesterday's failed brief" />
				</div>
			{:else if form.job_kind === 'command'}
				<div class="grid gap-1.5">
					<Label for="cmd">Plugin command</Label>
					<Input id="cmd" bind:value={form.command} placeholder="risk_guard.check" />
				</div>
			{:else}
				<div class="grid gap-1.5">
					<Label for="plan">DAG plan id</Label>
					<Input id="plan" bind:value={form.plan_id} placeholder="dag_…" />
				</div>
			{/if}

			<div class="grid gap-3 sm:grid-cols-2">
				{#if form.schedule_kind === 'market_close'}
				<div class="grid gap-1.5">
					<Label for="close-days">Trading sessions</Label>
					<select id="close-days" bind:value={form.close_days} class="h-9 rounded-md border border-input bg-background px-3 text-sm">
						<option value="session">Every NYSE trading session</option>
						<option value="earlier_sessions">Week's earlier trading sessions</option>
						<option value="week_end">Week's last trading session</option>
					</select>
				</div>
				<div class="grid gap-1.5">
					<Label for="close-delay">Minutes after the NYSE close</Label>
					<Input id="close-delay" type="number" min={1} max={180} step={1} bind:value={form.close_delay} />
				</div>
				{:else}
				<div class="grid gap-1.5">
					<Label for="expr">Schedule</Label>
					<Input id="expr" bind:value={form.schedule_expr} />
					<p class="text-xs text-muted-foreground">{SCHEDULE_HINTS[form.schedule_kind]}</p>
				</div>
				<div class="grid gap-1.5">
					<Label for="tz">Timezone (cron only)</Label>
					<Input id="tz" bind:value={form.timezone} placeholder="America/New_York" />
				</div>
				{/if}
			</div>

			<div class="grid gap-1.5">
				<Label for="skills">Skills to activate (comma separated)</Label>
				<Input id="skills" bind:value={form.skills} placeholder="triage-morning-brief" />
			</div>

			<label class="flex items-center gap-2 text-sm">
				<input type="checkbox" bind:checked={form.catch_up} class="size-4" />
				Run once immediately if a window was missed while the backend was down
			</label>

			<div class="flex items-center gap-2">
				<Button onclick={create} disabled={busy === 'create'}>
					{busy === 'create' ? 'Creating…' : 'Create job'}
				</Button>
				<Button variant="ghost" onclick={() => (creating = false)}>Cancel</Button>
			</div>
		</div>
	</SectionCard>
{/if}

{#if loading}
	<AsyncState loading={true} error="" emptyWhen={false}><div class="h-40"></div></AsyncState>
{:else if error}
	<AsyncState loading={false} {error} emptyWhen={false} retry={load}><div></div></AsyncState>
{:else}
	{#if stats}
		<div class="mb-4 grid gap-3 sm:grid-cols-4">
			<SectionCard title="Jobs"><p class="text-2xl font-semibold">{stats.jobs}</p></SectionCard>
			<SectionCard title="Enabled"><p class="text-2xl font-semibold">{stats.enabled}</p></SectionCard>
			<SectionCard title="Runs"><p class="text-2xl font-semibold">{stats.runs}</p></SectionCard>
			<SectionCard title="Failed runs">
				<p class={cn('text-2xl font-semibold', stats.failed_runs > 0 && 'text-loss')}>
					{stats.failed_runs}
				</p>
			</SectionCard>
		</div>
	{/if}

	<div class="grid gap-4 lg:grid-cols-[minmax(0,26rem)_minmax(0,1fr)]">
		<SectionCard title="Scheduled" flush>
			{#if jobs.length === 0}
				<div class="p-4">
					<EmptyState
						title="No jobs yet"
						description="Schedule a brief, a skill task or a watchdog. The chat can do this too — ask it to run something weekdays at 7am."
					/>
				</div>
			{:else}
				<ul class="divide-y divide-border">
					{#each jobs as job (job.id)}
						<li>
							<button
								type="button"
								onclick={() => openRuns(job.id)}
								class={cn(
									'w-full px-3 py-2.5 text-left transition-colors hover:bg-muted/60',
									selectedId === job.id && 'bg-muted/70'
								)}
							>
								<div class="flex items-center justify-between gap-2">
									<span class="truncate text-sm font-medium">{job.name}</span>
									<StatusBadge tone={job.enabled ? toneFor(job.last_status) : 'muted'}>
										{job.enabled ? job.last_status || 'never run' : 'paused'}
									</StatusBadge>
								</div>
								<p class="mt-0.5 text-xs text-muted-foreground">
									{job.schedule_label} · next {when(job.next_run_iso)}
								</p>
								<div class="mt-1.5 flex flex-wrap items-center gap-1.5">
									<Badge variant="outline">{job.job_kind}</Badge>
									{#if job.error_streak > 0}
										<Badge variant="outline" class="text-loss">{job.error_streak} errors</Badge>
									{/if}
									{#each (job.skills || []).slice(0, 2) as skill (skill)}
										<Badge variant="outline">{skill}</Badge>
									{/each}
								</div>
							</button>
						</li>
					{/each}
				</ul>
			{/if}
		</SectionCard>

		{#if !selected}
			<SectionCard title="Select a job">
				<EmptyState title="Nothing selected" description="Pick a job to see its runs and controls." />
			</SectionCard>
		{:else}
			<SectionCard title={selected.name} description={selected.schedule_label}>
				{#snippet actions()}
					<div class="flex flex-wrap items-center gap-1.5">
						<Button size="sm" variant="outline" onclick={() => act(selected, 'run')} disabled={busy === selected.id + 'run'}>
							Run now
						</Button>
						{#if selected.enabled}
							<Button size="sm" variant="outline" onclick={() => act(selected, 'pause')}>Pause</Button>
						{:else}
							<Button size="sm" variant="outline" onclick={() => act(selected, 'resume')}>Resume</Button>
						{/if}
						<Button size="sm" variant="ghost" onclick={() => act(selected, 'remove')}>Delete</Button>
					</div>
				{/snippet}

				<dl class="grid gap-2 text-sm sm:grid-cols-2">
					<div><dt class="text-xs text-muted-foreground">Next run</dt><dd>{when(selected.next_run_iso)}</dd></div>
					<div><dt class="text-xs text-muted-foreground">Last run</dt><dd>{when(selected.last_run_iso)}</dd></div>
					<div><dt class="text-xs text-muted-foreground">What runs</dt><dd>{selected.job_kind}</dd></div>
					<div><dt class="text-xs text-muted-foreground">Timezone</dt><dd>{selected.timezone || 'host'}</dd></div>
					{#if selected.last_error}
						<div class="sm:col-span-2">
							<dt class="text-xs text-muted-foreground">Last error</dt>
							<dd class="text-loss">{selected.last_error}</dd>
						</div>
					{/if}
				</dl>
				{#if selectedCloseDraft}
					<div class="mt-4 flex flex-wrap items-center gap-2">
						<Button size="sm" variant="outline" disabled={busy === selected.id + 'schedule'}
							onclick={() => useCloseSchedule(selected, selectedCloseDraft)}>Use NYSE close schedule</Button>
						<span class="text-xs text-muted-foreground">30 minutes after close on {selected.payload.kind === 'weekly' ? "the week's last session" : "the week's earlier sessions"}</span>
					</div>
				{/if}

				<div class="mt-4">
					<p class="mb-1.5 text-sm font-medium">Runs</p>
					{#if runs.length === 0}
						<p class="text-sm text-muted-foreground">No runs yet.</p>
					{:else}
						<ul class="divide-y divide-border text-sm">
							{#each runs as run (run.id)}
								<li class="flex items-start justify-between gap-3 py-2">
									<div class="min-w-0">
										<div class="flex items-center gap-2">
											<StatusBadge tone={toneFor(run.status)}>{run.status}</StatusBadge>
											<span class="text-xs text-muted-foreground">{when(run.ended_at ? new Date(run.ended_at * 1000).toISOString() : null)}</span>
											<span class="text-xs text-muted-foreground">{run.duration_s}s</span>
										</div>
										{#if run.error}
											<p class="mt-0.5 truncate text-xs text-loss" title={run.error}>{run.error}</p>
										{:else if run.note}
											<p class="mt-0.5 text-xs text-muted-foreground">{run.note}</p>
										{/if}
									</div>
									{#if run.session_id}
										<a class="shrink-0 text-xs underline" href={`/research?session=${run.session_id}`}>
											session
										</a>
									{/if}
								</li>
							{/each}
						</ul>
					{/if}
				</div>
			</SectionCard>
		{/if}
	</div>

	{#if recentRuns.length}
		<SectionCard title="Recent activity" class="mt-4" flush>
			<ul class="divide-y divide-border">
				{#each recentRuns.slice(0, 15) as run (run.id)}
					<li class="flex items-center justify-between gap-3 px-3 py-2 text-sm">
						<span class="flex items-center gap-2">
							<StatusBadge tone={toneFor(run.status)}>{run.status}</StatusBadge>
							<span class="font-mono text-xs">{run.job_id}</span>
						</span>
						<span class="truncate text-xs text-muted-foreground">{run.error || run.note || ''}</span>
					</li>
				{/each}
			</ul>
		</SectionCard>
	{/if}
{/if}
