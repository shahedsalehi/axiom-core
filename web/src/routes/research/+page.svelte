<script>
	import { onDestroy, onMount } from 'svelte';
	import { toast } from 'svelte-sonner';
	import { api } from '$lib/api';
	import { fmtNum } from '$lib/format';
	import { cn } from '$lib/utils.js';

	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';

	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Textarea } from '$lib/components/ui/textarea/index.js';
	import { Checkbox } from '$lib/components/ui/checkbox/index.js';
	import { ScrollArea } from '$lib/components/ui/scroll-area/index.js';
	import {
		Collapsible,
		CollapsibleContent,
		CollapsibleTrigger
	} from '$lib/components/ui/collapsible/index.js';
	import {
		Accordion,
		AccordionContent,
		AccordionItem,
		AccordionTrigger
	} from '$lib/components/ui/accordion/index.js';

	import Markdown from '$lib/components/Markdown.svelte';
	import { reportText } from '$lib/report-text.js';
	import { readingStats } from '$lib/markdown.js';
	import TradeTicket from '$lib/components/TradeTicket.svelte';
	import EvidenceTrail from '$lib/components/EvidenceTrail.svelte';
	import EvidenceCard from '$lib/components/EvidenceCard.svelte';
	import TeachSheet from '$lib/components/TeachSheet.svelte';

	function evidenceBadge(lint) {
		if (!lint || lint.grounded_share == null) return 'not checked';
		if (lint.metric_ungrounded_count) return 'needs review';
		if (lint.grounded_share >= 0.95) return 'grounded';
		return 'mostly grounded';
	}

	function evidenceTone(lint) {
		if (!lint || lint.grounded_share == null) return 'muted';
		if (lint.metric_ungrounded_count) return 'warn';
		return 'gain';
	}

	//: The Research page is the research log: every session here was produced by the research
	//: agent or by a report generator (morning, weekly, portfolio review, crypto, economy, panel).
	//: A chat is a conversation, not research — it belongs on /chat and in Audit. Panel members
	//: are children of a panel session and are shown there, so they would only be noise.
	const NOT_RESEARCH = new Set(['chat', 'panel_member']);
	const researchOnly = (rows) => (rows || []).filter((s) => !NOT_RESEARCH.has(s.kind));

	let sessions = $state([]);
	let loaded = $state(false);
	let error = $state('');
	let info = $state('');
	let config = $state(null);

	let creating = $state(false);
	let title = $state('');
	let objective = $state('');
	let symbolsText = $state('');
	let strategiesText = $state('');
	let contextText = $state('');
	let scheduleEnabled = $state(false);
	let scheduleHours = $state(24);

	// one-line brief parsing (#23)
	let oneLiner = $state('');
	let parsing = $state(false);

	async function parseBrief() {
		error = '';
		if (!oneLiner.trim()) return;
		parsing = true;
		try {
			const b = await api.agent.parseBrief({ text: oneLiner });
			title = b.title || title;
			objective = b.objective || objective;
			symbolsText = (b.symbols || []).join(', ');
			strategiesText = (b.strategies || []).join(', ');
			contextText = b.context || contextText;
			let note = 'Brief parsed from the one-liner.';
			if ((b.unrecognized_symbols || []).length) note += ` New symbols: ${b.unrecognized_symbols.join(', ')} (will be auto-fetched).`;
			if ((b.unrecognized_strategies || []).length) note += ` Unknown strategies: ${b.unrecognized_strategies.join(', ')}.`;
			info = note;
			toast.success('Brief parsed — the form is now filled in.');
		} catch (e) {
			error = e.message;
		} finally {
			parsing = false;
		}
	}

	let selId = $state(null);
	let detail = $state(null);
	let showReplay = $state(false);
	let gating = $state(false);
	let openTurns = $state(new Set());

	// --- the audited console (features #91/#93) -----------------------------
	// What the model was actually asked and what it answered, read from the audit
	// ledger rather than the truncated in-document replay. `detailView` switches the
	// session pane between the familiar layout and this one.
	let detailView = $state('classic');
	let consoleData = $state(null);
	let consoleLoading = $state(false);
	let consoleError = $state('');
	let consoleOpen = $state(new Set());

	async function loadConsole(id) {
		consoleLoading = true;
		consoleError = '';
		consoleOpen = new Set();
		try {
			consoleData = await api.audit.conversation(id);
		} catch (e) {
			consoleError = e.message;
			consoleData = null;
		} finally {
			consoleLoading = false;
		}
	}

	function toggleConsole(i) {
		const next = new Set(consoleOpen);
		if (next.has(i)) next.delete(i);
		else next.add(i);
		consoleOpen = next;
	}

	async function openCall(callId) {
		try {
			const row = await api.audit.call(callId);
			consoleData = { ...consoleData, inspected: row };
		} catch (e) {
			consoleError = e.message;
		}
	}

	function pretty(v) {
		try {
			return JSON.stringify(v, null, 2);
		} catch {
			return String(v);
		}
	}

	function fmtMs(v) {
		const n = Number(v ?? 0);
		return n >= 1000 ? `${(n / 1000).toFixed(1)}s` : `${Math.round(n)}ms`;
	}

	/** A short label for which pass a turn belongs to. */
	function turnLabel(t) {
		if (t.kind === 'system') return 'system prompt';
		if (t.kind === 'llm') return t.role ? `${t.role} · model` : 'model reply';
		if (t.kind === 'tool') return t.tool || 'tool';
		if (t.kind === 'decision') return t.decision_kind || 'decision';
		return t.kind;
	}

	// evidence trail (audit view)
	let evidence = $state(null);
	let showEvidence = $state(false);

	function parseReplayMsg(m) {
		const role = m.role || 'user';
		const content = m.content || '';
		try {
			const obj = JSON.parse(content);
			if (obj && typeof obj === 'object') {
				if (obj.tool && typeof obj.tool === 'object') {
					const t = obj.tool;
					return { kind: 'tool', name: t.name || '?', argsJson: JSON.stringify(t.args || {}, null, 2) };
				}
				if (obj.result !== undefined) {
					const s = typeof obj.result === 'string' ? obj.result : JSON.stringify(obj.result);
					return { kind: 'result', preview: s.length > 160 ? s.slice(0, 160) + '…' : s };
				}
			}
		} catch {
			/* not JSON — plain text */
		}
		if (role === 'assistant') return { kind: 'tool', name: 'model reply', argsJson: content.slice(0, 300) };
		if (role === 'system') return { kind: 'system' };
		return { kind: 'user', text: content };
	}

	function toggleOpen(i) {
		const next = new Set(openTurns);
		if (next.has(i)) next.delete(i);
		else next.add(i);
		openTurns = next;
	}

	let morningRunning = $state(false);
	let cryptoRunning = $state(false);

	async function runMorningBrief() {
		error = '';
		info = '';
		morningRunning = true;
		try {
			const s = await api.agent.morningBrief({ run: true });
			info = `Morning brief "${s.title}" queued — it will run now with live market context.`;
			toast.info(info);
			await refresh();
		} catch (e) {
			error = e.message;
		} finally {
			morningRunning = false;
		}
	}

	async function runCryptoBrief() {
		error = '';
		info = '';
		cryptoRunning = true;
		try {
			const s = await api.agent.cryptoBrief({ run: true, top: 20 });
			info = `Daily Crypto Brief "${s.title}" queued — it will run now with live crypto context.`;
			toast.info(info);
			await refresh();
		} catch (e) {
			error = e.message;
		} finally {
			cryptoRunning = false;
		}
	}

	// knowledge base (#25)
	let learnings = $state([]);
	let showLearnings = $state(false);
	let learningText = $state('');
	let addingLearning = $state(false);

	async function loadLearnings() {
		try {
			const r = await api.agent.learnings();
			learnings = r.learnings || [];
		} catch (e) {
			error = e.message;
		}
	}

	// P1-4 memory partition: mine | shared | heritage, using the existing badge
	// tints (no new colors). ``owner_user`` is the partition bucket — NOT the
	// learning's ``owner``, which is provenance (teach/remember/legacy).
	function ownerBadge(l) {
		const o = (l?.owner_user || 'legacy').toLowerCase();
		if (o === 'global') return 'shared';
		if (o === 'legacy') return 'heritage';
		return 'mine';
	}

	function ownerTone(l) {
		const o = (l?.owner_user || 'legacy').toLowerCase();
		if (o === 'global') return 'info';
		if (o === 'legacy') return 'muted';
		return 'gain';
	}

	async function promoteLearning(id) {
		try {
			await api.agent.promoteLearning(id);
			await loadLearnings();
		} catch (e) {
			error = e.message;
		}
	}

	async function addLearning() {
		if (!learningText.trim()) return;
		addingLearning = true;
		try {
			await api.agent.addLearning({ text: learningText.trim() });
			learningText = '';
			await loadLearnings();
		} catch (e) {
			error = e.message;
		} finally {
			addingLearning = false;
		}
	}

	async function delLearning(id) {
		try {
			await api.agent.delLearning(id);
			await loadLearnings();
		} catch (e) {
			error = e.message;
		}
	}

	let gateTimer = null;
	onDestroy(() => {
		if (gateTimer) clearTimeout(gateTimer);
	});

	async function resolveGate(action) {
		if (!detail?.pending) return;
		gating = true;
		try {
			await api.agent.approve(detail.id, action);
			detail.status = 'running';
			detail.pending = null;
			gateTimer = setTimeout(() => {
				if (detail) refresh();
			}, 1500);
		} catch (e) {
			error = e.message;
		} finally {
			gating = false;
		}
	}

	// scheduler dashboard (#26)
	let statusFilter = $state('all');
	const STATUS_FILTERS = [
		{ key: 'all', label: 'All' },
		{ key: 'running', label: 'Running' },
		{ key: 'done', label: 'Done' },
		{ key: 'error', label: 'Errors' },
		{ key: 'scheduled', label: 'Scheduled' }
	];

	// date filtering & sorting (newest first by default)
	let sortOrder = $state('newest');
	let dateFilter = $state('all');
	let dateFrom = $state('');
	let dateTo = $state('');

	const DATE_FILTERS = [
		{ key: 'all', label: 'All time' },
		{ key: 'today', label: 'Today' },
		{ key: '7d', label: 'Last 7 days' },
		{ key: '30d', label: 'Last 30 days' },
		{ key: 'custom', label: 'Custom range' }
	];

	function sessionTime(s) {
		return s.updated_at || s.created_at || 0;
	}

	// cross-session comparison (#24)
	let compareIds = $state([]);
	let compare = $state(null);

	function nextRunLabel(s) {
		const sch = s.schedule || {};
		if (!sch.enabled) return null;
		if (s.status === 'running' || s.status === 'queued') return `queued (re-run every ${sch.every_hours}h)`;
		const last = (s.updated_at || 0) * 1000;
		return 'next ' + new Date(last + sch.every_hours * 3600 * 1000).toLocaleString();
	}

	/** Status is a state, and its colour states the meaning. */
	function statusTone(status) {
		if (status === 'done') return 'gain';
		if (status === 'error') return 'loss';
		if (status === 'running' || status === 'queued') return 'info';
		if (status === 'interrupted' || status === 'awaiting_approval') return 'warn';
		return 'muted';
	}

	function fmtDate(ts) {
		if (!ts) return '';
		const d = new Date(ts * 1000);
		return (
			d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) +
			' · ' +
			d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })
		);
	}

	function viewDetail(id) {
		openDetail(id);
		setTimeout(() => {
			document.getElementById('session-detail')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
		}, 80);
	}

	// Diagnose: the same explanation the chat's diagnose_run tool gives, for the detail pane.
	let diagnosis = $state(null);
	let diagnosing = $state(false);
	let diagnoseError = $state('');

	async function runDiagnose() {
		if (!selId) return;
		diagnosing = true;
		diagnoseError = '';
		try {
			diagnosis = await api.agentDiagnose(selId);
		} catch (e) {
			diagnoseError = e.message;
		} finally {
			diagnosing = false;
		}
	}

	function filteredSessions() {
		const now = Date.now() / 1000;
		let cutoff = 0;
		if (dateFilter === 'today') cutoff = now - 86400;
		else if (dateFilter === '7d') cutoff = now - 7 * 86400;
		else if (dateFilter === '30d') cutoff = now - 30 * 86400;
		const fromTs = dateFrom ? new Date(dateFrom).getTime() / 1000 : 0;
		const toTs = dateTo ? new Date(dateTo).getTime() / 1000 + 86399 : 0;
		const filtered = sessions.filter((s) => {
			if (statusFilter !== 'all') {
				if (statusFilter === 'scheduled') { if (!((s.schedule || {}).enabled)) return false; }
				else if (s.status !== statusFilter) return false;
			}
			const ts = sessionTime(s);
			if (dateFilter === 'today' || dateFilter === '7d' || dateFilter === '30d') {
				if (ts < cutoff) return false;
			} else if (dateFilter === 'custom') {
				if (fromTs && ts < fromTs) return false;
				if (toTs && ts > toTs) return false;
			}
			return true;
		});
		filtered.sort((a, b) => {
			const ta = sessionTime(a), tb = sessionTime(b);
			return sortOrder === 'newest' ? tb - ta : ta - tb;
		});
		return filtered;
	}

	function toggleCompare(s) {
		if (compareIds.includes(s.id)) {
			compareIds = compareIds.filter((x) => x !== s.id);
		} else if (compareIds.length < 2) {
			compareIds = [...compareIds, s.id];
		}
		compare = null;
	}

	async function runCompare() {
		if (compareIds.length < 2) return;
		const [a, b] = compareIds;
		try {
			const [pa, pb] = await Promise.all([api.agent.get(a), api.agent.get(b)]);
			compare = { a: pa, b: pb };
		} catch (e) {
			error = e.message;
		}
	}

	onMount(async () => {
		await loadAll();
		const sid = new URLSearchParams(location.search).get('session');
		if (sid) openDetail(sid);
		const t = setInterval(() => {
			const active = sessions.some((s) => s.status === 'queued' || s.status === 'running');
			if (active || detail) refresh();
		}, 2000);
		return () => clearInterval(t);
	});

	async function loadAll() {
		error = '';
		try {
			const [c, s] = await Promise.all([api.agent.config(), api.agent.sessions()]);
			config = c;
			sessions = researchOnly(s.sessions);
			loadLearnings();
		} catch (e) {
			error = e.message;
		} finally {
			loaded = true;
		}
	}

	async function refresh() {
		try {
			const s = await api.agent.sessions();
			sessions = researchOnly(s.sessions);
			if (selId) {
				detail = await api.agent.get(selId);
				evidence = await api.agent.evidence(selId).catch(() => null);
			}
		} catch (e) {
			error = e.message;
		}
	}

	async function createSession() {
		error = '';
		info = '';
		creating = true;
		try {
			const s = await api.agent.create({
				title: title || 'Untitled research',
				objective,
				symbols: symbolsText.split(/[\s,]+/).filter(Boolean),
				strategies: strategiesText.split(/[\s,]+/).filter(Boolean),
				context: contextText,
				run: true,
				schedule_enabled: scheduleEnabled,
				schedule_hours: scheduleHours
			});
			info = `Research session "${s.title}" queued — it will run automatically.`;
			toast.success(info);
			title = '';
			objective = '';
			symbolsText = '';
			strategiesText = '';
			contextText = '';
			scheduleEnabled = false;
			await refresh();
		} catch (e) {
			error = e.message;
		} finally {
			creating = false;
		}
	}

	async function openDetail(id) {
		selId = id;
		detail = null;
		evidence = null;
		showEvidence = false;
		consoleData = null;
		consoleError = '';
		consoleOpen = new Set();
		try {
			const [d, ev] = await Promise.all([api.agent.get(id), api.agent.evidence(id).catch(() => null)]);
			detail = d;
			evidence = ev;
		} catch (e) {
			error = e.message;
		}
		// The console is a second, independent read: a ledger problem must not stop
		// the familiar session view from rendering.
		if (detailView === 'console') loadConsole(id);
	}

	async function switchView(view) {
		detailView = view;
		if (view === 'console' && selId && !consoleData && !consoleLoading) {
			await loadConsole(selId);
		}
	}

	async function deleteSession(id) {
		error = '';
		try {
			await api.agent.del(id);
			info = 'Deleted.';
			if (selId === id) {
				selId = null;
				detail = null;
			}
			await refresh();
		} catch (e) {
			error = e.message;
		}
	}

	async function rerun(id) {
		error = '';
		info = '';
		try {
			await api.agent.run(id);
			info = 'Session re-queued.';
			toast.info(info);
			await refresh();
		} catch (e) {
			error = e.message;
		}
	}

	function downloadReport(d) {
		const header =
			`# ${d.brief?.title || 'Research report'}\n\n` +
			`- Objective: ${d.brief?.objective || ''}\n` +
			`- Symbols: ${(d.brief?.symbols || []).join(', ') || 'auto'}\n` +
			`- Strategies: ${(d.brief?.strategies || []).join(', ') || 'auto'}\n` +
			`- Provider: ${d.provider || ''}\n` +
			`- Generated: ${new Date(d.updated_at * 1000).toISOString()}\n\n---\n\n`;
		const blob = new Blob([d.report + '\n'], { type: 'text/markdown;charset=utf-8' });
		const url = URL.createObjectURL(blob);
		const a = document.createElement('a');
		a.href = url;
		a.download = `${(d.brief?.title || 'report').replace(/[^\w\- ]+/g, '').trim().replace(/\s+/g, '-')}.md`;
		document.body.appendChild(a);
		a.click();
		a.remove();
		URL.revokeObjectURL(url);
	}

	async function copyReport(d) {
		try {
			await navigator.clipboard.writeText(d.report + '\n');
			info = 'Report copied to clipboard.';
			toast.success(info);
		} catch (e) {
			error = 'Copy failed: ' + e + ' — use Download instead.';
		}
	}

	let teachOpen = $state(false);
	async function handleTeach(payload) {
		const r = await api.agent.teach(payload);
		info = `Saved as teach #${r.id} — will surface in next brief's memory`;
		toast.success(info);
		await loadLearnings();
	}

	let sharing = $state(false);
	async function shareReport(d) {
		sharing = true;
		try {
			const r = await api.agent.share(d.id);
			const url = `${location.origin}/share/${r.share_id}`;
			try {
				await navigator.clipboard.writeText(url);
				info = `Share link copied: ${url}`;
			} catch {
				info = `Share link: ${url}`;
			}
			toast.success(info);
		} catch (e) {
			error = e.message;
		} finally {
			sharing = false;
		}
	}

	// Report length, from the unwrapped markdown (not the stored envelope), so the
	// header can set expectations before you start reading.
	const reportStats = $derived(readingStats(detail?.report ? reportText(detail.report) : ''));

	const errorEvents = $derived((detail?.events || []).filter((e) => e.type === 'error'));
	const rateLimitEvents = $derived((detail?.events || []).filter((e) => e.type === 'rate_limit'));
	const debateEvents = $derived((detail?.events || []).filter((e) => e.type === 'debate'));
	const triadEvents = $derived((detail?.events || []).filter((e) => e.type === 'triad'));
</script>

<PageHeader
	title="Research Agent"
	description="Give the agent a research brief — it plans and runs real backtests, parameter sweeps, walk-forwards, Monte Carlo and portfolio runs through the engine, then writes “what works best”. Provider & API keys are configured in Settings."
/>

{#if error}
	<div class="mb-6 rounded-lg border border-destructive/40 bg-destructive/5 px-4 py-3 text-sm text-destructive">
		{error}
	</div>
{/if}

<div class="grid items-start gap-4 xl:grid-cols-[380px_minmax(0,1fr)]">
	<div class="space-y-4">
		<SectionCard title="New research brief">
			<div class="grid gap-3">
				<div class="grid gap-1.5">
					<Label for="res-oneliner">
						One-line brief
						<span class="font-normal text-muted-foreground">(optional — parses into the form below)</span>
					</Label>
					<Textarea
						id="res-oneliner"
						bind:value={oneLiner}
						rows="2"
						placeholder="e.g. Which is more robust on tech ETFs, sma_cross or golden_cross? Sweep fast params and stress-test with Monte Carlo."
					/>
					<div class="flex justify-end">
						<Button
							variant="outline"
							size="sm"
							onclick={parseBrief}
							disabled={parsing || !oneLiner.trim()}
						>
							{parsing ? 'parsing…' : 'Parse with LLM → fill form'}
						</Button>
					</div>
				</div>

				<div class="grid gap-1.5">
					<Label for="res-title">Title</Label>
					<Input id="res-title" type="text" bind:value={title} placeholder="e.g. Best SMA cross setup for tech" />
				</div>
				<div class="grid gap-1.5">
					<Label for="res-objective">Objective</Label>
					<Textarea
						id="res-objective"
						bind:value={objective}
						rows="3"
						placeholder="e.g. Compare sma_cross & golden_cross on SPY and QQQ, sweep params, run Monte Carlo, tell me which is most robust."
					/>
				</div>
				<div class="grid gap-1.5">
					<Label for="res-symbols">Symbols (optional)</Label>
					<Input id="res-symbols" type="text" bind:value={symbolsText} placeholder="SPY QQQ GLD" />
				</div>
				<div class="grid gap-1.5">
					<Label for="res-strategies">Strategies (optional)</Label>
					<Input id="res-strategies" type="text" bind:value={strategiesText} placeholder="sma_cross golden_cross" />
				</div>
				<div class="grid gap-1.5">
					<Label for="res-context">Extra context (optional)</Label>
					<Textarea
						id="res-context"
						bind:value={contextText}
						rows="2"
						placeholder="Constraints, risk preferences, budget…"
					/>
				</div>

				<div class="grid gap-1.5">
					<span class="text-sm font-medium leading-none">Schedule re-runs</span>
					<div class="flex items-center gap-3">
						<div class="flex items-center gap-2">
							<Checkbox id="res-schedule" bind:checked={scheduleEnabled} />
							<Label for="res-schedule" class="text-xs font-normal">Enabled</Label>
						</div>
						<Input
							id="res-schedule-hours"
							class="w-20"
							type="number"
							bind:value={scheduleHours}
							min="1"
							max="168"
							disabled={!scheduleEnabled}
							aria-label="Re-run every N hours"
						/>
						<span class="text-xs text-muted-foreground">hours</span>
					</div>
				</div>

				<Button class="w-full" onclick={createSession} disabled={creating || !objective.trim()}>
					{creating ? 'starting…' : 'Start research session'}
				</Button>
				<Button variant="outline" class="w-full" onclick={runMorningBrief} disabled={morningRunning}>
					{morningRunning ? 'queuing…' : 'Run Morning Brief (pre-open)'}
				</Button>
				<Button variant="outline" class="w-full" onclick={runCryptoBrief} disabled={cryptoRunning}>
					{cryptoRunning ? 'queuing…' : 'Daily Crypto Brief'}
				</Button>
			</div>

			{#if config && config.provider !== 'mock' && !config.api_key_set}
				<div class="mt-4 flex items-start gap-2.5 rounded-lg border border-warn/35 bg-warn/10 px-3 py-2.5 text-xs leading-relaxed text-warn">
					<svg
						width="16"
						height="16"
						viewBox="0 0 24 24"
						fill="none"
						stroke="currentColor"
						stroke-width="2"
						stroke-linecap="round"
						stroke-linejoin="round"
						aria-hidden="true"
						class="mt-px shrink-0"
					>
						<path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0Z" />
						<line x1="12" y1="9" x2="12" y2="13" />
						<line x1="12" y1="17" x2="12.01" y2="17" />
					</svg>
					<span><b>No API key set for {config.provider_label}.</b> Add it in Settings so sessions run with real intelligence.</span>
				</div>
			{/if}
		</SectionCard>

		<SectionCard title="Knowledge base" description="insights the agent keeps between sessions (tool: remember)">
			{#snippet actions()}
				<Button variant="outline" size="sm" onclick={() => (showLearnings = !showLearnings)}>
					{showLearnings ? 'Hide' : `Show (${learnings.length})`}
				</Button>
			{/snippet}
			{#if showLearnings}
				<div class="flex items-center gap-2">
					<Input
						id="res-learning"
						type="text"
						aria-label="New learning"
						bind:value={learningText}
						placeholder="e.g. On SPY, fast SMA windows < 15 overfit; 20-30 is stable"
						onkeydown={(e) => e.key === 'Enter' && addLearning()}
					/>
					<Button
						size="sm"
						class="shrink-0"
						onclick={addLearning}
						disabled={addingLearning || !learningText.trim()}
					>
						Add
					</Button>
				</div>
				{#if learnings.length}
					<ScrollArea class="mt-3 max-h-64">
						<div class="flex flex-col gap-2 pr-3">
							{#each learnings as l (l.id)}
								<div class="rounded-md border border-border bg-secondary p-2.5 text-xs">
									<div class="flex items-start justify-between gap-2">
										<span class="min-w-0 break-words whitespace-pre-wrap">{l.text}</span>
										<Button
											variant="ghost"
											size="icon-xs"
											class="shrink-0 text-muted-foreground hover:text-destructive"
											aria-label="Delete learning"
											onclick={() => delLearning(l.id)}
										>
											✕
										</Button>
									</div>
									{#if (l.symbols || []).length || (l.strategies || []).length || l.owner_user}
										<div class="mt-1.5 flex flex-wrap items-center gap-1">
											{#each (l.symbols || []) as s (s)}<StatusBadge tone="muted">{s}</StatusBadge>{/each}
											{#each (l.strategies || []) as s (s)}<StatusBadge tone="muted">{s}</StatusBadge>{/each}
											<span title="memory partition: {l.owner_user || 'legacy'}">
												<StatusBadge tone={ownerTone(l)}>{ownerBadge(l)}</StatusBadge>
											</span>
											{#if (l.owner_user || 'legacy').toLowerCase() !== 'global'}
												<Button
													variant="link"
													size="xs"
													onclick={() => promoteLearning(l.id)}
													title="Promote to shared (global)"
												>
													share
												</Button>
											{/if}
										</div>
									{/if}
								</div>
							{/each}
						</div>
					</ScrollArea>
				{:else}
					<p class="mt-3 text-xs text-muted-foreground">
						No learnings yet — the agent saves insights with the `remember` tool, or add one manually above.
					</p>
				{/if}
			{/if}
		</SectionCard>
	</div>

	<div class="min-w-0 space-y-4">
		<SectionCard title="Sessions" flush>
			{#snippet actions()}
				{#if compareIds.length >= 2}
					<Button size="sm" onclick={runCompare}>Compare {compareIds.length} sessions</Button>
				{/if}
			{/snippet}

			<div class="flex flex-wrap items-center gap-2 border-b border-border px-4 py-3">
				<div class="inline-flex flex-wrap rounded-lg border border-border p-0.5">
					{#each STATUS_FILTERS as f (f.key)}
						<button
							type="button"
							class={cn(
								'rounded-md px-2.5 py-1 text-xs font-medium transition-colors',
								f.key === statusFilter ? 'bg-primary text-primary-foreground' : 'text-muted-foreground hover:bg-accent'
							)}
							aria-pressed={f.key === statusFilter}
							onclick={() => (statusFilter = f.key)}
						>
							{f.label}
						</button>
					{/each}
				</div>

				<select
					class="h-8 rounded-lg border border-input bg-transparent px-2.5 text-xs outline-none focus-visible:border-ring"
					bind:value={dateFilter}
					aria-label="Date filter"
				>
					{#each DATE_FILTERS as f (f.key)}
						<option value={f.key}>{f.label}</option>
					{/each}
				</select>
				{#if dateFilter === 'custom'}
					<Input class="w-36" type="date" bind:value={dateFrom} aria-label="From date" />
					<span class="text-xs text-muted-foreground">to</span>
					<Input class="w-36" type="date" bind:value={dateTo} aria-label="To date" />
				{/if}

				<div class="ml-auto flex items-center gap-2">
					<div class="inline-flex rounded-lg border border-border p-0.5">
						<button
							type="button"
							class={cn(
								'rounded-md px-2.5 py-1 text-xs font-medium transition-colors',
								sortOrder === 'newest' ? 'bg-primary text-primary-foreground' : 'text-muted-foreground hover:bg-accent'
							)}
							aria-pressed={sortOrder === 'newest'}
							onclick={() => (sortOrder = 'newest')}
						>
							Newest first
						</button>
						<button
							type="button"
							class={cn(
								'rounded-md px-2.5 py-1 text-xs font-medium transition-colors',
								sortOrder === 'oldest' ? 'bg-primary text-primary-foreground' : 'text-muted-foreground hover:bg-accent'
							)}
							aria-pressed={sortOrder === 'oldest'}
							onclick={() => (sortOrder = 'oldest')}
						>
							Oldest first
						</button>
					</div>
					<span class="text-[11.5px] text-muted-foreground">{filteredSessions().length} shown</span>
				</div>
				{#if statusFilter === 'scheduled'}
					<p class="w-full text-xs text-muted-foreground">
						Scheduled sessions re-run automatically every N hours (see per-session “next run”).
					</p>
				{/if}
			</div>

			<div class="border-b border-border px-4 py-4">
				<AsyncState loading={!loaded} {error} retry={loadAll}>
					{#if compare}
						<div class="mb-4 rounded-lg border border-primary bg-card p-3">
							<h3 class="text-sm font-semibold">Session comparison</h3>
							{#each compareIds as cid (cid)}
								{@const idx = compareIds.indexOf(cid)}
								<p class="mt-1 text-xs text-muted-foreground">
									<b class="text-foreground">{compare[idx === 0 ? 'a' : 'b']?.title}</b>
									— {compare[idx === 0 ? 'a' : 'b']?.status} · {compare[idx === 0 ? 'a' : 'b']?.provider}
								</p>
							{/each}
							{#if compare.a?.report && compare.b?.report}
								<div class="mt-2 grid gap-3 lg:grid-cols-2">
									<div class="rounded-md border border-border bg-muted/30 p-3">
										<ScrollArea class="max-h-96">
											<div class="pr-3"><Markdown content={reportText(compare.a.report)} compact /></div>
										</ScrollArea>
									</div>
									<div class="rounded-md border border-border bg-muted/30 p-3">
										<ScrollArea class="max-h-96">
											<div class="pr-3"><Markdown content={reportText(compare.b.report)} compact /></div>
										</ScrollArea>
									</div>
								</div>
							{:else if !compare.a?.report || !compare.b?.report}
								<p class="mt-2 text-xs text-muted-foreground">
									Both sessions need a finished report to compare.
								</p>
							{/if}
						</div>
					{/if}

					{#if !sessions.length}
						<EmptyState
							title="No research sessions yet"
							description="Write a one-line brief and start your first session."
						/>
					{:else if !filteredSessions().length}
						<EmptyState
							title="No sessions match this filter"
							description="Try a different status filter."
						/>
					{:else}
						<div class="flex flex-col gap-3">
							{#each filteredSessions() as s (s.id)}
								{@const busy = s.status === 'running' || s.status === 'queued'}
								<div
									class={cn(
										'rounded-lg border bg-card transition-colors',
										selId === s.id ? 'border-primary ring-1 ring-primary/25' : 'border-border hover:border-primary/60'
									)}
								>
									<div class="flex flex-wrap items-center gap-3 px-4 py-3">
										<Checkbox
											checked={compareIds.includes(s.id)}
											onCheckedChange={() => toggleCompare(s)}
											aria-label="Select {s.title} for comparison"
										/>
										<button
											type="button"
											class="min-w-[200px] flex-1 rounded-md text-left outline-none focus-visible:ring-3 focus-visible:ring-ring/50"
											onclick={() => viewDetail(s.id)}
										>
											<span class="block text-[15px] font-semibold">{s.title}</span>
											<span class="tnum block text-[11.5px] text-muted-foreground">{fmtDate(s.created_at)}</span>
										</button>
										<div class="flex flex-wrap items-center gap-1.5">
											{#if busy}<span class="size-2 animate-pulse rounded-full bg-primary"></span>{/if}
											<StatusBadge tone={statusTone(s.status)}>{s.status}</StatusBadge>
											<StatusBadge tone="muted">{s.runs} experiments</StatusBadge>
											{#if nextRunLabel(s)}
												<span class="text-[11px] text-info">{nextRunLabel(s)}</span>
											{/if}
										</div>
										<div class="flex flex-wrap items-center gap-1.5">
											<Button
												variant="outline"
												size="sm"
												onclick={() => rerun(s.id)}
												title="Re-run this session"
											>
												↻ Re-run
											</Button>
											<Button
												variant="destructive"
												size="sm"
												onclick={() => deleteSession(s.id)}
												title="Delete this session"
											>
												✕ Delete
											</Button>
										</div>
									</div>
									<button
										type="button"
										class="block w-full border-t border-border px-4 py-3 text-left outline-none focus-visible:ring-3 focus-visible:ring-ring/50"
										onclick={() => viewDetail(s.id)}
									>
										{#if busy}
											<div class="flex items-center gap-2">
												<span class="relative block h-0.5 w-full overflow-hidden rounded-full bg-border">
													<span class="absolute inset-y-0 w-2/5 animate-pulse rounded-full bg-primary"></span>
												</span>
												<span class="shrink-0 text-xs text-muted-foreground">working…</span>
											</div>
										{:else}
											<span
												class={cn(
													'line-clamp-2 block min-h-10 text-[13px] leading-relaxed',
													s.report_preview ? 'text-muted-foreground' : 'italic text-muted-foreground'
												)}
											>
												{s.report_preview || 'No report produced for this session yet.'}
											</span>
										{/if}
										<span class="mt-1 inline-block text-xs font-semibold text-primary">View details →</span>
									</button>
								</div>
							{/each}
						</div>
					{/if}
				</AsyncState>
			</div>
		</SectionCard>

		{#if selId}
			<SectionCard title="Session detail" class="scroll-mt-4">
				{#snippet actions()}
					{#if detail && (detail.status === 'running' || detail.status === 'queued')}
						<StatusBadge tone="info">running</StatusBadge>
					{/if}
					{#if detail}
						<code class="tnum text-[11px] text-muted-foreground" title="Session ID — cite this when referencing the research">
							{detail.id}
						</code>
						<StatusBadge tone="muted">{detail.provider}</StatusBadge>
						{#if detail.prompt_id}
							<a
								class="text-[11px] text-primary hover:underline"
								href={`/prompts?template=${detail.prompt_id}&version=${detail.prompt_version || 0}`}
								title="The prompt version that produced this report — open it in Prompt Studio"
							>
								{detail.prompt_id} v{detail.prompt_version || 0}
							</a>
						{/if}
						{#if detail.plan_id}
							<a class="text-xs text-primary hover:underline" href={`/plans/${detail.plan_id}`}>view plan →</a>
						{/if}

						<Button variant="outline" size="sm" onclick={runDiagnose} disabled={diagnosing}>
							{diagnosing ? 'Diagnosing...' : 'Diagnose'}
						</Button>
						<div class="inline-flex rounded-lg border border-border p-0.5">
							<button
								type="button"
								class={cn(
									'rounded-md px-2.5 py-1 text-xs font-medium transition-colors',
									detailView === 'classic' ? 'bg-primary text-primary-foreground' : 'text-muted-foreground hover:bg-accent'
								)}
								aria-pressed={detailView === 'classic'}
								onclick={() => switchView('classic')}
							>
								Classic
							</button>
							<button
								type="button"
								class={cn(
									'rounded-md px-2.5 py-1 text-xs font-medium transition-colors',
									detailView === 'console' ? 'bg-primary text-primary-foreground' : 'text-muted-foreground hover:bg-accent'
								)}
								aria-pressed={detailView === 'console'}
								onclick={() => switchView('console')}
								title="The full audited harness: exact prompts, requests and responses"
							>
								Console
							</button>
						</div>
					{/if}
				{/snippet}

				<div id="session-detail">
				{#if detail}
					{#if detail.status === 'awaiting_approval' && detail.pending}
						<div class="mb-4 rounded-lg border border-warn/40 bg-warn/10 px-3.5 py-3">
							<div class="text-[13px] font-semibold text-warn">Awaiting your approval</div>
							<p class="mt-1 text-xs leading-relaxed text-muted-foreground">
								The agent wants to run <code class="rounded bg-muted px-1 py-0.5">{detail.pending.name}</code>
								with args <code class="rounded bg-muted px-1 py-0.5">{JSON.stringify(detail.pending.args)}</code>
								— {(detail.pending.reason || 'expensive tool')}. Approve to continue, or reject to skip it and let
								the agent pick a cheaper experiment.
							</p>
							<div class="mt-2 flex items-center gap-2">
								<Button size="sm" onclick={() => resolveGate('approve')} disabled={gating}>Approve</Button>
								<Button variant="outline" size="sm" onclick={() => resolveGate('reject')} disabled={gating}>
									Reject
								</Button>
							</div>
						</div>
					{/if}

					{#if diagnoseError}
						<div class="mb-4 rounded-lg border border-destructive/40 bg-destructive/10 px-3.5 py-2 text-xs text-destructive">
							{diagnoseError}
						</div>
					{/if}
					{#if diagnosis}
						<div class="mb-4 rounded-lg border px-3.5 py-3">
							<div class="flex flex-wrap items-center gap-2">
								<span class="text-[13px] font-semibold">Diagnosis</span>
								<StatusBadge tone={diagnosis.ok ? 'warn' : 'loss'}>
									{diagnosis.ok ? 'explained' : 'unavailable'}
								</StatusBadge>
								<button
									type="button"
									class="ml-auto text-xs text-muted-foreground hover:underline"
									onclick={() => (diagnosis = null)}
								>
									Close
								</button>
							</div>
							<p class="mt-2 text-[13px] leading-relaxed">{diagnosis.verdict || diagnosis.error || 'No verdict.'}</p>
							{#if diagnosis.causes?.length}
								<ul class="mt-2 space-y-1 text-xs text-muted-foreground">
									{#each diagnosis.causes as cause, i (i)}
										<li>· {typeof cause === 'string' ? cause : cause.message || JSON.stringify(cause)}</li>
									{/each}
								</ul>
							{/if}
							{#if diagnosis.evidence?.failing_calls?.length}
								<p class="mt-2 text-xs text-muted-foreground">
									{diagnosis.evidence.failing_calls.length} failing model call(s) —
									see the Console view for the exact prompts and responses.
								</p>
							{/if}
							<details class="mt-2">
								<summary class="cursor-pointer text-xs text-muted-foreground">Full diagnosis</summary>
								<pre class="mt-2 max-h-80 overflow-auto rounded bg-muted/40 p-2 text-[11px] leading-relaxed">{JSON.stringify(diagnosis, null, 2)}</pre>
							</details>
						</div>
					{/if}

					{#if detailView === 'console'}
						<!-- ============ THE AUDITED CONSOLE (features #91/#93) ============ -->
						<div class="space-y-4">
							<p class="max-w-[90ch] text-xs leading-relaxed text-muted-foreground">
								Everything this run actually sent and received, read from the audit ledger —
								untruncated, in order, with the prompt version that produced each turn. The
								<i>Classic</i> view shows the same session as stored.
							</p>

							{#if consoleData?.cost}
								<div class="flex flex-wrap items-center gap-2">
									<StatusBadge tone="muted">{consoleData.cost.calls} calls</StatusBadge>
									<StatusBadge tone="muted">{consoleData.cost.tokens_total} tokens</StatusBadge>
									<StatusBadge tone="muted">${consoleData.cost.cost_usd}</StatusBadge>
									{#each Object.entries(consoleData.cost.by_model || {}) as [m, v] (m)}
										<StatusBadge tone="info">{m}: {v.calls}</StatusBadge>
									{/each}
								</div>
							{/if}

							{#if consoleLoading}
								<p class="text-sm text-muted-foreground" aria-busy="true">Loading the ledger…</p>
							{:else if consoleError}
								<div class="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs text-destructive">
									{consoleError}
								</div>
							{:else if !consoleData?.has_ledger}
								<div class="rounded-lg border border-border bg-muted/20 px-4 py-6 text-center">
									<p class="text-sm font-medium">No ledger rows for this session</p>
									<p class="mx-auto mt-1 max-w-[60ch] text-xs leading-relaxed text-muted-foreground">
										This session ran before audit recording existed, or recording was switched
										off (<code>AXIOM_AUDIT_ENABLED=0</code>). The stored session — tool history,
										report, evidence — is still complete in the Classic view.
									</p>
								</div>
							{:else}
								<div class="flex flex-col gap-2">
									{#each consoleData.turns || [] as t, i (i)}
										{@const isOpen = consoleOpen.has(i)}
										{#if t.kind === 'system'}
											<div class="rounded-md border border-warn/35 bg-warn/5 px-3 py-2.5">
												<div class="flex flex-wrap items-center gap-2">
													<StatusBadge tone="warn">system prompt</StatusBadge>
													{#if t.prompt_id}
														<a
															class="tnum text-[11px] text-primary hover:underline"
															href={`/prompts?template=${t.prompt_id}&version=${t.prompt_version || 0}`}
														>
															{t.prompt_id} v{t.prompt_version || 0} →
														</a>
													{/if}
													<span class="tnum text-[11px] text-muted-foreground">
														sha {t.system_sha?.slice(0, 8)}
													</span>
													<span class="ml-auto text-[11px] text-muted-foreground">
														{t.model} · {t.provider}
													</span>
												</div>
												<pre class="mt-1.5 max-h-72 overflow-auto text-[11px] whitespace-pre-wrap break-words">{t.text}</pre>
											</div>
										{:else if t.kind === 'decision'}
											<div class="rounded-md border border-border bg-secondary px-3 py-2">
												<div class="flex flex-wrap items-center gap-2">
													<StatusBadge tone="info">decision · {t.decision_kind}</StatusBadge>
													<b class="text-xs">{t.subject}</b>
													{#if t.side}<span class="text-[11px] text-muted-foreground">{t.side}</span>{/if}
													{#if t.risk_score != null}
														<StatusBadge tone="muted">risk {t.risk_score}/10</StatusBadge>
													{/if}
													{#if t.outcome}
														<StatusBadge tone={t.outcome === 'hit' ? 'gain' : 'loss'}>{t.outcome}</StatusBadge>
													{/if}
												</div>
												{#if t.reason}
													<p class="mt-1 text-[11px] leading-relaxed text-muted-foreground">{t.reason}</p>
												{/if}
											</div>
										{:else if t.kind === 'tool'}
											<button
												type="button"
												class="rounded-md border border-border bg-card px-3 py-2 text-left transition-colors hover:bg-accent/50"
												aria-expanded={isOpen}
												onclick={() => toggleConsole(i)}
											>
												<div class="flex flex-wrap items-center gap-2">
													<StatusBadge tone={t.ok ? 'gain' : 'loss'}>{t.tool}</StatusBadge>
													<span class="text-[11px] text-muted-foreground">
														{isOpen ? '▾' : '▸'} {fmtMs(Number(t.duration_s || 0) * 1000)}
													</span>
													{#if t.shared_from}
														<span class="text-[11px] text-muted-foreground">shared from {t.shared_from}</span>
													{/if}
													<span class="tnum ml-auto text-[10px] text-muted-foreground">{t.step_id}</span>
												</div>
												{#if isOpen}
													<pre class="tnum mt-1.5 max-h-72 overflow-auto text-[11px] whitespace-pre-wrap break-words">{pretty(
														t.args
													)}

{String(t.summary || '')}</pre>
												{/if}
											</button>
										{:else if t.kind === 'llm'}
											<div class="rounded-md border border-border border-l-2 border-l-primary bg-card px-3 py-2">
												<div class="flex flex-wrap items-center gap-2">
													<StatusBadge tone="info">{t.role || 'llm'}</StatusBadge>
													{#if t.round}<span class="tnum text-[11px] text-muted-foreground">round {t.round}</span>{/if}
													{#if t.attempt > 1}
														<StatusBadge tone="warn">attempt {t.attempt}</StatusBadge>
													{/if}
													<StatusBadge tone={t.ok ? 'gain' : 'loss'}>{t.status || 'ERR'}</StatusBadge>
													<span class="tnum text-[11px] text-muted-foreground">
														{t.tokens_total} tok · {fmtMs(t.duration_ms)} · ${t.cost_usd}
													</span>
													<Button
														variant="link"
														size="xs"
														class="ml-auto"
														onclick={() => openCall(t.call_id)}
													>
														raw request/response
													</Button>
												</div>
												{#if t.tool_names?.length}
													<div class="mt-1 flex flex-wrap items-center gap-1">
														<span class="text-[10px] uppercase tracking-wider text-muted-foreground">asked for</span>
														{#each t.tool_names as n (n)}<StatusBadge tone="muted">{n}</StatusBadge>{/each}
													</div>
												{/if}
												{#if t.response_text}
													<pre class="mt-1.5 max-h-96 overflow-auto text-[11px] whitespace-pre-wrap break-words">{t.response_text}</pre>
												{/if}
												{#if t.error}
													<p class="mt-1 text-[11px] text-destructive">{t.error}</p>
												{/if}
											</div>
										{:else if t.kind === 'user'}
											<div class="rounded-md border border-border bg-secondary px-3 py-2">
												<StatusBadge tone="muted">brief</StatusBadge>
												<pre class="mt-1.5 max-h-72 overflow-auto text-[11px] whitespace-pre-wrap break-words">{t.text}</pre>
											</div>
										{:else if t.kind === 'assistant'}
											<div class="rounded-md border border-border bg-muted/30 px-3 py-2">
												<StatusBadge tone="muted">assistant</StatusBadge>
												<pre class="mt-1.5 max-h-72 overflow-auto text-[11px] whitespace-pre-wrap break-words">{t.text}</pre>
											</div>
										{/if}
									{/each}
								</div>

								{#if consoleData.inspected}
									<div class="rounded-lg border border-primary/40 bg-card p-3">
										<div class="flex flex-wrap items-center gap-2">
											<b class="text-sm">Raw call {consoleData.inspected.id}</b>
											<StatusBadge tone="muted">{consoleData.inspected.model}</StatusBadge>
											<Button variant="ghost" size="xs" class="ml-auto"
												onclick={() => (consoleData = { ...consoleData, inspected: null })}>
												Close
											</Button>
										</div>
										<div class="mt-2 grid gap-2 lg:grid-cols-2">
											<div>
												<div class="text-[11px] uppercase tracking-wider text-muted-foreground">Request</div>
												<pre class="tnum mt-1 max-h-80 overflow-auto rounded-md border border-border bg-muted/30 p-2 text-[11px] whitespace-pre-wrap break-words">{pretty(
													consoleData.inspected.request
												)}</pre>
											</div>
											<div>
												<div class="text-[11px] uppercase tracking-wider text-muted-foreground">Response</div>
												<pre class="tnum mt-1 max-h-80 overflow-auto rounded-md border border-border bg-muted/30 p-2 text-[11px] whitespace-pre-wrap break-words">{pretty(
													consoleData.inspected.response
												)}</pre>
											</div>
										</div>
									</div>
								{/if}
							{/if}
						</div>
					{:else}
					<div class="grid gap-4 lg:grid-cols-2">
						<div class="min-w-0 space-y-4">
							<div>
								<h3 class="mb-2 text-sm font-semibold">Tool history</h3>
								<ScrollArea class="max-h-[420px]">
									<div class="flex flex-col gap-2 pr-3">
										{#each (detail.steps || []) as st (st.time)}
											<div class="rounded-md border border-border bg-muted/30 px-3 py-2">
												<div class="flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
													<StatusBadge tone="info">{st.tool}</StatusBadge>
													<StatusBadge tone={st.ok ? 'gain' : 'loss'}>{st.ok ? 'OK' : 'ERROR'}</StatusBadge>
													<span class="tnum">{fmtNum(st.duration_s)}s</span>
												</div>
												<div class="tnum mt-1 break-words text-[11px] text-muted-foreground">
													{JSON.stringify(st.args)}
												</div>
												{#if st.step_id}
													<code
														class="tnum mt-1 inline-block text-[10px] text-info"
														title="Stable step ID — cited by trade-plan evidence links"
													>
														{st.step_id}
													</code>
												{/if}
											</div>
										{/each}
									</div>
								</ScrollArea>
							</div>

							{#if errorEvents.length || rateLimitEvents.length || debateEvents.length || triadEvents.length}
								<Accordion type="multiple" class="rounded-lg border border-border px-3">
									{#if errorEvents.length}
										<AccordionItem value="errors">
											<AccordionTrigger>Errors ({errorEvents.length})</AccordionTrigger>
											<AccordionContent>
												<div class="flex flex-col gap-1.5">
													{#each errorEvents as e (e.ts)}
														<div class="rounded-md border border-destructive/35 bg-destructive/5 px-2.5 py-2 text-xs text-destructive">
															<b>{e.message}</b>
														</div>
													{/each}
												</div>
											</AccordionContent>
										</AccordionItem>
									{/if}
									{#if rateLimitEvents.length}
										<AccordionItem value="ratelimits">
											<AccordionTrigger>Rate limits ({rateLimitEvents.length})</AccordionTrigger>
											<AccordionContent>
												<div class="flex flex-col gap-1.5">
													{#each rateLimitEvents as e (e.ts)}
														<div class="rounded-md border border-warn/40 bg-warn/10 px-2.5 py-2 text-xs text-warn">
															{e.message}
														</div>
													{/each}
												</div>
											</AccordionContent>
										</AccordionItem>
									{/if}
									{#if debateEvents.length}
										<AccordionItem value="debate">
											<AccordionTrigger>Debate ({debateEvents.length})</AccordionTrigger>
											<AccordionContent>
												<div class="flex flex-col gap-1.5">
													{#each debateEvents as e (e.ts)}
														<div class="flex items-start gap-2 rounded-md border border-border bg-muted/30 px-2.5 py-2 text-xs">
															<StatusBadge tone="info">debate</StatusBadge>
															<span class="text-muted-foreground">{e.message}</span>
														</div>
													{/each}
												</div>
											</AccordionContent>
										</AccordionItem>
									{/if}
									{#if triadEvents.length}
										<AccordionItem value="triad">
											<AccordionTrigger>Risk triad ({triadEvents.length})</AccordionTrigger>
											<AccordionContent>
												<div class="flex flex-col gap-1.5">
													{#each triadEvents as e (e.ts)}
														<div class="flex items-start gap-2 rounded-md border border-warn/30 bg-warn/5 px-2.5 py-2 text-xs">
															<StatusBadge tone="warn">triad</StatusBadge>
															<span class="text-muted-foreground">{e.message}</span>
														</div>
													{/each}
												</div>
											</AccordionContent>
										</AccordionItem>
									{/if}
								</Accordion>
							{/if}

							<Collapsible bind:open={showReplay}>
								<div class="flex items-center justify-between gap-3">
									<h3 class="text-sm font-semibold">Conversation</h3>
									<CollapsibleTrigger>
										{#snippet child({ props })}
											<Button variant="outline" size="sm" {...props}>
												{showReplay ? 'Hide' : 'Show'}
											</Button>
										{/snippet}
									</CollapsibleTrigger>
								</div>
								<p class="mt-1 text-xs text-muted-foreground">
									What the model actually saw each turn — the brief, tool calls (as cards) and results
									(collapsible).
								</p>
								<CollapsibleContent>
									<ScrollArea class="mt-2 max-h-[520px]">
										<div class="flex flex-col gap-1.5 pr-3">
											{#if (detail.replay || []).length}
												{#each detail.replay as m, i (m.ts || m.role + i)}
													{@const parsed = parseReplayMsg(m)}
													{#if parsed.kind === 'tool'}
														<div class="rounded-md border border-border bg-muted/30 px-2.5 py-2 text-xs">
															<div class="flex items-center gap-2">
																<StatusBadge tone="info">tool</StatusBadge>
																<b>{parsed.name}</b>
																<Button
																	variant="ghost"
																	size="xs"
																	class="ml-auto"
																	aria-expanded={openTurns.has(i)}
																	onclick={() => toggleOpen(i)}
																>
																	{openTurns.has(i) ? '▾ hide args' : '▸ args'}
																</Button>
															</div>
															{#if openTurns.has(i)}
																<pre class="mt-1.5 max-h-52 overflow-auto whitespace-pre-wrap break-words text-[11px] text-muted-foreground">{parsed.argsJson}</pre>
															{/if}
														</div>
													{:else if parsed.kind === 'result'}
														<Button
															variant="outline"
															size="sm"
															class="w-full justify-start text-left font-normal"
															aria-expanded={openTurns.has(i)}
															onclick={() => toggleOpen(i)}
														>
															<StatusBadge tone="gain">result</StatusBadge>
															<span class="truncate text-muted-foreground">{parsed.preview}</span>
														</Button>
													{:else if parsed.kind === 'user'}
														<div class="rounded-md border border-border border-l-2 border-l-primary bg-secondary px-2.5 py-2 text-xs">
															<StatusBadge tone="info">brief</StatusBadge>
															<div class="mt-1 max-h-56 overflow-auto whitespace-pre-wrap break-words">{parsed.text}</div>
														</div>
													{:else}
														<div class="text-[11px] text-muted-foreground">[{parsed.kind} message]</div>
													{/if}
												{/each}
											{:else}
												<p class="text-xs text-muted-foreground">
													No replay available for this session (pre-conversation-replay run).
												</p>
											{/if}
										</div>
									</ScrollArea>
								</CollapsibleContent>
							</Collapsible>
						</div>

						<div class="min-w-0 space-y-4">
							{#if evidence?.coverage?.check === 'warn'}
								<div class="rounded-lg border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs text-destructive">
									Evidence check (auto): no evidence trail for {(evidence.coverage.missing || []).join(', ')}
								</div>
							{/if}

							{#if evidence?.trails?.length || (evidence?.coverage && (detail.trade_plan || []).length)}
								<div>
									<h3 class="flex flex-wrap items-center gap-2 text-sm font-semibold">
										Evidence
										<StatusBadge tone="muted">
											{evidence.coverage?.trailed?.length ?? 0}/{(detail.trade_plan || []).length} trailed
										</StatusBadge>
										<StatusBadge tone={evidence.coverage?.check === 'pass' ? 'gain' : 'warn'}>
											{evidence.coverage?.check || '—'} · {Math.round((evidence.coverage?.coverage_pct ?? 0) * 100)}%
										</StatusBadge>
									</h3>
									<div class="mt-2 flex flex-col gap-2">
										{#each (evidence.trails || []) as tr (tr.ticker)}
											<EvidenceCard trail={tr} />
										{/each}
										{#each (evidence.coverage?.missing || []) as sym (sym)}
											<EvidenceCard trail={null} ticker={sym} />
										{/each}
									</div>
								</div>
							{/if}

							{#if (detail.trade_plan || []).length}
								<div>
									<h3 class="mb-2 text-sm font-semibold">
										Today's trade plan ({detail.trade_plan.length} ideas)
									</h3>
									<div class="flex flex-col gap-2.5">
										{#each detail.trade_plan as t, i (i)}
											<TradeTicket {t} />
										{/each}
									</div>
								</div>
							{/if}

							<div>
								<h3 class="mb-2 flex flex-wrap items-center gap-2 text-sm font-semibold">
									Report
									{#if detail.report}
										<span class="text-xs font-normal text-muted-foreground">
											{fmtNum(reportStats.words, 0)} words · {reportStats.minutes} min read
										</span>
									{/if}
									{#if detail.report}
										<Button variant="outline" size="sm" onclick={() => downloadReport(detail)}>Download .md</Button>
										<Button variant="outline" size="sm" onclick={() => copyReport(detail)}>Copy</Button>
										<Button variant="outline" size="sm" onclick={() => shareReport(detail)} disabled={sharing}>
											Share link
										</Button>
										<Button variant="outline" size="sm" onclick={() => (teachOpen = true)}>Teach</Button>
									{/if}
								</h3>
								<TeachSheet
									open={teachOpen}
									sessionId={detail?.id || ''}
									presetSymbols={detail?.brief?.symbols || []}
									onSubmit={handleTeach}
									onClose={() => (teachOpen = false)}
								/>
								{#if detail.report}
									<div class="rounded-lg border border-border bg-muted/20 px-4 py-3">
										<div class="mx-auto max-w-[72ch]">
											<Markdown content={reportText(detail.report)} />
										</div>
									</div>
								{:else}
									<p class="text-xs text-muted-foreground">No report yet.</p>
								{/if}
							</div>

							{#if detail.lint}
								<div>
									<h3 class="flex flex-wrap items-center gap-2 text-sm font-semibold">
										Evidence check (tool-grounded numbers)
										<StatusBadge tone={evidenceTone(detail.lint)}>{evidenceBadge(detail.lint)}</StatusBadge>
									</h3>
									{#if detail.lint.grounded_share != null}
										<p class="mt-1.5 max-w-[72ch] text-xs text-muted-foreground">
											{Math.round(detail.lint.grounded_share * 100)}% of the report's numbers trace to tool results.
											{detail.lint.verdict}
										</p>
									{/if}
									{#if (detail.lint.ungrounded || []).length}
										<div class="mt-2 rounded-md border border-warn/30 bg-warn/5 px-3 py-2 text-xs">
											<b class="text-warn">
												Numbers not found in tool results ({detail.lint.ungrounded_count})
											</b>
											<ul class="mt-1.5 list-disc pl-4 text-muted-foreground">
												{#each detail.lint.ungrounded.slice(0, 12) as u (u.number + u.context)}
													<li class="tnum">{u.number} — “…{u.context}…”</li>
												{/each}
											</ul>
										</div>
									{/if}
								</div>
							{/if}

							{#if detail.critique}
								<div>
									<h3 class="flex flex-wrap items-center gap-2 text-sm font-semibold">
										Critic pass (Risk &amp; Caveats)
										{#if detail.critique.score != null}
											<StatusBadge tone={detail.critique.score >= 7 ? 'gain' : detail.critique.score >= 4 ? 'warn' : 'loss'}>
												score {detail.critique.score}/10
											</StatusBadge>
										{/if}
										<StatusBadge tone="muted">{fmtNum(detail.critique.duration_s, 0)}s</StatusBadge>
									</h3>
									{#if detail.critique.error}
										<div class="mt-2 rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs text-destructive">
											Critic failed: {detail.critique.error}
										</div>
									{/if}
									{#if detail.critique.verdict}
										<p class="mt-1.5 max-w-[72ch] text-xs italic text-muted-foreground">{detail.critique.verdict}</p>
									{/if}
									<div class="mt-2 grid gap-3 sm:grid-cols-2">
										<div>
											<h4 class="mb-1 text-xs font-semibold text-loss">Risks</h4>
											<ul class="list-disc pl-4 text-xs leading-relaxed text-muted-foreground">
												{#each (detail.critique.risks || []) as r (r)}
													<li>{r}</li>
												{/each}
											</ul>
										</div>
										<div>
											<h4 class="mb-1 text-xs font-semibold text-warn">Caveats</h4>
											<ul class="list-disc pl-4 text-xs leading-relaxed text-muted-foreground">
												{#each (detail.critique.caveats || []) as c (c)}
													<li>{c}</li>
												{/each}
											</ul>
										</div>
									</div>
									{#if (detail.critique.strengths || []).length}
										<h4 class="mt-2.5 mb-1 text-xs font-semibold text-gain">Strengths the critic accepted</h4>
										<ul class="list-disc pl-4 text-xs leading-relaxed text-muted-foreground">
											{#each detail.critique.strengths as s (s)}
												<li>{s}</li>
											{/each}
										</ul>
									{/if}
								</div>
							{/if}
						</div>
					</div>

					{#if evidence && (evidence.steps.length || evidence.ideas.length)}
						<div class="mt-4 border-t border-border pt-3">
							<h3 class="flex flex-wrap items-center gap-2 text-sm font-semibold">
								Evidence trail
								<StatusBadge tone="muted">{evidence.n_steps} steps</StatusBadge>
								<Button
									variant="outline"
									size="sm"
									class="ml-auto"
									onclick={() => (showEvidence = !showEvidence)}
								>
									{showEvidence ? 'Hide' : 'Show'}
								</Button>
							</h3>
							{#if showEvidence}
								<p class="mt-1.5 max-w-[72ch] text-xs text-muted-foreground">
									Every tool step this session ran, with stable IDs and the sources it used — click a step to
									expand its result. Trade-plan ideas link back to the steps that support them.
								</p>
								<div class="mt-2">
									<EvidenceTrail evidence={evidence} />
								</div>
							{/if}
						</div>
					{/if}
					{/if}
				{:else}
					<p class="text-sm text-muted-foreground" aria-busy="true">Loading session…</p>
				{/if}
				</div>
			</SectionCard>
		{/if}
	</div>
</div>

