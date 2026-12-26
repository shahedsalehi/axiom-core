<script>
	/**
	 * Plan detail — one saved research plan: its trade ideas, the evidence behind
	 * them, the critic pass, and the "would it have worked" simulator.
	 *
	 * Same api.plans / api.agent calls, the same linked-session fallback for
	 * lint/critique, and the same stored evaluations. Restructured as a detail
	 * page: Breadcrumb (Plans → this plan) → PageHeader with the plan title and an
	 * identity strip of StatusBadges → StatCard grids for the headline numbers →
	 * SectionCards per block, with the trade ideas / simulator in shadcn Tables.
	 */
	import { onMount } from 'svelte';
	import { toast } from 'svelte-sonner';
	import { page } from '$app/state';
	import { api } from '$lib/api';
	import { fmtMoney, fmtNum, fmtPct } from '$lib/format';
	import ReportReader from '$lib/components/app/report-reader.svelte';
	import { reportText } from '$lib/report-text.js';
	import { readingStats } from '$lib/markdown.js';
	// `reportText()` unwraps the JSON envelope some stored reports are wrapped in
	// (and tolerates the raw-newline, truncated ones) — see $lib/report-text.js
	// for the measured shape.

	import TradeTicket from '$lib/components/TradeTicket.svelte';
	import EvidenceTrail from '$lib/components/EvidenceTrail.svelte';
	import EvidenceCard from '$lib/components/EvidenceCard.svelte';
	import TeachSheet from '$lib/components/TeachSheet.svelte';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { cn } from '$lib/utils.js';
	import ArrowUpIcon from '@lucide/svelte/icons/arrow-up';
	import CopyIcon from '@lucide/svelte/icons/copy';
	import DownloadIcon from '@lucide/svelte/icons/download';
	import {
		Breadcrumb,
		BreadcrumbItem,
		BreadcrumbLink,
		BreadcrumbList,
		BreadcrumbPage,
		BreadcrumbSeparator
	} from '$lib/components/ui/breadcrumb/index.js';
	import {
		Table,
		TableBody,
		TableCell,
		TableHead,
		TableHeader,
		TableRow
	} from '$lib/components/ui/table/index.js';

	let plan = $state(null);
	let error = $state('');
	let loaded = $state(false);
	let validation = $state(null);
	let validating = $state(false);
	let evidence = $state(null);
	// Report parity with the Research page: lint (evidence check) + critique
	// (risk/caveats) live on the linked research session. New plans also carry
	// them directly, so prefer plan.* and fall back to the fetched session.
	let sessionDetail = $state(null);

	function linkedSessionId(p) {
		return (p.research_ids && p.research_ids[0]) || p.session_id || '';
	}

	function sessionHref(p) {
		const sid = linkedSessionId(p);
		return sid ? `/research?session=${sid}` : '';
	}

	function evidenceBadge(lint) {
		if (!lint || lint.grounded_share == null) return 'not checked';
		if (lint.metric_ungrounded_count) return 'needs review';
		if (lint.grounded_share >= 0.95) return 'grounded';
		return 'mostly grounded';
	}

	/** Evidence check state → StatusBadge tone. */
	function lintTone(lint) {
		if (!lint || lint.grounded_share == null) return 'muted';
		if (lint.metric_ungrounded_count) return 'loss';
		if (lint.grounded_share >= 0.95) return 'gain';
		return 'warn';
	}

	// Report-parity getters: new plans carry lint/critique directly; older ones
	// only have them on the linked research session.
	function reportLint() {
		if (!plan) return null;
		return plan.lint || (sessionDetail && sessionDetail.lint) || null;
	}

	function reportCritique() {
		if (!plan) return null;
		return plan.critique || (sessionDetail && sessionDetail.critique) || null;
	}

	// hypothetical execution ("if we'd entered at open, what happened at close")
	let simulateDate = $state(today());
	let simulation = $state(null);
	let simulating = $state(false);

	function today() {
		return new Date().toISOString().slice(0, 10);
	}

	function fmtDt(ts) {
		if (!ts) return '—';
		const d = new Date(ts * 1000);
		const pad = (n) => String(n).padStart(2, '0');
		return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
	}

	function fmtDur(sec) {
		if (sec == null || sec < 0) return '—';
		const s = Math.round(sec);
		if (s < 60) return `${s}s`;
		if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
		return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
	}

	async function runSimulate() {
		simulating = true;
		error = '';
		try {
			simulation = await api.plans.simulate(plan.id, simulateDate);
			plan = await api.plans.get(plan.id); // refresh stored evaluations
		} catch (e) {
			error = e.message;
		} finally {
			simulating = false;
		}
	}

	async function runValidate() {
		validating = true;
		error = '';
		try {
			validation = await api.plans.validate(plan.id);
		} catch (e) {
			error = e.message;
		} finally {
			validating = false;
		}
	}

	/** Live-validation status → StatusBadge tone (the documented vocabulary). */
	function statusTone(st) {
		return (
			{
				OK: 'gain',
				'NEAR STOP': 'warn',
				STOPPED: 'loss',
				'NEAR TARGET': 'info',
				'NO QUOTE': 'muted'
			}[st] || 'muted'
		);
	}

	/** Idea risk score (0-10) → tone. */
	function riskTone(v) {
		if (v == null) return 'muted';
		if (v < 4.5) return 'gain';
		if (v < 7) return 'warn';
		return 'loss';
	}

	function pct2(v) {
		return v == null ? '—' : `${fmtNum(v, 2)}%`;
	}

	let teachOpen = $state(false);
	let teachInfo = $state('');
	async function handleTeach(payload) {
		try {
			const r = await api.agent.teach(payload);
			teachInfo = `Saved as teach #${r.id}`;
			toast.success(teachInfo);
		} catch (e) {
			toast.error(e.message || 'Could not save the teach note.');
		}
	}

	// Evidence coverage, from either the fetched trail or the plan record.
	const coverage = $derived(evidence?.coverage || plan?.evidence_coverage || null);
	const trails = $derived(evidence?.trails || plan?.evidence_trails || []);
	const missing = $derived(coverage?.missing || []);
	const ideas = $derived(plan?.trade_plan || []);

	const reportMd = $derived(reportText(plan?.report || plan?.market_report) || '');
	const reportStats = $derived(readingStats(reportMd));

	async function copyReportMarkdown() {
		try {
			await navigator.clipboard.writeText(reportMd);
			toast.success('Report markdown copied.');
		} catch {
			toast.error('Copy failed — use Download .md instead.');
		}
	}

	function downloadReportMarkdown() {
		const slug =
			(plan?.title || 'plan-report')
				.replace(/[^\w\- ]+/g, '')
				.trim()
				.replace(/\s+/g, '-')
				.toLowerCase() || 'plan-report';
		const url = URL.createObjectURL(
			new Blob([reportMd + '\n'], { type: 'text/markdown;charset=utf-8' })
		);
		const a = document.createElement('a');
		a.href = url;
		a.download = `${slug}.md`;
		document.body.appendChild(a);
		a.click();
		a.remove();
		URL.revokeObjectURL(url);
	}

	async function downloadResearchExport() {
		try {
			const research = await api.plans.researchExport(plan.id);
			const url = URL.createObjectURL(new Blob([JSON.stringify(research, null, 2)], { type: 'application/json' }));
			const link = document.createElement('a');
			link.href = url;
			link.download = `axiom-research-${plan.id}.json`;
			link.click();
			URL.revokeObjectURL(url);
		} catch (error) {
			toast.error(error?.message || 'Could not export research');
		}
	}

	// Back-to-top, for a report long enough to lose your place in: a fixed button
	// that only exists once the reader is well past the top. One passive listener,
	// no animation.
	let showBackToTop = $state(false);
	$effect(() => {
		const onScroll = () => (showBackToTop = window.scrollY > 600);
		onScroll();
		window.addEventListener('scroll', onScroll, { passive: true });
		return () => window.removeEventListener('scroll', onScroll);
	});

	function backToTop() {
		window.scrollTo(0, 0);
	}

	onMount(async () => {
		try {
			const { pid } = page.params;
			const [p, ev] = await Promise.all([api.plans.get(pid), api.plans.evidence(pid).catch(() => null)]);
			plan = p;
			evidence = ev;
			// Pull the linked research session for lint/critique parity (old plans
			// don't carry them on the plan record itself).
			const sid = linkedSessionId(p);
			if (sid) {
				try {
					sessionDetail = await api.agent.get(sid);
				} catch {
					sessionDetail = null; // session may have been deleted — degrade silently
				}
			}
		} catch (e) {
			error = e.message;
		} finally {
			loaded = true;
		}
	});
</script>

<svelte:head><title>{plan ? `${plan.title} — Axiom` : 'Plan — Axiom'}</title></svelte:head>

<Breadcrumb class="mb-4">
	<BreadcrumbList>
		<BreadcrumbItem>
			<BreadcrumbLink href="/plans">Plans</BreadcrumbLink>
		</BreadcrumbItem>
		<BreadcrumbSeparator />
		<BreadcrumbItem>
			<BreadcrumbPage class="tnum font-mono text-xs">{plan ? plan.id : ''}</BreadcrumbPage>
		</BreadcrumbItem>
	</BreadcrumbList>
</Breadcrumb>

<PageHeader title={plan ? plan.title : 'Plan'} description={plan ? `${plan.date}${plan.symbol ? ` · ${plan.symbol}` : ''}` : ''}>
	{#snippet actions()}
		{#if plan}
			<Button variant="secondary" size="sm" onclick={() => (teachOpen = true)}>Teach this plan</Button>
			{#each plan.research_ids || (plan.session_id ? [plan.session_id] : []) as sid (sid)}
				<Button variant="ghost" size="sm" href={`/research?session=${sid}`}>Research {sid.slice(0, 12)} →</Button>
			{/each}
		{/if}
	{/snippet}

	{#if plan}
		<div class="flex flex-wrap items-center gap-2">
			<StatusBadge tone="muted" class="tnum font-mono" title="Plan ID — cite this when referencing the plan">
				{plan.id}
			</StatusBadge>
			<StatusBadge tone={plan.kind === 'morning' ? 'info' : 'muted'}>{plan.kind || 'manual'}</StatusBadge>
			{#if plan.run_started_at}
				<StatusBadge tone="muted">run started {fmtDt(plan.run_started_at)}</StatusBadge>
			{/if}
			{#if plan.run_finished_at}
				<StatusBadge tone="muted">published {fmtDt(plan.run_finished_at)}</StatusBadge>
			{/if}
			{#if plan.run_started_at && plan.run_finished_at}
				<StatusBadge tone="muted">duration {fmtDur(plan.run_finished_at - plan.run_started_at)}</StatusBadge>
			{/if}
			{#if coverage}
				<StatusBadge tone={coverage.check === 'pass' ? 'gain' : 'warn'}>
					evidence {coverage.check} · {Math.round((coverage.coverage_pct ?? 0) * 100)}%
				</StatusBadge>
			{/if}
			{#if reportLint()}
				<StatusBadge tone={lintTone(reportLint())}>{evidenceBadge(reportLint())}</StatusBadge>
			{/if}
		</div>
	{/if}
</PageHeader>

<TeachSheet open={teachOpen} planId={plan?.id} presetSymbols={plan?.symbol ? [plan.symbol] : []} onSubmit={handleTeach} onClose={() => (teachOpen = false)} />

<div class="space-y-6">
	<AsyncState
		loading={!loaded}
		error={error}
		isEmpty={loaded && !error && !plan}
		rows={5}
		emptyTitle="Plan not found"
		emptyDescription="This plan was removed, or the link is stale."
	>
		{#snippet empty()}
			<EmptyState title="Plan not found or removed" description="This plan was removed, or the link is stale. Open Plans to see what is still saved." />
		{/snippet}

		{#if plan}
			<!-- Headline numbers -->
			<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
				<StatCard label="Saved proposals" value={fmtNum(ideas.length, 0)} sub={`${plan.n_for_order_review} for order review`} />
				<StatCard
					label="Ideas trailed"
					value="{coverage?.trailed?.length ?? 0}/{ideas.length}"
					sub="evidence coverage"
				/>
				<StatCard
					label="Grounded metrics"
					value={reportLint() ? fmtPct(reportLint().grounded_share) : '—'}
					sub={reportLint() ? `${reportLint().metric_ungrounded_count ?? 0} ungrounded` : 'not checked'}
					tone={lintTone(reportLint()) === 'gain' ? 'neutral' : lintTone(reportLint()) === 'loss' ? 'loss' : 'warn'}
				/>
				<StatCard
					label="Latest eval"
					value={plan.latest_evaluation ? plan.latest_evaluation.plan_would_have : '—'}
					sub={plan.latest_evaluation ? pct2(plan.latest_evaluation.plan_avg_return_pct) : 'not evaluated'}
					tone={
						plan.latest_evaluation?.plan_would_have === 'profit'
							? 'gain'
							: plan.latest_evaluation?.plan_would_have === 'loss'
								? 'loss'
								: 'neutral'
					}
				/>
			</div>

			{#if !ideas.length}
				<div class="rounded-lg border border-warn/40 bg-warn/10 px-3 py-2 text-xs text-warn">
					This run produced <b>no trade ideas</b> — a recorded no-trade result. The full report is below.
				</div>
			{:else if plan.n_for_order_review === 0}
				<div class="rounded-lg border border-warn/40 bg-warn/10 px-3 py-2 text-xs text-warn">
					This plan has no proposals for order review. The saved decisions and risk verdicts are below.
				</div>
			{/if}

			{#if teachInfo}
				<p class="text-xs text-muted-foreground">{teachInfo}</p>
			{/if}

			<!-- Adversarial debate -->
			{#if sessionDetail?.debate?.stance}
				<SectionCard title="Adversarial debate">
					{#snippet actions()}
						<div class="flex flex-wrap items-center gap-2">
							<StatusBadge tone={sessionDetail.debate.stance === 'bullish' ? 'gain' : sessionDetail.debate.stance === 'bearish' ? 'loss' : 'muted'}>
								stance: {sessionDetail.debate.stance}
							</StatusBadge>
							{#if sessionDetail.debate.confidence_delta != null}
								<StatusBadge tone="muted">
									tilt {sessionDetail.debate.confidence_delta > 0 ? '+' : ''}{sessionDetail.debate.confidence_delta}
								</StatusBadge>
							{/if}
							{#if sessionDetail.debate.rounds}
								<StatusBadge tone="muted">{sessionDetail.debate.rounds} rounds</StatusBadge>
							{/if}
						</div>
					{/snippet}
					<div class="space-y-2 text-xs leading-relaxed">
						{#if sessionDetail.debate.strongest_bull}
							<p class="text-muted-foreground"><b class="text-gain">Bull:</b> {sessionDetail.debate.strongest_bull}</p>
						{/if}
						{#if sessionDetail.debate.strongest_bear}
							<p class="text-muted-foreground"><b class="text-loss">Bear:</b> {sessionDetail.debate.strongest_bear}</p>
						{/if}
						{#if sessionDetail.debate.synthesis}
							<p>{sessionDetail.debate.synthesis}</p>
						{/if}
					</div>
				</SectionCard>
			{/if}

			<!-- Evidence -->
			{#if ideas.length}
				{#if coverage?.check === 'warn'}
					<div class="rounded-lg border border-warn/40 bg-warn/10 px-3 py-2 text-xs text-warn">
						Evidence check (auto): no evidence trail for {missing.join(', ')}
					</div>
				{/if}

				{#if trails.length || coverage}
					<SectionCard title="Evidence per idea" description="Auto-checked against the session's tool steps.">
						{#snippet actions()}
							<div class="flex flex-wrap items-center gap-2">
								<StatusBadge tone="muted">{coverage?.trailed?.length ?? 0}/{ideas.length} trailed</StatusBadge>
								<StatusBadge tone={coverage?.check === 'pass' ? 'gain' : 'warn'}>
									{coverage?.check || '—'} · {Math.round((coverage?.coverage_pct ?? 0) * 100)}%
								</StatusBadge>
							</div>
						{/snippet}
						<div class="space-y-2">
							{#each trails as tr (tr.ticker)}
								<EvidenceCard trail={tr} />
							{/each}
							{#each missing as sym (sym)}
								<EvidenceCard trail={null} ticker={sym} />
							{/each}
						</div>
					</SectionCard>
				{/if}

				<!-- Trade ideas -->
				<SectionCard title="Trade ideas ({ideas.length})" description="Sizing, risk verdict and the ticket for each idea.">
					{#snippet actions()}
						<div class="flex flex-wrap items-center gap-2">
							<Button variant="secondary" size="sm" onclick={runValidate} disabled={validating}>
								{validating ? 'Checking…' : 'Revalidate vs live prices'}
							</Button>
							{#if validation?.summary}
								<StatusBadge tone="gain">OK {validation.summary.ok}</StatusBadge>
								{#if validation.summary.near_stop}
									<StatusBadge tone="warn">near stop {validation.summary.near_stop}</StatusBadge>
								{/if}
								{#if validation.summary.stopped}
									<StatusBadge tone="loss">stopped {validation.summary.stopped}</StatusBadge>
								{/if}
								{#if validation.summary.near_target}
									<StatusBadge tone="info">near target {validation.summary.near_target}</StatusBadge>
								{/if}
							{/if}
						</div>
					{/snippet}

					{#if validation}
						<div class="mb-5">
							<h3 class="mb-2 text-xs font-semibold uppercase tracking-wider text-muted-foreground">
								Plan status — as of {validation.as_of}
							</h3>
							<div class="overflow-x-auto rounded-lg border">
								<Table>
									<TableHeader>
										<TableRow>
											<TableHead>Symbol</TableHead>
											<TableHead>Status</TableHead>
											<TableHead class="text-right">Last</TableHead>
											<TableHead class="text-right">Chg</TableHead>
											<TableHead class="text-right">to entry</TableHead>
											<TableHead class="text-right">to stop</TableHead>
											<TableHead class="text-right">to target</TableHead>
											<TableHead>20d EMA</TableHead>
											<TableHead class="text-right">EMA20</TableHead>
										</TableRow>
									</TableHeader>
									<TableBody>
										{#each validation.ideas as v (v.symbol)}
											<TableRow>
												<TableCell class="font-mono font-semibold">{v.symbol}</TableCell>
												<TableCell>
													<StatusBadge tone={statusTone(v.status)} title={v.note || undefined}>
														{v.status}
													</StatusBadge>
												</TableCell>
												<TableCell class="tnum text-right">
													{v.current_price ?? '—'}
													{#if v.underlying_price != null}
														<div class="text-[10px] font-normal text-muted-foreground">
															und. {v.underlying_price}
														</div>
													{/if}
												</TableCell>
												<TableCell class={cn('tnum text-right', (v.change_pct ?? 0) >= 0 ? 'text-gain' : 'text-loss')}>
													{v.change_pct != null ? `${(v.change_pct * 100).toFixed(2)}%` : '—'}
												</TableCell>
												<TableCell class="tnum text-right">
													{v.dist_from_entry != null ? `${(v.dist_from_entry * 100).toFixed(1)}%` : '—'}
												</TableCell>
												<TableCell class="tnum text-right">
													{v.dist_from_stop != null ? `${(v.dist_from_stop * 100).toFixed(1)}%` : '—'}
												</TableCell>
												<TableCell class="tnum text-right">
													{v.dist_from_target != null ? `${(v.dist_from_target * 100).toFixed(1)}%` : '—'}
												</TableCell>
												<TableCell>
													{#if v.trend_20ema}
														<StatusBadge tone={String(v.trend_20ema).toLowerCase().includes('above') ? 'gain' : 'loss'}>
															{v.trend_20ema}
														</StatusBadge>
													{:else}
														<span class="text-muted-foreground">—</span>
													{/if}
												</TableCell>
												<TableCell class="tnum text-right">{v.ema20 ?? '—'}</TableCell>
											</TableRow>
										{/each}
									</TableBody>
								</Table>
							</div>
						</div>
					{/if}

					<div class="space-y-3">
						{#each ideas as t, i (i)}
							<div class="rounded-lg border bg-muted/20 p-3">
								<div class="mb-1.5 flex flex-wrap items-center gap-2">
									<StatusBadge tone="info" class="font-mono" title="Idea ID — cited by the evidence trail">
										{t.idea_id || `I-${plan.id.slice(0, 8)}-${i + 1}`}
									</StatusBadge>
									{#if (t.evidence || []).length}
										<StatusBadge tone="muted">{t.evidence.length} evidence</StatusBadge>
										{#each t.evidence as l (l.step_id + '|' + (l.source_url || ''))}
											{#if l.source_url}
												<Button variant="ghost" size="xs" href={l.source_url} target="_blank" rel="noopener">
													{l.tool || 'source'} ↗
												</Button>
											{:else if sessionHref(plan)}
												<Button variant="ghost" size="xs" href={sessionHref(plan)}>
													{l.tool || 'step'} {l.step_id}
												</Button>
											{:else}
												<StatusBadge tone="muted">{l.tool || 'step'} {l.step_id}</StatusBadge>
											{/if}
										{/each}
									{/if}
									{#if t.risk_score != null}
										<StatusBadge tone={riskTone(t.risk_score)}>risk {t.risk_score}</StatusBadge>
									{/if}
									{#if t.sizing}
										<StatusBadge tone={t.sizing === 'skip' ? 'loss' : 'muted'}>size: {t.sizing}</StatusBadge>
									{/if}
								</div>
								{#if t.risk_verdict}
									<p class="mb-1.5 text-xs leading-relaxed text-muted-foreground">{t.risk_verdict}</p>
								{/if}
								<TradeTicket {t} />
							</div>
						{/each}
					</div>
				</SectionCard>

				<!-- Evidence trail -->
				{#if evidence && (evidence.steps.length || evidence.ideas.length)}
					<SectionCard
						title="Evidence trail"
						description="The tool steps behind this plan's ideas, with stable IDs and sources — click a step to expand its result."
					>
						{#snippet actions()}
							<StatusBadge tone="muted">{evidence.n_steps} steps</StatusBadge>
						{/snippet}
						<EvidenceTrail evidence={evidence} sessionHref={sessionHref(plan)} />
					</SectionCard>
				{/if}
			{/if}

			<!-- Evidence check (claim linter) -->
			{#if reportLint()}
				<SectionCard title="Evidence check">
					{#snippet actions()}
						<StatusBadge tone={lintTone(reportLint())}>{evidenceBadge(reportLint())}</StatusBadge>
					{/snippet}
					{#if reportLint().note}
						<p class="mb-3 text-xs text-muted-foreground">{reportLint().note}</p>
					{/if}
					<div class="grid gap-4 sm:grid-cols-3">
						<StatCard label="Metrics cited" value={reportLint().n_metrics ?? '—'} />
						<StatCard
							label="Grounded in steps"
							value={fmtPct(reportLint().grounded_share)}
							tone={lintTone(reportLint()) === 'gain' ? 'gain' : lintTone(reportLint()) === 'loss' ? 'loss' : 'warn'}
						/>
						<StatCard
							label="Ungrounded"
							value={reportLint().metric_ungrounded_count ?? 0}
							tone={reportLint().metric_ungrounded_count ? 'loss' : 'gain'}
						/>
					</div>
					{#if (reportLint().ungrounded || []).length}
						<p class="mt-3 rounded-lg border border-destructive/30 bg-destructive/10 px-3 py-2 text-xs text-destructive">
							<b>Not traceable to a tool step:</b> {reportLint().ungrounded.map((u) => (u && typeof u === 'object' ? (u.number ?? u.text ?? JSON.stringify(u)) : String(u))).join(', ')}
						</p>
					{/if}
				</SectionCard>
			{/if}

			<!-- Risk & caveats -->
			{#if reportCritique()}
				<SectionCard title="Risk &amp; caveats">
					{#snippet actions()}
						<StatusBadge tone="muted">
							{(reportCritique().risks || []).length + (reportCritique().caveats || []).length} notes
						</StatusBadge>
					{/snippet}
					{#if (reportCritique().strengths || []).length}
						<div class="mb-3 rounded-lg border border-gain/30 bg-gain/10 p-3">
							<b class="text-xs text-gain">Strengths</b>
							<ul class="mt-1 list-disc pl-5 text-xs leading-relaxed text-muted-foreground">
								{#each reportCritique().strengths as s (s)}<li>{s}</li>{/each}
							</ul>
						</div>
					{/if}
					<div class="grid gap-4 sm:grid-cols-2">
						{#if (reportCritique().risks || []).length}
							<div>
								<h5 class="mb-1.5 text-xs font-semibold text-loss">Risks</h5>
								<ul class="list-disc pl-5 text-xs leading-relaxed text-muted-foreground">
									{#each reportCritique().risks as r, i (r + '|' + i)}<li>{r}</li>{/each}
								</ul>
							</div>
						{/if}
						{#if (reportCritique().caveats || []).length}
							<div>
								<h5 class="mb-1.5 text-xs font-semibold text-warn">Caveats</h5>
								<ul class="list-disc pl-5 text-xs leading-relaxed text-muted-foreground">
									{#each reportCritique().caveats as c, i (c + '|' + i)}<li>{c}</li>{/each}
								</ul>
							</div>
						{/if}
					</div>
					{#if (reportCritique().unsupported_claims || []).length}
						<div class="mt-3 rounded-lg border border-loss/30 bg-loss/10 p-3">
							<b class="text-xs text-loss">Unsupported claims</b>
							<ul class="mt-1 list-disc pl-5 text-xs leading-relaxed text-muted-foreground">
								{#each reportCritique().unsupported_claims as u, i (u + '|' + i)}<li>{u}</li>{/each}
							</ul>
						</div>
					{/if}
					{#if (reportCritique().data_gaps || []).length}
						<div class="mt-3 rounded-lg border border-warn/30 bg-warn/10 p-3">
							<b class="text-xs text-warn">Data gaps</b>
							<ul class="mt-1 list-disc pl-5 text-xs leading-relaxed text-muted-foreground">
								{#each reportCritique().data_gaps as g, i (g + '|' + i)}<li>{g}</li>{/each}
							</ul>
						</div>
					{/if}
					{#if !(reportCritique().risks || []).length && !(reportCritique().caveats || []).length && !(reportCritique().unsupported_claims || []).length && !(reportCritique().data_gaps || []).length}
						<p class="text-xs text-gain">No risks or caveats were recorded.</p>
					{/if}
				</SectionCard>
			{/if}

			<!-- Simulator + evaluation history -->
			<SectionCard
				title="Would the plan have worked?"
				description="Hypothetical execution: enter at the date's open, exit at the close."
			>
				{#snippet actions()}
					<div class="flex flex-wrap items-end gap-2">
						<div class="flex flex-col gap-1.5">
							<Label for="plan-sim-date" class="text-xs text-muted-foreground">Simulate date</Label>
							<Input id="plan-sim-date" type="date" bind:value={simulateDate} max={today()} class="w-[160px]" />
						</div>
						<Button size="sm" onclick={runSimulate} disabled={simulating || !ideas.length}>
							{simulating ? 'Simulating…' : 'Simulate open → close'}
						</Button>
					</div>
				{/snippet}

				<p class="mb-3 text-[11px] text-muted-foreground">
					Answers: "if I had entered at that day's open, would I have made money by the close?" Results are
					saved to the plan for lookback.
				</p>

				{#if simulation}
					<div class="grid gap-4 sm:grid-cols-3">
						<StatCard
							label="Plan avg return"
							value="{simulation.plan_avg_return_pct}%"
							sub="{simulation.date} ({simulation.method})"
							tone={simulation.plan_avg_return_pct >= 0 ? 'gain' : 'loss'}
						/>
						<StatCard
							label="SPY same day"
							value="{simulation.spy_return_pct}%"
							sub="plan {simulation.plan_would_have}"
							tone={(simulation.spy_return_pct ?? 0) >= 0 ? 'gain' : 'loss'}
						/>
						<StatCard
							label="Edge vs SPY"
							value="{(simulation.plan_avg_return_pct - (simulation.spy_return_pct ?? 0)).toFixed(2)}%"
							sub="plan − SPY"
							tone={simulation.plan_avg_return_pct - (simulation.spy_return_pct ?? 0) >= 0 ? 'gain' : 'loss'}
						/>
					</div>

					<div class="mt-4 overflow-x-auto rounded-lg border">
						<Table>
							<TableHeader>
								<TableRow>
									<TableHead>Symbol</TableHead>
									<TableHead>Side</TableHead>
									<TableHead class="text-right">Open</TableHead>
									<TableHead class="text-right">Close</TableHead>
									<TableHead class="text-right">Return</TableHead>
									<TableHead>Stop</TableHead>
									<TableHead>Target</TableHead>
								</TableRow>
							</TableHeader>
							<TableBody>
								{#each simulation.ideas as v (v.symbol)}
									<TableRow>
										<TableCell class="font-mono font-semibold">{v.symbol}</TableCell>
										<TableCell>{v.side}</TableCell>
										<TableCell class="tnum text-right">{v.open ?? '—'}</TableCell>
										<TableCell class="tnum text-right">{v.close ?? '—'}</TableCell>
										<TableCell class={cn('tnum text-right', v.return_pct >= 0 ? 'text-gain' : 'text-loss')}>
											{v.return_pct}%
										</TableCell>
										<TableCell>
											{#if v.stop_hit}<StatusBadge tone="loss">hit</StatusBadge>{:else}<span class="text-muted-foreground">—</span>{/if}
										</TableCell>
										<TableCell>
											{#if v.target_hit}<StatusBadge tone="info">hit</StatusBadge>{:else}<span class="text-muted-foreground">—</span>{/if}
										</TableCell>
									</TableRow>
								{/each}
							</TableBody>
						</Table>
					</div>
				{/if}

				{#if (plan.evaluations || []).length}
					<h4 class="mt-5 mb-2 text-xs font-semibold uppercase tracking-wider text-muted-foreground">
						Evaluation history ({plan.evaluations.length})
					</h4>
					<div class="space-y-1.5">
						{#each plan.evaluations as ev (ev.ts)}
							<div class="flex flex-wrap items-center gap-2 rounded-md border bg-muted/30 px-3 py-1.5 text-xs">
								<b class="tnum w-[86px]">{ev.date}</b>
								<StatusBadge tone={ev.plan_would_have === 'profit' ? 'gain' : ev.plan_would_have === 'loss' ? 'loss' : 'muted'}>
									{ev.plan_would_have}
								</StatusBadge>
								<span class="tnum text-muted-foreground">
									plan {ev.plan_avg_return_pct}% · SPY {ev.spy_return_pct}% · edge
									{(ev.plan_avg_return_pct - (ev.spy_return_pct ?? 0)).toFixed(2)}%
								</span>
							</div>
						{/each}
					</div>
				{/if}
			</SectionCard>

			<!-- Report -->
			{#if plan.report || plan.market_report}
				<!-- `overflow-visible` is deliberate: an overflow-hidden ancestor is the
				     nearest scrollport, which would silently stop the contents rail from
				     sticking. -->
				<SectionCard
					title="Report"
					description="{fmtNum(reportStats.words, 0)} words · {reportStats.minutes} min read"
					class="overflow-visible"
				>
					{#snippet actions()}
						<Button variant="outline" size="sm" onclick={copyReportMarkdown}>
							<CopyIcon class="size-3.5" /> Copy markdown
						</Button>
						<Button variant="outline" size="sm" onclick={downloadReportMarkdown}>
							<DownloadIcon class="size-3.5" /> Download .md
						</Button>
						<Button variant="outline" size="sm" onclick={downloadResearchExport}>
							Export research
						</Button>
					{/snippet}

					<ReportReader content={reportMd} />
				</SectionCard>
			{/if}
		{/if}
	</AsyncState>
</div>

<!-- Long reports only: this appears once the reader is a screen into the page. -->
{#if showBackToTop}
	<Button
		variant="outline"
		size="sm"
		class="fixed bottom-4 end-4 z-30 gap-1.5 shadow-sm"
		aria-label="Back to top"
		onclick={backToTop}
	>
		<ArrowUpIcon class="size-4" />
		<span class="hidden sm:inline">Back to top</span>
	</Button>
{/if}

