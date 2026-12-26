<script>
	/**
	 * Today — the desk's landing page (plan P3-1).
	 *
	 * One aggregate call (`/api/today`) and two actions per row: approve an idea through the
	 * order service, or act on a position flag. It composes; it does not re-implement sizing or
	 * the risk rules — the numbers shown are the ones the executor would use, because they come
	 * from the same endpoint (`/api/portfolio/size`).
	 */
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import { fmtNum } from '$lib/format';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import { Button } from '$lib/components/ui/button/index.js';

	let data = $state(null);
	let loading = $state(true);
	let error = $state('');
	let busy = $state(false);
	let info = $state('');

	async function load() {
		loading = true;
		error = '';
		try {
			data = await api.today();
		} catch (e) {
			error = e.message;
		} finally {
			loading = false;
		}
	}

	onMount(load);

	const alloc = $derived(data?.allocation ?? null);
	const flags = $derived(data?.flags ?? []);
	const positions = $derived(data?.positions ?? []);
	const pace = $derived(data?.pace ?? null);
	const mode = $derived(data?.mode ?? {});
	const stance = $derived(data?.stance ?? null);
	const nav = $derived(data?.nav ?? null);
	const issues = $derived(data?.reconcile_issues ?? []);
	const notes = $derived(data?.notes ?? []);
	const review = $derived(data?.review ?? {});
	const orderedFlags = $derived.by(() => {
		const priority = { critical: 0, warning: 1, warn: 1, info: 2 };
		return [...flags].sort((a, b) => (priority[a.severity] ?? 3) - (priority[b.severity] ?? 3));
	});

	function tickerHref(symbol, card = null) {
		const path = `/dive/${encodeURIComponent(symbol)}`;
		if (!card || !data.latest_desk_plan?.id) return path;
		const params = new URLSearchParams({ plan: data.latest_desk_plan.id });
		if (card.review_idea_id) params.set('idea', card.review_idea_id);
		return `${path}?${params}`;
	}

	async function toggleHalt() {
		busy = true;
		info = '';
		try {
			if (mode.halted) {
				await api.execution.resume();
				info = 'Trading resumed.';
			} else {
				await api.execution.halt({ reason: 'kill switch on Today' });
				info = 'Trading halted. Protective stops were left in place.';
			}
			await load();
		} catch (e) {
			error = e.message;
		} finally {
			busy = false;
		}
	}

	async function closePosition(row, ideaId = null) {
		busy = true;
		info = '';
		try {
			const source = ideaId ? { plan_id: data.latest_desk_plan.id, idea_id: ideaId } : {};
			const r = await api.execution.close({ ledger_id: row.id, mode: mode.account_mode, reason: 'closed from Today', ...source });
			info = r.status === 'closed' ? `${row.symbol} closed.` : `${row.symbol}: ${r.reason || r.status}`;
			await load();
		} catch (e) {
			error = e.message;
		} finally {
			busy = false;
		}
	}

	async function trimPosition(row, fraction = 0.5, ideaId = null) {
		busy = true;
		info = '';
		try {
			const source = ideaId ? { plan_id: data.latest_desk_plan.id, idea_id: ideaId } : {};
			const r = await api.execution.trim({ ledger_id: row.id, fraction, mode: mode.account_mode, ...source });
			info =
				r.status === 'trimmed'
					? `Trimmed ${fmtNum(fraction * 100, 1)}% of ${row.symbol}${r.legs_resized ? ' and resized the stop' : ''}.`
					: `${row.symbol}: ${r.reason || r.status}`;
			await load();
		} catch (e) {
			error = e.message;
		} finally {
			busy = false;
		}
	}

	async function approveIdea(card, multiplier = 1) {
		busy = true;
		info = '';
		try {
			const r = await api.execution.submit({
				idea: { ...card.idea, plan_id: data.latest_desk_plan?.id },
				mode: mode.account_mode,
				size_multiplier: multiplier,
				reason: multiplier === 1 ? 'approved on Today' : `approved at ${multiplier} size on Today`,
				dry_run: false
			});
			info =
				r.status === 'placed'
					? `Placed ${r.symbol} ${r.qty ?? r.contracts} (${r.risk_dollars != null ? '$' + fmtNum(r.risk_dollars, 0) + ' at risk' : ''}).`
					: r.status === 'queued'
						? `${card.symbol}: queued for the 09:35 window.`
						: `${card.symbol}: ${r.reason || r.status}`;
			await load();
		} catch (e) {
			error = e.message;
		} finally {
			busy = false;
		}
	}

	async function moveStop(card) {
		const stop = card.new_stop ?? card.stop;
		if (!stop) return;
		busy = true;
		info = '';
		try {
			const r = await api.execution.stop({ ledger_id: card.ledger_id, stop, mode: mode.account_mode });
			info = r.status === 'stop_moved' ? `${card.symbol} stop moved to ${stop}.` : `${card.symbol}: ${r.reason || r.status}`;
			await load();
		} catch (e) {
			error = e.message;
		} finally {
			busy = false;
		}
	}
</script>

<PageHeader
	title="Today"
	description="Review protection, open positions and the latest desk plan."
>
	{#snippet actions()}
		<StatusBadge tone={mode.halted ? 'loss' : mode.armed ? 'warn' : 'info'}>
			{mode.halted ? 'HALTED' : mode.armed ? 'LIVE ARMED' : 'PAPER'}
		</StatusBadge>
		<Button variant="outline" size="sm" onclick={load} disabled={loading || busy}>Refresh</Button>
		<Button variant={mode.halted ? 'default' : 'destructive'} size="sm" onclick={toggleHalt} disabled={busy}>
			{mode.halted ? 'Resume trading' : 'Halt trading'}
		</Button>
	{/snippet}
</PageHeader>

<div class="space-y-6">
	{#if error}
		<div class="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
			{error}
		</div>
	{/if}
	{#if info}
		<div class="rounded-lg border border-border bg-muted/40 px-3 py-2 text-xs text-muted-foreground">{info}</div>
	{/if}
	{#each notes as note, i (i)}
		<div class="rounded-lg border border-warn/40 bg-warn/10 px-3 py-2 text-xs text-warn">{note}</div>
	{/each}

	{#if loading && !data}
		<SectionCard title="Loading"><p class="py-4 text-sm text-muted-foreground">Reading the book…</p></SectionCard>
	{:else if data}
		<SectionCard title="Position review">
			{#snippet actions()}
				<StatusBadge tone={data.flag_counts?.critical ? 'loss' : flags.length || review.stop_check !== 'checked' ? 'warn' : 'gain'}>
					{flags.length} flag{flags.length === 1 ? '' : 's'}
				</StatusBadge>
			{/snippet}
			<div class="mb-3 flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
				<StatusBadge tone={review.stop_check === 'checked' ? 'info' : 'warn'}>
					{review.stop_check === 'checked' ? 'Broker stops checked' : 'Stop check unavailable'}
				</StatusBadge>
				{#if review.last_completed_session}<span>Last completed session {review.last_completed_session}</span>{/if}
				{#if data.latest_desk_plan?.date}<a class="underline underline-offset-2" href={`/plans/${data.latest_desk_plan.id}`}>Desk plan {data.latest_desk_plan.date}</a>{/if}
			</div>
			{#if review.unpriced_symbols?.length}
				<p class="mb-2 text-xs text-warn">Quotes unavailable for {review.unpriced_symbols.join(', ')}.</p>
			{/if}
			{#if flags.length}
				<div class="divide-y">
					{#each orderedFlags as flag, i (flag.rule + (flag.ledger_id || '') + i)}
						<div class="flex flex-wrap items-center gap-2 py-2 text-sm">
							<StatusBadge tone={flag.severity === 'critical' ? 'loss' : flag.severity === 'warn' ? 'warn' : 'info'}>
								{flag.severity}
							</StatusBadge>
							{#if flag.symbol}
								<a class="w-24 font-medium hover:underline" href={tickerHref(flag.symbol)}>{flag.symbol}</a>
							{:else}
								<span class="w-24 font-medium">book</span>
							{/if}
							<span class="min-w-0 flex-1 break-words text-xs text-muted-foreground">{flag.message}</span>
						</div>
					{/each}
				</div>
			{:else}
				<EmptyState title="No monitor flags" description={review.stop_check === 'checked' ? 'No issues were found in the available data.' : 'Protection still needs confirmation from the broker.'} />
			{/if}
		</SectionCard>

		<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
			<StatCard
				label="Household NAV"
				value={data.equity != null ? `$${fmtNum(data.equity, 0)}` : '—'}
				sub={nav?.fx_cad_usd
					? `CAD→USD ${fmtNum(nav.fx_cad_usd, 4)} (${nav.fx_source || 'policy'})`
					: 'FX unavailable — CAD holdings shown at par'}
			/>
			<StatCard
				label="Open risk"
				value={`${fmtNum(alloc?.open_risk_pct ?? 0, 2)}%`}
				sub={`$${fmtNum(alloc?.open_risk_dollars ?? 0, 0)} at risk if every stop hits`}
				tone={(alloc?.open_risk_pct ?? 0) > 4 ? 'loss' : 'gain'}
			/>
			<StatCard
				label="Trades this week"
				value={`${pace?.trades_this_week ?? 0}/${pace?.max_trades_per_week ?? 10}`}
				sub={pace?.soft ? 'a guideline, not a gate' : 'hard limit'}
				tone={(pace?.trades_this_week ?? 0) > (pace?.max_trades_per_week ?? 10) ? 'warn' : 'neutral'}
			/>
			<StatCard
				label="Needs attention"
				value={String(flags.length)}
				sub={`${data.flag_counts?.critical ?? 0} critical`}
				tone={(data.flag_counts?.critical ?? 0) > 0 ? 'loss' : flags.length ? 'warn' : 'gain'}
			/>
		</div>

		{#if stance}
			<SectionCard
				title="Stance"
				description="The policy's current expression. Sizing and the bucket bands use these targets; a change needs three sessions of confirmation."
			>
				<div class="flex flex-wrap items-center gap-x-5 gap-y-2 text-sm">
					<StatusBadge tone={stance.stance === 'defense' ? 'loss' : stance.stance === 'offense' ? 'gain' : 'info'}>
						{stance.stance}
					</StatusBadge>
					<span class="text-xs text-muted-foreground">
						risk budget ×{fmtNum(stance.risk_multiplier ?? 1, 2)}
					</span>
					<span class="text-xs text-muted-foreground">
						core {fmtNum((stance.targets?.core ?? 0) * 100, 0)}% · satellite max {fmtNum((stance.targets?.satellite ?? 0) * 100, 0)}% · speculative max {fmtNum((stance.targets?.speculative ?? 0) * 100, 0)}%
					</span>
					{#if stance.streak}
						<span class="text-xs text-muted-foreground">confirmed {stance.streak}/3 sessions</span>
					{/if}
					{#if stance.pending}
						<span class="text-xs text-warn">pending: {stance.pending}</span>
					{/if}
				</div>
			</SectionCard>
		{/if}

		{#if issues.length}
			<SectionCard
				title="Reconciliation"
				description="Reported, never repaired automatically. A ledger/broker mismatch is a bug to investigate, not something to hide."
			>
				<div class="divide-y">
					{#each issues as issue (issue.id)}
						<div class="flex flex-wrap items-center gap-2 py-2 text-sm">
							<StatusBadge tone="warn">{issue.kind}</StatusBadge>
							<span class="font-medium">{issue.symbol || '—'}</span>
							<span class="min-w-0 flex-1 break-words text-xs text-muted-foreground">
								{typeof issue.detail === 'string' ? issue.detail : JSON.stringify(issue.detail)}
							</span>
						</div>
					{/each}
				</div>
			</SectionCard>
		{/if}

		<SectionCard title="Allocation" description="Core is held at your external broker and traded by hand; Axiom counts it toward NAV and the bands.">
			<div class="space-y-3">
				{#each Object.entries(alloc?.buckets ?? {}) as [name, b] (name)}
					<div>
						<div class="flex items-baseline justify-between text-xs">
							<span class="font-medium capitalize">{name}</span>
							<span class="text-muted-foreground">
								{fmtNum(b.pct, 1)}%{b.target != null ? ` / target ${fmtNum(b.target, 0)}%` : ''}
							</span>
						</div>
						<div class="mt-1 h-2 w-full overflow-hidden rounded-full bg-muted">
							<div
								class="h-full rounded-full {b.status === 'over' ? 'bg-loss' : b.status === 'under' ? 'bg-warn' : 'bg-gain'}"
								style={`width: ${Math.min(100, Math.max(0, b.pct))}%`}
							></div>
						</div>
					</div>
				{/each}
				{#if alloc?.suggestions?.length}
					{#each alloc.suggestions as s (s.bucket + s.action)}
						<div class="rounded-lg border border-warn/40 bg-warn/10 px-3 py-2 text-xs">
							{s.message}
							<span class="ml-2 text-muted-foreground">(manual — not counted as a trade)</span>
						</div>
					{/each}
				{/if}
			</div>
		</SectionCard>

		<SectionCard
			title="Swap candidates"
			description="Only when the bucket is full or today's pace bar blocks the idea: the candidate must beat the weakest holding by a real margin, because a swap is two trades."
		>
			{#if data.swaps?.length}
				<div class="divide-y">
					{#each data.swaps as swap (swap.candidate.symbol + swap.weakest.ledger_id)}
						<div class="flex flex-wrap items-center gap-2 py-2 text-sm">
							<StatusBadge tone="warn">swap</StatusBadge>
							<span class="font-medium">{swap.candidate.symbol}</span>
							<span class="text-xs text-muted-foreground">for</span>
							<span class="font-medium">{swap.weakest.symbol}</span>
							<span class="text-xs tabular-nums">edge {swap.edge_r > 0 ? '+' : ''}{swap.edge_r}R · {swap.counts_as} trades</span>
							<span class="min-w-0 flex-1 break-words text-xs text-muted-foreground">{swap.reason}</span>
						</div>
					{/each}
				</div>
			{:else}
				<EmptyState
					title="No swap proposed"
					description="A swap needs a full bucket (or a blocked idea) and a candidate that clearly beats the weakest holding."
				/>
			{/if}
		</SectionCard>

		<SectionCard title="Verdicts" description="A deterministic verdict for every position: health 0-100, then close / tighten / trail / hold.">
			{#if data.verdicts?.length}
				<div class="divide-y">
					{#each data.verdicts as v (v.ledger_id)}
						<div class="flex flex-wrap items-center gap-2 py-2 text-sm">
							<StatusBadge tone={v.verdict === 'close' ? 'loss' : v.verdict === 'hold' ? 'info' : 'warn'}>
								{v.verdict}
							</StatusBadge>
							<a class="w-20 font-medium hover:underline" href={tickerHref(v.symbol)}>{v.symbol}</a>
							<span class="text-xs text-muted-foreground">health {v.health}/100 · {(v.r_now ?? 0).toFixed(2)}R</span>
							<span class="min-w-0 flex-1 text-xs text-muted-foreground">{v.reason}</span>
							{#if v.verdict === 'close'}
								<Button size="sm" variant="destructive" onclick={() => closePosition({ id: v.ledger_id, symbol: v.symbol })} disabled={busy}>Close</Button>
							{:else if v.verdict === 'tighten_stop' || v.verdict === 'trail'}
								<Button size="sm" onclick={() => moveStop({ ledger_id: v.ledger_id, symbol: v.symbol, new_stop: v.new_stop })} disabled={busy || !v.new_stop}>
									Stop → {v.new_stop ?? '—'}
								</Button>
							{/if}
						</div>
					{/each}
				</div>
			{:else}
				<EmptyState title="No positions" description="Verdicts appear once the book has positions." />
			{/if}
		</SectionCard>

		<SectionCard title="Open positions" description="Every row is linked to the idea and the stop that opened it.">
			{#if positions.length}
				<div class="overflow-x-auto">
					<table class="w-full text-left text-xs">
						<thead class="text-muted-foreground">
							<tr>
								<th class="py-2 pr-3">Symbol</th>
								<th class="py-2 pr-3">Bucket</th>
								<th class="py-2 pr-3">Qty</th>
								<th class="py-2 pr-3">Entry</th>
								<th class="py-2 pr-3">Stop</th>
								<th class="py-2 pr-3">Target</th>
								<th class="py-2 pr-3">Protection</th>
								<th class="py-2"></th>
							</tr>
						</thead>
						<tbody class="divide-y">
							{#each positions as p (p.id)}
								<tr>
									<td class="py-2 pr-3 font-medium">{p.symbol}</td>
									<td class="py-2 pr-3 capitalize">{p.bucket}</td>
									<td class="py-2 pr-3">{fmtNum(p.qty, 0)}</td>
									<td class="py-2 pr-3">{p.avg_entry != null ? `$${fmtNum(p.avg_entry, 2)}` : '—'}</td>
									<td class="py-2 pr-3">{p.stop_plan != null ? `$${fmtNum(p.stop_plan, 2)}` : '—'}</td>
									<td class="py-2 pr-3">{p.target_plan != null ? `$${fmtNum(p.target_plan, 2)}` : '—'}</td>
									<td class="py-2 pr-3">
										{#if !p.tradable}
											<StatusBadge tone="muted">manual</StatusBadge>
										{:else if p.stop_plan == null}
											<StatusBadge tone="warn">no stop planned</StatusBadge>
										{:else}
											<StatusBadge tone="gain">stop planned</StatusBadge>
										{/if}
									</td>
									<td class="py-2 text-right">
										{#if p.tradable}
											<Button variant="ghost" size="sm" onclick={() => trimPosition(p)} disabled={busy}>Trim 50%</Button>
											<Button variant="ghost" size="sm" onclick={() => closePosition(p)} disabled={busy}>Close</Button>
										{/if}
									</td>
								</tr>
							{/each}
						</tbody>
					</table>
				</div>
			{:else}
				<EmptyState title="No open positions" description="Run the Desk Run from Research (or wait for the 07:30 job) to get ideas." />
			{/if}
		</SectionCard>

		<SectionCard title="Desk proposals" description="The order manager checks sizing and risk again on approval.">
			{#if data.latest_desk_plan?.ideas?.length}
				<p class="mb-2 text-xs text-muted-foreground">{data.latest_desk_plan.n_for_order_review} of {data.latest_desk_plan.n_ideas} saved for order review</p>
				<div class="space-y-3">
					{#each data.latest_desk_plan.ideas as card}
						<div class="rounded-lg border border-border p-3">
							<div class="flex flex-wrap items-center gap-2">
								{#if card.symbol}
									<a class="font-medium text-primary hover:underline" href={tickerHref(card.symbol, card)}>{card.symbol}</a>
								{/if}
								<StatusBadge tone={card.rejected_reason ? 'muted' : card.action === 'open' ? 'gain' : 'warn'}>
									{card.action}
								</StatusBadge>
								<span class="text-xs text-muted-foreground">
									{card.bucket || ''}{card.setup_type ? ' · ' + card.setup_type : ''}
									{card.horizon_days ? ' · ' + card.horizon_days + 'd' : ''}
								</span>
							</div>
							{#if card.screen_evidence}
								{@const screen = card.screen_evidence}
								<p class="mt-1 text-xs text-muted-foreground">
									Screened as {screen.setup_type?.replaceAll('_', ' ') || 'a swing setup'}
										{#if screen.rank != null} · shortlist rank {screen.rank}{/if}
									{#if screen.bar_date} · bars through {screen.bar_date}{/if}
									{#if screen.regime} · {screen.regime} regime{/if}
									{#if screen.rr != null} · {fmtNum(screen.rr, 2)}R to screen target{/if}
									{#if screen.expectancy_source === 'unmeasured'} · setup expectancy unmeasured{/if}
								</p>
								<p class="mt-1 text-xs text-muted-foreground">
									{#if screen.invalidation}Invalidation on {screen.invalidation}. {/if}
									{#if screen.earnings_in_days != null}Earnings in {screen.earnings_in_days} days at screening. {/if}
									{#if screen.dollar_volume_20d_estimate != null}Estimated 20-day dollar volume ${fmtNum(screen.dollar_volume_20d_estimate / 1000000, 1)}M. {/if}
									{#if screen.features?.rs_21d != null || screen.features?.rs_63d != null}
										{@const days = screen.features.rs_21d != null ? 21 : 63}
										{days}-day relative return vs SPY {fmtNum(screen.features[`rs_${days}d`], 2)} pp.
									{/if}
								</p>
							{/if}
							{#if card.skip_reason}
								<p class="mt-1 text-xs text-muted-foreground">{card.skip_reason}</p>
								{#if card.thesis}<p class="mt-1 text-xs">{card.thesis}</p>{/if}
								<Button size="sm" variant="ghost" href={`/plans/${data.latest_desk_plan.id}`}>Evidence →</Button>
							{:else}
								<p class="mt-1 text-xs text-muted-foreground">
									entry {card.entry ?? '—'} · stop {card.stop ?? '—'} · target {card.target ?? '—'}
									{#if card.computed?.qty != null}
										· <b>{card.computed.qty} sh</b>
									{/if}
									{#if card.computed?.risk_dollars != null}
										· <b>${fmtNum(card.computed.risk_dollars, 0)} at risk</b>
										({fmtNum(card.computed.risk_pct_nav ?? 0, 2)}% NAV)
									{/if}
									{#if card.computed?.binding_cap}
										· capped by {card.computed.binding_cap}
									{/if}
								</p>
								{#if card.thesis}
									<p class="mt-1 text-xs">{card.thesis}</p>
								{/if}
								<div class="mt-2 flex flex-wrap gap-2">
									{#if card.action === 'open' || card.action === 'add'}
										<Button size="sm" onclick={() => approveIdea(card, 1)} disabled={busy}>Approve</Button>
										<Button size="sm" variant="outline" onclick={() => approveIdea(card, 0.5)} disabled={busy}>Half risk</Button>
									{:else if card.action === 'trim' && card.ledger_id}
										<Button size="sm" onclick={() => trimPosition({ id: card.ledger_id, symbol: card.symbol }, card.fraction ?? 0.5, card.idea?.idea_id)} disabled={busy}>
											Trim {(card.fraction ?? 0.5) * 100}%
										</Button>
									{:else if card.action === 'close' && card.ledger_id}
										<Button size="sm" variant="destructive" onclick={() => closePosition({ id: card.ledger_id, symbol: card.symbol }, card.idea?.idea_id)} disabled={busy}>
											Close
										</Button>
									{:else if (card.action === 'tighten_stop' || card.action === 'stop') && card.ledger_id}
										<Button size="sm" onclick={() => moveStop(card)} disabled={busy}>
											Stop → {card.new_stop ?? card.stop}
										</Button>
									{:else}
										<span class="text-xs text-muted-foreground">No action</span>
									{/if}
									<Button size="sm" variant="ghost" href={`/plans/${data.latest_desk_plan.id}`}>Evidence →</Button>
								</div>
							{/if}
						</div>
					{/each}
				</div>
			{:else}
				<EmptyState
					title="No desk plan yet"
					description="POST /api/agent/desk-run starts one, or enable the 07:30 job under Jobs."
				/>
			{/if}
			{#if data.notes?.length}
				<ul class="mt-3 list-disc space-y-1 pl-5 text-xs text-muted-foreground">
					{#each data.notes as note, i (i)}
						<li>{note}</li>
					{/each}
				</ul>
			{/if}
		</SectionCard>
	{/if}
</div>
