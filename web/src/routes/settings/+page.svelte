<script>
	/**
	 * Settings — the research agent's configuration form.
	 *
	 * Long-form page: a PageHeader, then one SectionCard per group of fields.
	 * Every control is a shadcn Input/Select/Switch with a real Label for each.
	 * All api.agent.* calls, field names, defaults and error handling are exactly
	 * as they were before the redesign.
	 */
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import { fmtNum } from '$lib/format';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Switch } from '$lib/components/ui/switch/index.js';
	import {
		Select,
		SelectContent,
		SelectItem,
		SelectTrigger,
		SelectValue
	} from '$lib/components/ui/select/index.js';
	import Alert from '$lib/components/ui/alert/alert.svelte';
	import AlertDescription from '$lib/components/ui/alert/alert-description.svelte';
	import { toast } from 'svelte-sonner';
	import LoaderCircleIcon from '@lucide/svelte/icons/loader-circle';
	import TriangleAlertIcon from '@lucide/svelte/icons/triangle-alert';
	import EyeIcon from '@lucide/svelte/icons/eye';
	import EyeOffIcon from '@lucide/svelte/icons/eye-off';
	import ArchiveIcon from '@lucide/svelte/icons/archive';

	let cfg = $state(null);
	let loaded = $state(false);
	let error = $state('');
	let loadError = $state('');
	let saving = $state(false);

	let provider = $state('mock');
	let apiKey = $state('');
	let baseUrl = $state('');
	let model = $state('');
	let temperature = $state(0.4);
	let maxRounds = $state(12);
	let monthlyBudget = $state(0);
	// Per-request read timeout. 240s was too short for a slow local model: a 27B
	// model answering a ~46k-token prompt can take minutes before it emits anything,
	// and three read timeouts failed the whole research run.
	let llmTimeout = $state(900);
	// A desk run is the research deliverable: every position verdict and every new idea is
	// validated with backtests, walk-forwards and news. It gets its own round and time budgets
	// so the general chat limits cannot silently truncate it.
	let deskRounds = $state(60);
	let deskSeconds = $state(3600);
	// The model's context window in TOKENS. 0 means "detect it from the server", which is
	// usually right — but when detection fails the agent is budgeted from a guess, and a
	// guess that is too small makes it delete its own tool history and re-run experiments.
	// Stating the number here always wins, so this is the escape hatch when the model
	// starts claiming it already ran things it has not.
	let contextWindow = $state(0);
	// The economy report's own budget: it is a bounded investigation over a fixed tool set,
	// so its natural limit is how many tool CALLS it may make, not how many rounds.
	let econReportToolCalls = $state(30);
	let hitl = $state(false);
	let selfConfig = $state('jobs');
	let selfConfigApproval = $state('code');
	let finnhubKey = $state('');
	let avKey = $state('');
	let marketauxKey = $state('');
	let showApi = $state(false);
	let showFinnhub = $state(false);
	let showAv = $state(false);
	let showMarketaux = $state(false);
	let modelOptions = $state([]);
	let fetchingModels = $state(false);
	let modelsInfo = $state('');
	let revealed = $state(false);
	//: In-flight flag for the "Reveal stored keys" button. `revealed` says whether
	//: the keys have been fetched for this page; `revealing` says a fetch is running.
	//: Both must exist — the button renders whenever a key is SET, so a missing
	//: declaration here is a render-time ReferenceError that blanks the whole page
	//: on any install that actually has a key configured.
	let revealing = $state(false);

	async function revealKeys() {
		revealing = true;
		try {
			const full = await api.agent.configWithKeys();
			apiKey = full.api_key || '';
			finnhubKey = full.finnhub_api_key || '';
			avKey = full.alphavantage_api_key || '';
			marketauxKey = full.marketaux_api_key || '';
			revealed = true;
		} catch (e) {
			loadError = e.message;
		} finally {
			revealing = false;
		}
	}

	async function load() {
		loadError = '';
		try {
			cfg = await api.agent.config();
			provider = cfg.provider;
			baseUrl = cfg.base_url || '';
			model = cfg.model || '';
			temperature = cfg.temperature ?? 0.4;
			maxRounds = cfg.max_rounds ?? 12;
			llmTimeout = cfg.llm_request_timeout_s ?? 900;
			monthlyBudget = cfg.llm_monthly_budget_usd ?? 0;
			deskRounds = cfg.desk_run_max_rounds ?? 60;
			deskSeconds = cfg.desk_run_max_seconds ?? 3600;
			contextWindow = cfg.context_window ?? 0;
			econReportToolCalls = cfg.econ_report_max_tool_calls ?? 30;
			hitl = !!cfg.hitl;
			selfConfig = cfg.self_config || 'jobs';
			selfConfigApproval = cfg.self_config_approval || 'code';
			apiKey = cfg.api_key || '';
			finnhubKey = cfg.finnhub_api_key || '';
			avKey = cfg.alphavantage_api_key || '';
			marketauxKey = cfg.marketaux_api_key || '';
			loaded = true;
		} catch (e) {
			loadError = e.message;
		}
	}

	onMount(load);

	function mask(val) {
		if (!val) return '';
		if (val.length <= 4) return '••••';
		return val.slice(0, 3) + '••••••' + val.slice(-3);
	}

	const defaultModel = $derived(cfg?.default_models?.[provider] || '');
	const envKeyName = $derived(cfg?.env_key_name || '');
	const isLocal = $derived(
		provider === 'ollama' ||
			provider === 'lmstudio' ||
			provider === 'llamacpp' ||
			provider === 'unsloth' ||
			provider === 'custom'
	);
	const isCustom = $derived(provider === 'custom' || provider === 'unsloth');
	const isMock = $derived(provider === 'mock');

	function onProviderChange() {
		baseUrl = '';
		model = '';
		apiKey = '';
		modelOptions = [];
		modelsInfo = '';
	}

	async function fetchModels() {
		modelsInfo = '';
		fetchingModels = true;
		try {
			const r = await api.agent.fetchModels({ provider, base_url: baseUrl, api_key: apiKey });
			modelOptions = r.models || [];
			if (modelOptions.length) {
				modelsInfo = `${modelOptions.length} models found — pick one below or keep typing.`;
				if (!model.trim()) model = modelOptions[0];
			} else {
				modelsInfo = 'No models returned — server unreachable, key missing/invalid, or no listable catalog. You can still type a model name.';
			}
		} catch (e) {
			toast.error(e.message || 'Could not fetch models.');
		} finally {
			fetchingModels = false;
		}
	}

	async function save() {
		saving = true;
		try {
			const payload = {
				provider,
				base_url: baseUrl,
				model,
				temperature,
				max_rounds: maxRounds,
				llm_request_timeout_s: llmTimeout,
				llm_monthly_budget_usd: monthlyBudget ?? 0,
				desk_run_max_rounds: deskRounds,
				desk_run_max_seconds: deskSeconds,
				context_window: Number(contextWindow) || 0,
				econ_report_max_tool_calls: econReportToolCalls,
				hitl,
				self_config: selfConfig,
				self_config_approval: selfConfigApproval
			};
			if (apiKey.trim()) payload.api_key = apiKey.trim();
			if (finnhubKey.trim()) payload.finnhub_api_key = finnhubKey.trim();
			if (avKey.trim()) payload.alphavantage_api_key = avKey.trim();
			if (marketauxKey.trim()) payload.marketaux_api_key = marketauxKey.trim();
			cfg = await api.agent.saveConfig(payload);
			toast.success('Agent configuration saved.');
			apiKey = cfg.api_key || apiKey;
			finnhubKey = cfg.finnhub_api_key || finnhubKey;
			avKey = cfg.alphavantage_api_key || avKey;
			marketauxKey = cfg.marketaux_api_key || marketauxKey;
			baseUrl = cfg.base_url || '';
			model = cfg.model || '';
			provider = cfg.provider;
			temperature = cfg.temperature;
			maxRounds = cfg.max_rounds;
			llmTimeout = cfg.llm_request_timeout_s ?? 900;
			deskRounds = cfg.desk_run_max_rounds ?? 60;
			deskSeconds = cfg.desk_run_max_seconds ?? 3600;
			contextWindow = cfg.context_window ?? 0;
			hitl = !!cfg.hitl;
			selfConfig = cfg.self_config || 'jobs';
			selfConfigApproval = cfg.self_config_approval || 'code';
		} catch (e) {
			toast.error(e.message || 'Could not save the configuration.');
		} finally {
			saving = false;
		}
	}
</script>

<svelte:head>
	<title>Settings — Axiom Research Desk</title>
</svelte:head>


<PageHeader
	title="Research Agent — Settings"
	description="Choose the LLM provider that will run research sessions. Local providers (Ollama, LM Studio, llama.cpp) need a running server on the given base URL; cloud providers need an API key."
>
	{#snippet actions()}
		<Button variant="secondary" href="/settings/backup">
			<ArchiveIcon aria-hidden="true" />
			Backup &amp; restore
		</Button>
	{/snippet}
</PageHeader>

<AsyncState loading={!loaded && !loadError} error={loadError} emptyWhen={false} retry={load}>
	{#if cfg}
		<div class="max-w-3xl space-y-6">
			<SectionCard title="Provider" description="Which model backend runs the agent loop.">
				<div class="space-y-4">
					<div class="space-y-1.5">
						<Label for="cfg-provider">Provider</Label>
						<Select type="single" bind:value={provider} onValueChange={onProviderChange}>
							<SelectTrigger id="cfg-provider" class="w-full" aria-label="Provider">
								<SelectValue placeholder="Choose a provider" />
							</SelectTrigger>
							<SelectContent>
								{#each Object.entries(cfg.providers) as [key, label] (key)}
									<SelectItem value={key}>{label}</SelectItem>
								{/each}
							</SelectContent>
						</Select>
					</div>

					{#if !isMock}
						{#if !isLocal || isCustom}
							<div class="space-y-1.5">
								<Label for="cfg-api-key">
									API key {cfg.api_key_set ? '(set)' : '(not set)'}{#if envKeyName}
										— or env var {envKeyName}{/if}{#if isCustom} (optional){/if}
								</Label>
								<div class="flex items-center gap-2">
									<Input
										id="cfg-api-key"
										type={showApi ? 'text' : 'password'}
										bind:value={apiKey}
										placeholder={cfg.api_key_set
											? mask(apiKey) || '•••••••• (stored, not sent to this page)'
											: 'Access token (optional — leave blank if not required)'}
										autocomplete="off"
									/>
									<Button
										variant="secondary"
										size="icon"
										onclick={() => (showApi = !showApi)}
										aria-label={showApi ? 'Hide API key' : 'Show API key'}
									>
										{#if showApi}
											<EyeOffIcon aria-hidden="true" />
										{:else}
											<EyeIcon aria-hidden="true" />
										{/if}
									</Button>
								</div>
								{#if cfg.api_key_set && !revealed}
									<div class="flex flex-wrap items-center gap-2">
										<Button variant="link" size="xs" onclick={revealKeys} disabled={revealing}>
											{revealing ? 'revealing…' : 'Reveal stored keys'}
										</Button>
										<span class="text-[11px] text-muted-foreground">
											Keys are not sent on a normal page load. Leaving a field blank keeps the
											stored key unchanged.
										</span>
									</div>
								{/if}
								{#if !isLocal && !cfg.api_key_set && !apiKey.trim()}
									<Alert class="border-warn/40 text-warn">
										<TriangleAlertIcon aria-hidden="true" />
										<AlertDescription class="text-warn/90">
											No API key set — cloud research will fail unless
											<span class="font-medium">{envKeyName || 'the provider environment variable'}</span>
											is present.
										</AlertDescription>
									</Alert>
								{/if}
								{#if isCustom && !cfg.api_key_set && !apiKey.trim()}
									<p class="text-xs text-muted-foreground">
										Optional — leave blank if your server accepts requests without a key.
									</p>
								{/if}
							</div>
						{:else}
							<Alert class="border-warn/40 text-warn">
								<TriangleAlertIcon aria-hidden="true" />
								<AlertDescription class="text-warn/90">
									Local server — no API key needed (keys are per-provider and only shown for cloud
									providers that require one).
								</AlertDescription>
							</Alert>
						{/if}

						<div class="space-y-1.5">
							<Label for="cfg-base-url">Base URL {#if isLocal}(your local server){/if}</Label>
							<Input
								id="cfg-base-url"
								type="text"
								bind:value={baseUrl}
								placeholder="e.g. http://127.0.0.1:11434/v1"
								disabled={!isLocal}
							/>
							{#if !isLocal}
								<p class="text-xs text-muted-foreground">
									Cloud provider — endpoint is fixed; leave blank.
								</p>
							{/if}
						</div>

						<div class="space-y-1.5">
							<Label for="cfg-model">Model</Label>
							<Input id="cfg-model" type="text" bind:value={model} placeholder={defaultModel} />
							<div class="flex flex-wrap items-center gap-2">
								<Button variant="secondary" size="sm" onclick={fetchModels} disabled={fetchingModels}>
									{#if fetchingModels}
										<LoaderCircleIcon class="animate-spin" aria-hidden="true" />
									{/if}
									{fetchingModels ? 'Fetching…' : 'Fetch available models'}
								</Button>
								{#if modelsInfo}
									<span class="text-xs text-muted-foreground">{modelsInfo}</span>
								{/if}
							</div>
							{#if modelOptions.length}
								<Select type="single" bind:value={model}>
									<SelectTrigger class="w-full" aria-label="Pick a fetched model">
										<SelectValue placeholder="Pick a fetched model" />
									</SelectTrigger>
									<SelectContent>
										{#if model && !modelOptions.includes(model)}
											<SelectItem value={model}>{model} (custom)</SelectItem>
										{/if}
										{#each modelOptions as m (m)}
											<SelectItem value={m}>{m}</SelectItem>
										{/each}
									</SelectContent>
								</Select>
							{/if}
						</div>
					{/if}
				</div>
			</SectionCard>

			<SectionCard title="Run behavior" description="How much latitude a research session gets.">
				<div class="space-y-4">
					<div class="grid gap-4 sm:grid-cols-2">
						<div class="space-y-1.5">
							<Label for="cfg-temperature">Temperature ({fmtNum(temperature, 2)})</Label>
							<input
								id="cfg-temperature"
								type="range"
								min="0"
								max="1"
								step="0.1"
								bind:value={temperature}
								class="h-8 w-full cursor-pointer accent-primary"
							/>
						</div>
						<div class="space-y-1.5">
							<Label for="cfg-max-rounds">Tool rounds per session ({maxRounds})</Label>
							<Input
								id="cfg-max-rounds"
								type="number"
								min="1"
								max="100"
								bind:value={maxRounds}
								class="tnum"
							/>
						</div>
						<div class="space-y-1.5">
							<Label for="cfg-llm-timeout">
								LLM request timeout ({Math.round(llmTimeout / 60)} min)
							</Label>
							<Input
								id="cfg-llm-timeout"
								type="number"
								min="10"
								max="3600"
								step="30"
								bind:value={llmTimeout}
								class="tnum"
							/>
							<p class="text-xs text-muted-foreground">
								How long one model call may take before it is retried. <strong>900s (15 min)</strong>
								leaves room for a slow local model working through a large prompt; the old 240s
								cap cut off legitimate calls and failed the whole research run after three
								retries.
							</p>
						</div>
						<div class="space-y-1.5">
							<Label for="cfg-desk-rounds">Desk run tool rounds ({deskRounds})</Label>
							<Input
								id="cfg-desk-rounds"
								type="number"
								min="1"
								max="100"
								bind:value={deskRounds}
								class="tnum"
							/>
							<p class="text-xs text-muted-foreground">
								A desk run validates every position verdict and every new idea with backtests,
								walk-forwards, Monte Carlo and news. It gets its own round budget so the chat
								limit cannot truncate the research.
							</p>
						</div>
						<div class="space-y-1.5">
							<Label for="cfg-desk-seconds">
								Desk run time budget ({deskSeconds > 0 ? `${Math.round(deskSeconds / 60)} min` : 'off'})
							</Label>
							<Input
								id="cfg-desk-seconds"
								type="number"
								min="0"
								max="7200"
								step="300"
								bind:value={deskSeconds}
								class="tnum"
							/>
							<p class="text-xs text-muted-foreground">
								Wall-clock ceiling for one desk run. <strong>0 = no limit.</strong> On a local model
								the constraint is time, not dollars; 3600 is a long, comprehensive run.
							</p>
						</div>
						<div class="space-y-1.5">
							<Label for="cfg-context-window">
								Context window ({contextWindow > 0 ? `${contextWindow.toLocaleString()} tokens` : 'auto-detect'})
							</Label>
							<Input
								id="cfg-context-window"
								type="number"
								min="0"
								max="10000000"
								step="1024"
								bind:value={contextWindow}
								class="tnum"
							/>
							<p class="text-xs text-muted-foreground">
								How many tokens of conversation the agent may keep. <strong>0 = auto-detect</strong>,
								which is usually right. Set it explicitly when the model keeps saying it
								“already ran” something it has not: that means the budget is far below the
								model's real window, so the agent deletes its own tool history each round
								and forgets. Guesses never go below 120,000; a detected window is always
								trusted, even when it is small.
							</p>
						</div>
						<div class="space-y-1.5">
							<Label for="cfg-econ-report-calls">
								Economy report tool calls ({econReportToolCalls})
							</Label>
							<Input
								id="cfg-econ-report-calls"
								type="number"
								min="1"
								max="200"
								bind:value={econReportToolCalls}
								class="tnum"
							/>
							<p class="text-xs text-muted-foreground">
								How many calls the economy report may make to the simulator's tools before it
								must write up. Higher means a deeper investigation and a longer wait — 30 is
								roughly two minutes on a local model.
							</p>
						</div>
						<div class="space-y-1.5">
							<Label for="cfg-monthly-budget">Monthly stock edition threshold (USD)</Label>
							<Input id="cfg-monthly-budget" type="number" min="0" step="0.01" bind:value={monthlyBudget} class="tnum" />
							<p class="text-xs text-muted-foreground">
								Holds scheduled stock drafts when estimated model spend for the New York calendar month reaches this amount.
								Set to 0 to disable. Providers without a usable USD rate are tracked separately.
							</p>
						</div>
					</div>

					<div class="flex items-start gap-3 rounded-lg border bg-muted/40 p-3">
						<Switch id="cfg-hitl" bind:checked={hitl} class="mt-0.5 shrink-0" />
						<Label for="cfg-hitl" class="items-start leading-snug font-normal">
							Human-in-the-loop gates — pause before expensive tools (big Monte Carlo, wide sweeps,
							4+ symbol portfolios, large walk-forwards) and wait for approval in Research
						</Label>
					</div>

					<div class="grid gap-3 border-t border-border pt-4 sm:grid-cols-2">
						<div class="space-y-1.5">
							<Label for="cfg-self-config">What the agent may change</Label>
							<select
								id="cfg-self-config"
								bind:value={selfConfig}
								class="h-9 w-full rounded-md border border-input bg-background px-3 text-sm"
							>
								<option value="off">Off — read only</option>
								<option value="skills">Skills — write its own procedures</option>
								<option value="jobs">Jobs — ...and schedule work (default)</option>
								<option value="code">Code — ...and scaffold plugins (admin)</option>
							</select>
							<p class="text-xs text-muted-foreground">
								An ordered ladder. Skills and jobs apply immediately and are versioned/soft-deleted,
								so they can be undone. Plugin code and settings always wait for approval.
							</p>
						</div>
						<div class="space-y-1.5">
							<Label for="cfg-self-approval">When it must ask first</Label>
							<select
								id="cfg-self-approval"
								bind:value={selfConfigApproval}
								class="h-9 w-full rounded-md border border-input bg-background px-3 text-sm"
							>
								<option value="code">Code only (default)</option>
								<option value="all">Everything</option>
								<option value="none">Never — unattended</option>
							</select>
							<p class="text-xs text-muted-foreground">
								Settings changes and skill deletions always ask, regardless of this setting.
							</p>
						</div>
					</div>

					{#if isMock}
						<p class="text-xs text-muted-foreground">
							Mock provider runs the full agent loop with a simulated LLM — great for testing the
							pipeline end to end without any API.
						</p>
					{/if}
				</div>
			</SectionCard>

			<SectionCard
				title="News & sentiment"
				description="Optional keys. Each one unlocks a richer sentiment read."
			>
				<div class="space-y-5">
					<div class="space-y-1.5">
						<Label for="cfg-finnhub">
							Finnhub API key {cfg.finnhub_api_key_set ? '(set)' : '(not set)'}
						</Label>
						<div class="flex items-center gap-2">
							<Input
								id="cfg-finnhub"
								type={showFinnhub ? 'text' : 'password'}
								bind:value={finnhubKey}
								placeholder={cfg.finnhub_api_key_set
									? mask(finnhubKey) || '••••••••'
									: 'Free key at finnhub.io — enables per-article sentiment scores & more company news'}
								autocomplete="off"
							/>
							<Button
								variant="secondary"
								size="icon"
								onclick={() => (showFinnhub = !showFinnhub)}
								aria-label={showFinnhub ? 'Hide Finnhub API key' : 'Show Finnhub API key'}
							>
								{#if showFinnhub}
									<EyeOffIcon aria-hidden="true" />
								{:else}
									<EyeIcon aria-hidden="true" />
								{/if}
							</Button>
						</div>
						<p class="text-xs text-muted-foreground">
							Without a key, the agent uses Yahoo Finance news (summaries, keyless). With one, it
							also gets Finnhub sentiment and per-symbol company news, with automatic fallback to
							Yahoo/Google if it fails.
						</p>
					</div>

					<div class="space-y-1.5">
						<Label for="cfg-av">
							Alpha Vantage API key <span class="font-normal">(best free sentiment — NEWS_SENTIMENT)</span>
						</Label>
						<div class="flex items-center gap-2">
							<Input
								id="cfg-av"
								type={showAv ? 'text' : 'password'}
								bind:value={avKey}
								placeholder={cfg.alphavantage_api_key_set
									? mask(avKey) || '••••••••'
									: 'Free key at alphavantage.co — real per-ticker sentiment scores'}
								autocomplete="off"
							/>
							<Button
								variant="secondary"
								size="icon"
								onclick={() => (showAv = !showAv)}
								aria-label={showAv ? 'Hide Alpha Vantage API key' : 'Show Alpha Vantage API key'}
							>
								{#if showAv}
									<EyeOffIcon aria-hidden="true" />
								{:else}
									<EyeIcon aria-hidden="true" />
								{/if}
							</Button>
						</div>
						<p class="text-xs text-muted-foreground">
							~25 free requests/day (cached 15 min). Without any sentiment key, the agent still gets
							a keyless VADER-lexicon tone read over the article text it fetches.
						</p>
					</div>

					<div class="space-y-1.5">
						<Label for="cfg-marketaux">Marketaux API key <span class="font-normal">(optional)</span></Label>
						<div class="flex items-center gap-2">
							<Input
								id="cfg-marketaux"
								type={showMarketaux ? 'text' : 'password'}
								bind:value={marketauxKey}
								placeholder={cfg.marketaux_api_key_set
									? mask(marketauxKey) || '••••••••'
									: 'Free key at marketaux.com — entity sentiment scores'}
								autocomplete="off"
							/>
							<Button
								variant="secondary"
								size="icon"
								onclick={() => (showMarketaux = !showMarketaux)}
								aria-label={showMarketaux ? 'Hide Marketaux API key' : 'Show Marketaux API key'}
							>
								{#if showMarketaux}
									<EyeOffIcon aria-hidden="true" />
								{:else}
									<EyeIcon aria-hidden="true" />
								{/if}
							</Button>
						</div>
					</div>
				</div>
			</SectionCard>

			<div class="flex justify-end">
				<Button size="lg" onclick={save} disabled={saving} class="min-w-44">
					{#if saving}
						<LoaderCircleIcon class="animate-spin" aria-hidden="true" />
					{/if}
					{saving ? 'Saving…' : 'Save configuration'}
				</Button>
			</div>
		</div>
	{/if}
</AsyncState>
