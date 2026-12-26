<script>
	import { onDestroy, onMount } from 'svelte';
	import { toast } from 'svelte-sonner';
	import { api } from '$lib/api';
	import { fmtNum } from '$lib/format';
	import { cn } from '$lib/utils.js';
	import TeachSheet from '$lib/components/TeachSheet.svelte';

	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';

	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Textarea } from '$lib/components/ui/textarea/index.js';
	import { ScrollArea } from '$lib/components/ui/scroll-area/index.js';
	import { Checkbox } from '$lib/components/ui/checkbox/index.js';
	import {
		Table,
		TableBody,
		TableCell,
		TableHead,
		TableHeader,
		TableRow
	} from '$lib/components/ui/table/index.js';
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

	let providers = $state({});
	let defaultModels = $state({});
	let loadingMeta = $state(true);
	let error = $state('');
	let info = $state('');

	// brief
	let title = $state('Panel research');
	let objective = $state('Is gold a buy? Compare momentum vs mean-reversion on GLD.');
	let symbols = $state('GLD,SPY');
	let strategies = $state('sma_cross,rsi');
	let context = $state('');

	// panel
	let mode = $state('consensus');
	let maxRounds = $state(10);
	let members = $state([]);
	let presets = $state([]);
	let presetName = $state('');
	let diversify = $state(true);
	let maxConcurrency = $state(4);

	// moderator / synthesizer selection
	let modMode = $state('auto'); // auto | member | separate | none
	let modMemberIdx = $state(0);
	let modProvider = $state('gemini');
	let modModel = $state('');
	let modBaseUrl = $state('');
	let modApiKey = $state('');

	// recent panels + local model suggestions
	let recentPanels = $state([]);
	let localModels = $state([]);

	// brief-source: run a panel to validate a saved morning/weekly brief's ideas
	let briefPlans = $state([]);
	let selectedPlan = $state('');
	let briefLoaded = $state(null);

	async function loadBriefs() {
		try {
			const r = await api.plans.list();
			briefPlans = (r.plans || []).filter((p) => (p.n_ideas || 0) >= 1);
		} catch (e) {
			briefPlans = [];
		}
	}

	function ideasText(ideas) {
		return (ideas || [])
			.map(
				(i, n) =>
					`${n + 1}. ${(i.side || '').toUpperCase()} ${i.symbol || ''}${i.instrument ? ' (' + i.instrument + ')' : ''}` +
					` — entry ${i.entry ?? '?'} · stop ${i.stop ?? '?'} · target ${i.target ?? '?'}` +
					(i.confidence ? ` · conf ${i.confidence}` : '') +
					(i.rationale ? ` · ${i.rationale}` : '')
			)
			.join('\n');
	}

	async function loadBriefIntoPanel() {
		error = '';
		if (!selectedPlan) {
			error = 'Pick a brief from the list first.';
			return;
		}
		try {
			const plan = await api.plans.get(selectedPlan);
			const ideas = plan.trade_plan || [];
			if (!ideas.length) {
				error = 'That brief has no trade ideas to validate.';
				return;
			}
			const syms = [
				...new Set([
					...(ideas.map((i) => i.symbol).filter(Boolean)),
					...(plan.symbol ? plan.symbol.split(',').map((s) => s.trim()).filter(Boolean) : [])
				])
			].map((s) => s.toUpperCase());
			const original = (plan.market_report || plan.report || '').split('\n')[0] || '';
			title = `Panel on ${plan.date} ${plan.kind || 'brief'}: ${plan.title || 'research'}`;
			objective =
				`This panel must CRITICALLY EVALUATE the ${plan.kind || 'research'} brief from ${plan.date} ("${plan.title}"). ` +
				`The analyst proposed ${ideas.length} trade idea(s). For EACH idea, run real backtests / tools to verify the edge, ` +
				`and give a per-idea verdict — KEEP / ADJUST (with a new entry/stop/target) / DROP — plus an overall panel ` +
				`recommendation. Validate or refute the brief's numbers; do not just restate them.`;
			symbols = syms.join(',');
			strategies = 'sma_cross,rsi,ema_cross';
			context =
				`Original brief: ${original}\n\nTrade ideas to validate:\n${ideasText(ideas)}\n\n` +
				`Do not trust the brief's numbers — recompute them from the tools.`;
			briefLoaded = { id: plan.id, date: plan.date, title: plan.title, n: ideas.length };
			info = `Loaded brief ${plan.date} "${plan.title}" (${ideas.length} ideas) into the panel. Run Panel to validate it.`;
			toast.success(info);
		} catch (e) {
			error = e.message;
		}
	}

	async function loadLocalModels(provider, baseUrl) {
		try {
			const r = await api.agent.models(provider, baseUrl || '');
			localModels = r.models || [];
		} catch (e) {
			localModels = [];
		}
	}

	async function loadRecent() {
		try {
			const r = await api.agent.sessions();
			recentPanels = (r.sessions || []).filter((s) => s.kind === 'panel');
		} catch (e) {
			/* non-fatal */
		}
	}

	async function openPanel(sid) {
		error = '';
		try {
			run = await api.agent.get(sid);
			runId = sid;
		} catch (e) {
			error = e.message;
		}
	}

	function fmtPanelDate(ts) {
		if (!ts) return '';
		const d = new Date(ts * 1000);
		const pad = (n) => String(n).padStart(2, '0');
		return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
	}

	function buildModerator() {
		if (modMode === 'member') return { mode: 'member', member_index: modMemberIdx };
		if (modMode === 'none') return { mode: 'none' };
		if (modMode === 'separate')
			return { mode: 'separate', provider: modProvider, model: modModel, base_url: modBaseUrl, api_key: modApiKey };
		return {}; // auto
	}

	function modSummary() {
		if (modMode === 'member') return `panelist #${modMemberIdx + 1} (double role)`;
		if (modMode === 'none') return 'deterministic aggregation (no LLM call)';
		if (modMode === 'separate') return `${modProvider}/${modModel || '?'}`;
		return 'auto (first real model)';
	}

	function newMember() {
		return {
			provider: 'lmstudio',
			model: defaultModels.lmstudio || '',
			base_url: '',
			api_key: '',
			role: 'researcher',
			label: '',
			temperature: 0.4
		};
	}

	function addMember() {
		members = [...members, newMember()];
	}

	function removeMember(i) {
		members.splice(i, 1);
		members = [...members];
	}

	function cloneMember(i) {
		const src = members[i];
		// blank perspective/temperature so the backend assigns a fresh angle + offset
		const copy = {
			...src,
			label: src.label ? `${src.label} #${i + 2}` : '',
			perspective: '',
			temperature: ''
		};
		members.splice(i + 1, 0, copy);
		members = [...members];
	}

	function memberLabel(m, i) {
		return m.label || `${m.provider}${m.model ? '/' + m.model : ''}${m.role && m.role !== 'researcher' ? ' (' + m.role + ')' : ''}` || `Member ${i + 1}`;
	}

	// results
	let runId = $state(null);
	let run = $state(null);
	let polling = $state(false);
	let confirmOpen = $state(false);
	let pendingLive = $state(true);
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

	async function runPanel() {
		error = '';
		info = '';
		run = null;
		if (members.length < 2) {
			error = 'Add at least 2 panel members.';
			return;
		}
		try {
			const summary = await api.agent.panel.run({
				title,
				objective,
				symbols: symbols.split(',').map((s) => s.trim().toUpperCase()).filter(Boolean),
				strategies: strategies.split(',').map((s) => s.trim()).filter(Boolean),
				panel: {
					mode,
					max_rounds: maxRounds,
					diversify,
					max_concurrency: maxConcurrency,
					members: members.map((m) => ({
						provider: m.provider,
						model: m.model,
						base_url: m.base_url,
						api_key: m.api_key,
						role: m.role,
						label: m.label,
						temperature: m.temperature
					})),
					moderator: buildModerator()
				},
				run: true
			});
			runId = summary.id;
			info = `Panel session ${runId} started — ${members.length} models researching in parallel.`;
			toast.info(info);
			poll();
		} catch (e) {
			error = e.message;
		}
	}

	let pollToken = 0;
	let destroyed = false;
	let pollTimer = null;

	onDestroy(() => {
		destroyed = true;
		pollToken++;
		if (pollTimer) clearTimeout(pollTimer);
	});

	function poll() {
		if (!runId) return;
		const token = ++pollToken;
		polling = true;
		const tick = async () => {
			if (token !== pollToken || destroyed) return;
			try {
				const s = await api.agent.get(runId);
				if (token !== pollToken || destroyed) return;
				run = s;
				if (s.status === 'done' || s.status === 'error') {
					polling = false;
					return;
				}
				pollTimer = setTimeout(tick, 3000);
			} catch (e) {
				if (token !== pollToken || destroyed) return;
				error = e.message;
				polling = false;
			}
		};
		tick();
	}

	async function loadPresets() {
		try {
			const r = await api.agent.panel.presets();
			presets = r.panels || [];
		} catch (e) {
			presets = []; // non-fatal — presets are a convenience, not required
		}
	}

	async function savePreset() {
		error = '';
		if (!presetName.trim()) {
			error = 'Give the preset a name.';
			return;
		}
		if (members.length < 1) {
			error = 'Add at least one member.';
			return;
		}
		try {
			await api.agent.panel.savePreset({ name: presetName.trim(), mode, max_rounds: maxRounds, diversify, max_concurrency: maxConcurrency, members, moderator: buildModerator() });
			presetName = '';
			await loadPresets();
			info = 'Panel preset saved.';
			toast.success(info);
		} catch (e) {
			error = e.message;
		}
	}

	async function loadPreset(p) {
		mode = p.mode || 'consensus';
		maxRounds = p.max_rounds || 10;
		diversify = p.diversify !== false;
		maxConcurrency = p.max_concurrency || 4;
		members = (p.members || []).map((m) => ({
			provider: m.provider,
			model: m.model || '',
			base_url: m.base_url || '',
			api_key: m.api_key || '',
			role: m.role || 'researcher',
			label: m.label || '',
			temperature: m.temperature ?? 0.4
		}));
		const mod = p.moderator || {};
		if (mod.mode === 'member') {
			modMode = 'member';
			modMemberIdx = mod.member_index ?? 0;
		} else if (mod.mode === 'none') {
			modMode = 'none';
		} else if (mod.mode === 'separate') {
			modMode = 'separate';
			modProvider = mod.provider || 'gemini';
			modModel = mod.model || '';
			modBaseUrl = mod.base_url || '';
			modApiKey = mod.api_key || '';
		} else {
			modMode = 'auto';
		}
		info = `Preset "${p.name}" loaded.`;
		toast.success(info);
	}

	async function delPreset(name) {
		try {
			await api.agent.panel.delPreset(name);
			await loadPresets();
		} catch (e) {
			error = e.message;
		}
	}

	/** A verdict is a direction: bull is gain, bear is loss, neutral is muted. */
	function verdictTone(bias) {
		const b = String(bias || '').toLowerCase();
		if (b === 'bull') return 'gain';
		if (b === 'bear') return 'loss';
		if (b === 'neutral') return 'muted';
		return 'info';
	}

	function sideTone(side) {
		return String(side || '').toLowerCase() === 'long' ? 'gain' : 'loss';
	}

	let execInfo = $state('');
	let execBusy = $state(false);
	let teachOpen = $state(false);

	async function handleTeach(payload) {
		const r = await api.agent.teach(payload);
		info = `Saved as teach #${r.id}`;
		toast.success(info);
	}

	function askExecuteConsensus(paper) {
		pendingLive = paper;
		confirmOpen = true;
	}

	async function executeConsensus() {
		const paper = pendingLive;
		error = '';
		execInfo = '';
		if (!runId) return;
		const label = paper ? 'PAPER' : 'LIVE';
		execBusy = true;
		try {
			const r = await api.alpaca.executePlan({ session_id: runId }, paper);
			const placed = (r.orders || []).filter((o) => o.placed);
			const skipped = (r.orders || []).filter((o) => !o.placed);
			execInfo = `${label}: placed ${placed.length}/${r.summary?.total}${r.dry_run ? ' (preview)' : ''}` +
				(placed.length ? ` — ${placed.map((o) => `${(o.side || o.action || '').toUpperCase()} ${o.qty} ${o.symbol}`).join(', ')}` : '') +
				(skipped.length ? ` | Skipped: ${skipped.map((o) => `${o.symbol} — ${o.error || o.reason}`).join('; ')}` : '');
		} catch (e) {
			error = e.message;
		} finally {
			execBusy = false;
		}
	}

	onMount(() => {
		init();
		refreshBrokerDeskStatus();
		window.addEventListener('axiom:plugins-changed', refreshBrokerDeskStatus);
		return () => window.removeEventListener('axiom:plugins-changed', refreshBrokerDeskStatus);
	});

	async function init() {
		error = '';
		try {
			const [p, cfg] = await Promise.all([api.agent.providers(), api.agent.config()]);
			providers = p.providers || {};
			defaultModels = cfg.default_models || {};
		} catch (e) {
			error = 'Could not load provider config (is the backend up?). ' + e.message;
		} finally {
			loadingMeta = false;
		}
		// always seed two panelists so Run is usable even if the meta load failed
		if (members.length === 0) {
			members = [newMember(), newMember()];
			if (defaultModels.lmstudio && localModels.length) {
				members = members.map((m) => ({ ...m, model: localModels[0] }));
			}
		}
		await loadPresets();
		await loadRecent();
		await loadBriefs();
		if (recentPanels.length) await openPanel(recentPanels[0].id);
		await loadLocalModels('lmstudio', defaultModels.lmstudio ? '' : '');
		if (defaultModels.lmstudio && members.length) {
			members = members.map((m) => (m.model === 'local-model' || !m.model ? { ...m, model: localModels[0] || m.model } : m));
		}
	}

	const LOCAL_PROVIDERS = ['lmstudio', 'ollama', 'llamacpp', 'unsloth', 'custom'];
</script>

<PageHeader
	title="Panel Research"
	description="Run the same brief on 2+ models in parallel — any mix of local (LM Studio / Ollama / llama.cpp) and cloud (Gemini / OpenAI / Anthropic) — then reconcile their independent findings into a consensus with disagreement surfaced. Assign bull/bear roles for an explicit debate."
>
	{#snippet actions()}
		<Button
			variant="outline"
			size="sm"
			onclick={() => { run = null; runId = null; init(); }}
		>
			Reload
		</Button>
		<Button onclick={runPanel} disabled={polling || members.length < 2}>
			{polling ? 'Running…' : `Run Panel (${members.length} models ${mode})`}
		</Button>
	{/snippet}
</PageHeader>

{#if error}
	<div class="mb-6 rounded-lg border border-destructive/40 bg-destructive/5 px-4 py-3 text-sm text-destructive">
		{error}
	</div>
{/if}
{#if info}
	<p class="mb-6 text-sm text-muted-foreground">{info}</p>
{/if}

<div class="grid items-start gap-4 xl:grid-cols-[420px_minmax(0,1fr)]">
	<div class="space-y-4">
		<SectionCard title="Run a panel on a recent brief">
			<p class="mb-3 text-xs leading-relaxed text-muted-foreground">
				Pick a saved morning/weekly brief and the panel will <b class="text-foreground">critically validate</b> its
				trade ideas with real backtests — per-idea KEEP / ADJUST / DROP verdicts plus an overall recommendation.
			</p>
			<div class="flex items-end gap-2">
				<div class="grid flex-1 gap-1.5">
					<Label for="panel-brief">Recent brief</Label>
					<select
						id="panel-brief"
						class="h-8 w-full rounded-lg border border-input bg-transparent px-2.5 text-sm outline-none focus-visible:border-ring"
						bind:value={selectedPlan}
					>
						<option value="">— select a brief —</option>
						{#each briefPlans as p (p.id)}
							<option value={p.id}>{p.date} · {p.title} ({p.n_ideas} ideas) #{p.id.slice(0, 8)}</option>
						{/each}
					</select>
				</div>
				<Button size="sm" class="shrink-0" onclick={loadBriefIntoPanel} disabled={!selectedPlan}>
					Load into panel
				</Button>
			</div>
			{#if briefLoaded}
				<div class="mt-3 rounded-md border border-gain/30 bg-gain/10 px-3 py-2 text-xs text-gain">
					Loaded <b>{briefLoaded.date}</b> “{briefLoaded.title}” — {briefLoaded.n} idea(s). The Brief fields below
					are now prefilled to <b>validate</b> them.
				</div>
			{:else if !briefPlans.length}
				<p class="mt-3 text-xs text-muted-foreground">
					No briefs with trade ideas yet — run a Morning or Weekly brief first, then come back to validate it here.
				</p>
			{/if}
		</SectionCard>

		<SectionCard title="Brief">
			<div class="grid gap-3">
				<div class="grid gap-1.5">
					<Label for="panel-title">Title</Label>
					<Input id="panel-title" type="text" bind:value={title} />
				</div>
				<div class="grid gap-1.5">
					<Label for="panel-objective">Objective</Label>
					<Textarea id="panel-objective" rows="3" bind:value={objective} />
				</div>
				<div class="grid gap-1.5">
					<Label for="panel-symbols">Symbols (csv)</Label>
					<Input id="panel-symbols" type="text" bind:value={symbols} />
				</div>
				<div class="grid gap-1.5">
					<Label for="panel-strategies">Strategy candidates (csv)</Label>
					<Input id="panel-strategies" type="text" bind:value={strategies} />
				</div>
				<div class="grid gap-1.5">
					<Label for="panel-context">Extra context</Label>
					<Textarea id="panel-context" rows="2" bind:value={context} placeholder="Constraints, extra framing…" />
				</div>
				<div class="grid gap-1.5">
					<Label for="panel-mode">Mode</Label>
					<select
						id="panel-mode"
						class="h-8 rounded-lg border border-input bg-transparent px-2.5 text-sm outline-none focus-visible:border-ring"
						bind:value={mode}
					>
						<option value="consensus">Consensus (all independent researchers)</option>
						<option value="debate">Debate (assign bull/bear roles below)</option>
						<option value="auto">Auto (auto-cast bull vs bear)</option>
					</select>
				</div>
				<div class="grid gap-1.5">
					<Label for="panel-rounds">Tool rounds per member</Label>
					<Input id="panel-rounds" type="number" min="2" max="40" bind:value={maxRounds} />
				</div>
			</div>
		</SectionCard>

		<SectionCard title="Panelists" description="{members.length} configured">
			<p class="mb-3 text-xs leading-relaxed text-muted-foreground">
				Each model runs its own agent loop with the real tools. Identical experiments are computed once per panel and
				shared. Add the SAME model multiple times (e.g. 4× Qwen) and enable diversification so each copy researches
				from a different angle and temperature.
			</p>

			<div class="mb-3 flex items-center gap-2">
				<Checkbox id="panel-diversify" bind:checked={diversify} />
				<Label for="panel-diversify" class="text-xs font-normal">Diversify same-model copies (auto perspectives + temperature)</Label>
			</div>

			<div class="mb-3 grid gap-1.5">
				<Label for="panel-concurrency" class="text-xs font-normal">
					Max concurrent requests (match your local server's parallel limit, e.g. LM Studio = 4)
				</Label>
				<Input id="panel-concurrency" type="number" min="1" max="8" bind:value={maxConcurrency} />
			</div>

			<div class="flex flex-col gap-3">
				{#each members as m, i (i)}
					<div class="rounded-lg border border-border bg-muted/40 p-3">
						<div class="grid gap-2 sm:grid-cols-2">
							<div class="grid gap-1.5">
								<Label for={`panel-provider-${i}`} class="text-[11px]">Provider</Label>
								<select
									id={`panel-provider-${i}`}
									class="h-8 rounded-lg border border-input bg-transparent px-2.5 text-sm outline-none focus-visible:border-ring"
									bind:value={m.provider}
									onchange={async () => {
										m.model = defaultModels[m.provider] || '';
										if (!m.base_url) m.base_url = '';
										members = [...members];
										if (LOCAL_PROVIDERS.includes(m.provider)) {
											await loadLocalModels(m.provider, m.base_url);
											if (localModels.length && (!m.model || m.model === 'local-model')) {
												m.model = localModels[0];
												members = [...members];
											}
										}
									}}
								>
									{#each Object.entries(providers) as [key, label] (key)}
										<option value={key}>{label?.label || key}</option>
									{/each}
								</select>
							</div>
							<div class="grid gap-1.5">
								<Label for={`panel-model-${i}`} class="text-[11px]">Model</Label>
								<Input id={`panel-model-${i}`} type="text" bind:value={m.model} list="lmod" placeholder="e.g. qwen3, gemini-2.0-flash" />
							</div>
							<div class="grid gap-1.5">
								<Label for={`panel-role-${i}`} class="text-[11px]">Role</Label>
								<select
									id={`panel-role-${i}`}
									class="h-8 rounded-lg border border-input bg-transparent px-2.5 text-sm outline-none focus-visible:border-ring"
									bind:value={m.role}
								>
									<option value="researcher">Researcher</option>
									<option value="bull">Bull</option>
									<option value="bear">Bear</option>
									<option value="neutral">Neutral</option>
								</select>
							</div>
							<div class="grid gap-1.5">
								<Label for={`panel-label-${i}`} class="text-[11px]">Label (optional)</Label>
								<Input id={`panel-label-${i}`} type="text" bind:value={m.label} placeholder="e.g. Qwen" />
							</div>
							<div class="grid gap-1.5 sm:col-span-2">
								<Label for={`panel-base-${i}`} class="text-[11px]">Base URL (blank = provider default)</Label>
								<Input id={`panel-base-${i}`} type="text" bind:value={m.base_url} placeholder="http://127.0.0.1:1234/v1 for local" />
							</div>
							<div class="grid gap-1.5">
								<Label for={`panel-key-${i}`} class="text-[11px]">API key (blank = env/global)</Label>
								<Input id={`panel-key-${i}`} type="password" bind:value={m.api_key} placeholder="only for cloud providers" />
							</div>
							<div class="grid gap-1.5">
								<Label for={`panel-temp-${i}`} class="text-[11px]">Temperature</Label>
								<Input id={`panel-temp-${i}`} type="number" step="0.1" min="0" max="1.5" bind:value={m.temperature} />
							</div>
						</div>
						<div class="mt-2 flex flex-wrap justify-end gap-1.5">
							<Button
								variant="outline"
								size="sm"
								onclick={() => cloneMember(i)}
								title="Add another copy of this model (different perspective + temperature)"
							>
								Clone
							</Button>
							<Button
								variant="outline"
								size="sm"
								onclick={() => { for (let c = 0; c < 3; c++) cloneMember(i); }}
								title="Add 3 more copies of this model (e.g. 4 parallel sessions)"
							>
								Clone ×3
							</Button>
							<Button variant="destructive" size="sm" onclick={() => removeMember(i)}>Remove</Button>
						</div>
					</div>
				{/each}
			</div>

			<Button variant="outline" size="sm" class="mt-3" onclick={addMember}>+ Add panelist</Button>
			<Button class="mt-4 w-full" onclick={runPanel} disabled={polling || members.length < 2}>
				{polling ? 'Running…' : `Run Panel (${members.length} models ${mode})`}
			</Button>
		</SectionCard>

		<SectionCard title="Moderator / synthesizer" description={modSummary()}>
			<p class="mb-3 text-xs leading-relaxed text-muted-foreground">
				Who writes the final CONSENSUS / DISAGREEMENTS / SYNTHESIS report. Can be a dedicated model, one of the
				research agents (double role), or none (deterministic aggregation only).
			</p>
			<div class="grid gap-1.5">
				<Label for="panel-modmode">Moderator</Label>
				<select
					id="panel-modmode"
					class="h-8 rounded-lg border border-input bg-transparent px-2.5 text-sm outline-none focus-visible:border-ring"
					bind:value={modMode}
				>
					<option value="auto">Auto (first real panelist)</option>
					<option value="member">One of the research agents (double role)</option>
					<option value="separate">Separate dedicated model</option>
					<option value="none">None — deterministic aggregation</option>
				</select>
			</div>
			{#if modMode === 'member'}
				<div class="mt-3 grid gap-1.5">
					<Label for="panel-modmember">Panelist to double as moderator</Label>
					<select
						id="panel-modmember"
						class="h-8 rounded-lg border border-input bg-transparent px-2.5 text-sm outline-none focus-visible:border-ring"
						bind:value={modMemberIdx}
					>
						{#each members as m, i (i)}
							<option value={i}>{i + 1}. {memberLabel(m, i)}</option>
						{/each}
					</select>
				</div>
				<p class="mt-2 text-xs text-muted-foreground">
					That model researches like everyone else, then writes the synthesis too — no extra model required.
				</p>
			{/if}
			{#if modMode === 'separate'}
				<div class="mt-3 grid gap-2 sm:grid-cols-2">
					<div class="grid gap-1.5">
						<Label for="panel-modprovider" class="text-[11px]">Provider</Label>
						<select
							id="panel-modprovider"
							class="h-8 rounded-lg border border-input bg-transparent px-2.5 text-sm outline-none focus-visible:border-ring"
							bind:value={modProvider}
							onchange={async () => {
								modModel = defaultModels[modProvider] || '';
								modBaseUrl = '';
								modApiKey = '';
								if (LOCAL_PROVIDERS.includes(modProvider)) {
									await loadLocalModels(modProvider, '');
								}
							}}
						>
							{#each Object.entries(providers) as [key, label] (key)}
								<option value={key}>{label?.label || key}</option>
							{/each}
						</select>
					</div>
					<div class="grid gap-1.5">
						<Label for="panel-modmodel" class="text-[11px]">Model</Label>
						<Input id="panel-modmodel" type="text" bind:value={modModel} list="modlmod" />
					</div>
					<div class="grid gap-1.5 sm:col-span-2">
						<Label for="panel-modbase" class="text-[11px]">Base URL (blank = provider default)</Label>
						<Input id="panel-modbase" type="text" bind:value={modBaseUrl} placeholder="http://127.0.0.1:1234/v1" />
					</div>
					<div class="grid gap-1.5 sm:col-span-2">
						<Label for="panel-modkey" class="text-[11px]">API key (blank = env/global)</Label>
						<Input id="panel-modkey" type="password" bind:value={modApiKey} />
					</div>
				</div>
			{/if}
			{#if modMode === 'none'}
				<p class="mt-2 text-xs text-muted-foreground">
					No extra LLM call: the panel report is built from the computed consensus statistics (verdict counts,
					agreement, majority trade plan).
				</p>
			{/if}
		</SectionCard>

		<SectionCard title="Recent panels" description="click any to view its synthesis again" flush>
			<ScrollArea class="max-h-72">
				<div class="flex flex-col gap-1.5 p-3">
					{#each recentPanels as p (p.id)}
						<button
							type="button"
							class={cn(
								'flex items-center justify-between gap-2 rounded-md border px-3 py-2 text-left text-xs transition-colors',
								runId === p.id ? 'border-primary bg-primary/5' : 'border-border hover:border-primary'
							)}
							onclick={() => openPanel(p.id)}
						>
							<span class="min-w-0">
								<b class="block truncate">{p.title}</b>
								<span class="tnum text-[11px] text-muted-foreground">{fmtPanelDate(p.created_at)}</span>
							</span>
							<StatusBadge tone={p.status === 'done' ? 'gain' : p.status === 'error' ? 'loss' : 'warn'}>
								{p.status}
							</StatusBadge>
						</button>
					{:else}
						<p class="p-1 text-xs text-muted-foreground">No panels yet — configure one above and run it.</p>
					{/each}
				</div>
			</ScrollArea>
		</SectionCard>

		<SectionCard title="Saved presets">
			<div class="flex items-end gap-2">
				<div class="grid flex-1 gap-1.5">
					<Label for="panel-presetname">Preset name</Label>
					<Input id="panel-presetname" type="text" bind:value={presetName} placeholder="e.g. Qwen+Gemini+Claude" />
				</div>
				<Button size="sm" class="shrink-0" onclick={savePreset}>Save</Button>
			</div>
			{#if presets.length}
				<div class="mt-3 flex flex-col gap-1.5">
					{#each presets as p (p.name)}
						<div class="flex items-center justify-between gap-2 rounded-md border border-border bg-muted/40 px-3 py-2 text-xs">
							<div class="min-w-0">
								<b>{p.name}</b>
								<span class="text-muted-foreground">
									· {p.mode} · {p.members.length} members: {p.members.map((m) => m.provider).join(', ')}
								</span>
							</div>
							<div class="flex shrink-0 gap-1.5">
								<Button variant="outline" size="sm" onclick={() => loadPreset(p)}>Load</Button>
								<Button
									variant="ghost"
									size="icon-sm"
									aria-label="Delete preset {p.name}"
									onclick={() => delPreset(p.name)}
								>
									✕
								</Button>
							</div>
						</div>
					{/each}
				</div>
			{:else}
				<p class="mt-3 text-xs text-muted-foreground">
					No presets yet — configure a panel and save it for one-click reruns.
				</p>
			{/if}
		</SectionCard>
	</div>

	<div class="min-w-0">
		{#if run && run.status}
			{#if run.status === 'running' || run.status === 'queued'}
				<SectionCard title="Panel running…" description="members are researching in parallel — this refreshes every 3s">
					<p class="text-sm text-muted-foreground">
						Watch each member's own session in <a class="text-primary underline-offset-2 hover:underline" href="/research">Research</a>
						for live steps.
					</p>
				</SectionCard>
			{:else if run.status === 'done'}
				{@const p = run.panel || {}}
				{@const cons = p.consensus || {}}
				<div class="space-y-4">
					<div class="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
						<StatCard
							label="Panelists"
							value={String(p.members?.length ?? cons.n_members ?? 0)}
							sub={`${p.mode} mode · moderator ${p.moderator?.label || (p.moderator?.provider + '/' + p.moderator?.model) || 'auto'}${cons.errored ? ' · ' + cons.errored + ' errored' : ''}`}
						/>
						<StatCard
							label="Bull / Bear / Neutral"
							value={(cons.verdict_counts?.bull ?? 0) + ' / ' + (cons.verdict_counts?.bear ?? 0) + ' / ' + (cons.verdict_counts?.neutral ?? 0)}
						/>
						<StatCard
							label="Agreement"
							value={fmtNum(cons.agreement_score ?? 0, 2)}
							sub="0–1 verdict agreement"
						/>
						<StatCard
							label="Disagreement"
							value={cons.disagreement ? 'yes' : 'no'}
							tone={cons.disagreement ? 'warn' : 'gain'}
							sub={`${cons.conflicts?.length || 0} side conflicts`}
						/>
					</div>

					{#if (p.members || []).length}
						<SectionCard title="Member verdicts">
							<div class="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
								{#each p.members as m (m.sid || m.label)}
									<div class="rounded-lg border border-border bg-muted/40 p-3">
										<div class="flex items-center justify-between gap-2">
											<b class="truncate text-sm">{m.label}</b>
											<StatusBadge tone={verdictTone(m.verdict?.bias)}>
												{m.verdict?.bias ?? '—'}
											</StatusBadge>
										</div>
										<div class="mt-1 text-xs text-muted-foreground">
											{m.provider}/{m.model} as {m.role}
										</div>
										{#if m.perspective}
											<div class="mt-0.5 truncate text-[11px] text-muted-foreground" title={m.perspective}>
												angle: {m.perspective.split(' angle:')[0]}
											</div>
										{/if}
										{#if m.temperature != null}
											<div class="tnum text-[11px] text-muted-foreground">temp {m.temperature}</div>
										{/if}
										<div class="mt-1.5 flex flex-wrap items-center gap-2 text-xs">
											<span class="tnum">conviction {m.verdict?.conviction ?? '—'}</span>
											<span class="tnum text-muted-foreground">{m.n_steps} tool steps</span>
											{#if m.status === 'error'}
												<StatusBadge tone="loss">error{m.error ? `: ${m.error}` : ''}</StatusBadge>
											{/if}
										</div>
										{#if m.sid}
											<a
												class="mt-1.5 inline-block text-[11px] text-primary hover:underline"
												href="/research?s={m.sid}"
											>
												open member session →
											</a>
										{/if}
									</div>
								{/each}
							</div>
						</SectionCard>
					{/if}

					{#if cons.consensus_trade_plan?.length}
						<SectionCard
							title="Consensus trade plan"
							description="quorum {cons.quorum}/{cons.n_members}"
							flush
						>
							{#snippet actions()}
								{#if brokerDeskEnabled}
									<Button
										variant="outline"
										size="sm"
										onclick={() => askExecuteConsensus(true)}
										disabled={execBusy}
										title="Place the consensus ideas as PAPER orders on Alpaca"
									>
										Paper trade
									</Button>
									<Button
										variant="destructive"
										size="sm"
										onclick={() => askExecuteConsensus(false)}
										disabled={execBusy}
										title="Place on the LIVE account (real money)"
									>
										Live trade
									</Button>
								{/if}
							{/snippet}
							{#if execInfo}
								<p class="border-b border-border px-4 py-2 text-xs text-muted-foreground">{execInfo}</p>
							{/if}
							<Table>
								<TableHeader>
									<TableRow>
										<TableHead>Idea</TableHead>
										<TableHead class="text-right">Entry</TableHead>
										<TableHead class="text-right">Stop</TableHead>
										<TableHead class="text-right">Target</TableHead>
										<TableHead class="text-right">Conf</TableHead>
										<TableHead class="text-right">Support</TableHead>
									</TableRow>
								</TableHeader>
								<TableBody>
									{#each cons.consensus_trade_plan as i (i.symbol + i.instrument + i.side)}
										<TableRow>
											<TableCell>
												<StatusBadge tone={sideTone(i.side)}>{i.side}</StatusBadge>
												<span class="ml-1.5">{i.symbol}{i.instrument ? ` (${i.instrument})` : ''}</span>
											</TableCell>
											<TableCell class="tnum text-right">{i.entry ?? '—'}</TableCell>
											<TableCell class="tnum text-right">{i.stop ?? '—'}</TableCell>
											<TableCell class="tnum text-right">{i.target ?? '—'}</TableCell>
											<TableCell class="tnum text-right">{i.confidence ?? '—'}</TableCell>
											<TableCell class="tnum text-right">
												{i.consensus}/{i.consensus_n}
											</TableCell>
										</TableRow>
									{/each}
								</TableBody>
							</Table>
						</SectionCard>
					{/if}

					{#if cons.conflicts?.length}
						<SectionCard title="Disagreements / conflicts" class="border-warn/40">
							<div class="flex flex-col gap-1.5 text-[13px]">
								{#each cons.conflicts as c (c.symbol + c.sides.join())}
									<p>
										<b>{c.symbol}</b>: members took opposing sides
										<b class="text-warn">{c.sides.join(' / ')}</b> — {c.supporters.join(', ')}
									</p>
								{/each}
							</div>
						</SectionCard>
					{/if}

					<SectionCard title="Moderator synthesis" description="Full consensus report — CONSENSUS / DISAGREEMENTS / SYNTHESIS / TRADE PLAN">
						{#snippet actions()}
							<Button variant="outline" size="sm" onclick={() => (teachOpen = true)}>Teach</Button>
						{/snippet}
						<ScrollArea class="max-h-[600px] rounded-md border border-border bg-muted/30 p-4">
							<p class="max-w-[72ch] whitespace-pre-wrap text-[13px] leading-relaxed text-foreground">
								{run.report}
							</p>
						</ScrollArea>
						<TeachSheet
							open={teachOpen}
							sessionId={runId || ''}
							presetSymbols={symbols ? symbols.split(',').map((s) => s.trim()).filter(Boolean) : []}
							onSubmit={handleTeach}
							onClose={() => (teachOpen = false)}
						/>
					</SectionCard>
				</div>
			{:else}
				<div class="rounded-lg border border-destructive/40 bg-destructive/5 px-4 py-3 text-sm text-destructive">
					Panel ended with status "{run.status}"{run.error ? `: ${run.error}` : ''}
				</div>
			{/if}
		{:else}
			<SectionCard title="How it works">
				<div class="mx-auto max-w-[68ch] space-y-3 text-sm leading-relaxed text-muted-foreground">
					<p>
						Each panelist gets the same brief and its own tool-calling loop, so a local Qwen, Gemini Flash and
						Claude all research at the same time. Identical backtests/sweeps are computed once per panel and shared.
					</p>
					<p>
						A moderator model (or a deterministic aggregator when all members are mock/dry-run) then writes the
						consensus report: what everyone agrees on, where they disagree, and a trade plan where each idea shows
						how many panelists support it.
					</p>
					<p>Configure the brief and panelists on the left, then <strong class="text-foreground">Run Panel</strong>.</p>
				</div>
			</SectionCard>
		{/if}
	</div>
</div>

<datalist id="lmod">
	{#each localModels as lm (lm)}
		<option value={lm}></option>
	{/each}
</datalist>
<datalist id="modlmod">
	{#each localModels as lm (lm)}
		<option value={lm}></option>
	{/each}
</datalist>

<AlertDialog bind:open={confirmOpen}>
	<AlertDialogContent>
		<AlertDialogHeader>
			<AlertDialogTitle>Send consensus plan to Alpaca?</AlertDialogTitle>
			<AlertDialogDescription>
				Send this panel's consensus trade plan ({pendingLive ? 'PAPER' : 'LIVE'}) to Alpaca?
				{pendingLive ? '' : 'This places orders on the LIVE account with real money.'}
			</AlertDialogDescription>
		</AlertDialogHeader>
		<AlertDialogFooter>
			<AlertDialogCancel>Cancel</AlertDialogCancel>
			<AlertDialogAction
				variant={pendingLive ? 'default' : 'destructive'}
				onclick={executeConsensus}
			>
				{pendingLive ? 'Place paper orders' : 'Place live orders'}
			</AlertDialogAction>
		</AlertDialogFooter>
	</AlertDialogContent>
</AlertDialog>

