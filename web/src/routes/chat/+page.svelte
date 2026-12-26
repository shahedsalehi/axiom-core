<script>
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import Markdown from '$lib/components/Markdown.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Textarea } from '$lib/components/ui/textarea/index.js';
	import * as Tooltip from '$lib/components/ui/tooltip/index.js';
	import { cn } from '$lib/utils.js';
	import { goto } from '$app/navigation';
	import { toast } from 'svelte-sonner';

	import IconPanelLeftClose from '@lucide/svelte/icons/panel-left-close';
	import IconPanelLeftOpen from '@lucide/svelte/icons/panel-left-open';
	import IconPlus from '@lucide/svelte/icons/plus';
	import IconSearch from '@lucide/svelte/icons/search';
	import IconTrash from '@lucide/svelte/icons/trash';
	import IconCopy from '@lucide/svelte/icons/copy';
	import IconCheck from '@lucide/svelte/icons/check';
	import IconRefresh from '@lucide/svelte/icons/refresh-cw';
	import IconArrowDown from '@lucide/svelte/icons/arrow-down';
	import IconSquare from '@lucide/svelte/icons/square';
	import IconSend from '@lucide/svelte/icons/send-horizontal';
	import IconSlash from '@lucide/svelte/icons/slash';
	import IconChevronRight from '@lucide/svelte/icons/chevron-right';
	import IconChevronDown from '@lucide/svelte/icons/chevron-down';
	import IconExternalLink from '@lucide/svelte/icons/external-link';
	import IconTrendingUp from '@lucide/svelte/icons/trending-up';
	import IconChartLine from '@lucide/svelte/icons/chart-line';
	import IconGlobe from '@lucide/svelte/icons/globe';
	import IconShieldAlert from '@lucide/svelte/icons/shield-alert';
	import IconSparkles from '@lucide/svelte/icons/sparkles';

	/**
	 * Chat — a modern research conversation workspace with the Axiom agent.
	 *
	 * Every turn runs over the agent's own tool registry, streams live tool traces,
	 * and is filed as a `kind="chat"` session on the Research page. Includes a
	 * collapsible history sidebar, collapsible tool traces, message actions, and
	 * a `/` slash command palette for common research workflows.
	 */

	const PROMPT_CARDS = [
		{
			label: 'Stock Verdict',
			prompt: 'Give me a buy, hold, or avoid verdict on AAPL using quote, technicals, news, and backtest evidence.',
			Icon: IconTrendingUp
		},
		{
			label: 'Backtest a Strategy',
			prompt: 'Run a momentum backtest and walk-forward validation on MSFT and summarize the risk-adjusted edge.',
			Icon: IconChartLine
		},
		{
			label: 'Market Regime',
			prompt: 'What is the economic regime right now, and is the model calibrated?',
			Icon: IconGlobe
		},
		{
			label: 'Portfolio Risk',
			prompt: 'Which shock scenarios would hurt the current book most, and how exposed are the sectors to a +40% oil shock?',
			Icon: IconShieldAlert
		}
	];

	const SLASH_COMMANDS = [
		{
			name: 'stock',
			usage: '/stock <TICKER> [question]',
			description: 'Launch a full background stock research session (news, tape, backtest, walk-forward)',
			needsArg: true
		},
		{
			name: 'verdict',
			usage: '/verdict <TICKER> [question]',
			description: 'Ask for a buy / hold / avoid verdict backed by live tools in this chat',
			needsArg: true
		},
		{
			name: 'backtest',
			usage: '/backtest <TICKER> [strategy]',
			description: 'Run a backtest and walk-forward validation on a ticker',
			needsArg: true
		},
		{
			name: 'compare',
			usage: '/compare <SYM1> <SYM2>',
			description: 'Compare two tickers on price action, fundamentals, and risk',
			needsArg: true
		},
		{
			name: 'dive',
			usage: '/dive <TICKER>',
			description: 'Jump directly to the quantitative deep-dive page for a ticker',
			needsArg: true
		},
		{
			name: 'morning',
			usage: '/morning',
			description: 'Trigger a pre-market Morning Brief session in the background',
			needsArg: false
		},
		{
			name: 'export',
			usage: '/export',
			description: 'Download the current conversation transcript as Markdown',
			needsArg: false
		},
		{
			name: 'new',
			usage: '/new',
			description: 'Start a fresh conversation',
			needsArg: false
		},
		{
			name: 'help',
			usage: '/help',
			description: 'Show all available slash commands',
			needsArg: false
		}
	];

	let thread = $state([]);
	let input = $state('');
	let sessionId = $state('');
	let busy = $state(false);
	let error = $state('');
	let conversations = $state([]);
	let sidebarOpen = $state(true);
	let convSearch = $state('');
	let abort = null;
	let atBottom = $state(true);
	let scroller = $state(null);
	let composer = $state(null);
	let expandedTools = $state(new Set());
	let copiedKey = $state('');
	let copiedTimer = null;

	// Slash command palette state
	let slashOpenForced = $state(false);
	let slashDismissed = $state(false);
	let slashIndex = $state(0);

	// Self-configuration proposal waiting for approval (P3)
	let pending = $state(null);
	let resolving = $state(false);

	// Model identity
	let provider = $state('');
	let model = $state('');
	let providerError = $state('');

	const isEmpty = $derived(thread.length === 0);
	const canSend = $derived(!busy && input.trim().length > 0);
	const composerRows = $derived(Math.min(6, Math.max(2, input.split('\n').length)));
	const chatSessions = $derived(conversations.filter((c) => c.kind === 'chat'));
	const filteredSessions = $derived.by(() => {
		const q = convSearch.trim().toLowerCase();
		if (!q) return chatSessions;
		return chatSessions.filter(
			(c) =>
				String(c.title || '').toLowerCase().includes(q) ||
				String(c.id || '').toLowerCase().includes(q)
		);
	});

	// Show slash menu when user types `/prefix` with no space yet (unless dismissed) or clicked `/` button
	const slashToken = $derived.by(() => {
		if (!input.startsWith('/')) return null;
		const firstSpace = input.search(/\s/);
		if (firstSpace !== -1) return null;
		return input.slice(1).toLowerCase();
	});

	const slashMatches = $derived.by(() => {
		if (slashToken !== null) {
			return SLASH_COMMANDS.filter(
				(c) =>
					c.name.startsWith(slashToken) ||
					c.description.toLowerCase().includes(slashToken)
			);
		}
		return SLASH_COMMANDS;
	});

	const showSlashMenu = $derived(
		!busy &&
			((slashToken !== null && !slashDismissed && slashMatches.length > 0) ||
				slashOpenForced)
	);

	$effect(() => {
		// Keep highlighted index within filtered bounds
		const len = slashMatches.length;
		if (len === 0) slashIndex = 0;
		else if (slashIndex >= len) slashIndex = 0;
	});

	onMount(() => {
		if (window.innerWidth < 1024) sidebarOpen = false;
		loadIdentity();
		loadConversations();
		const sidParam = new URLSearchParams(window.location.search).get('session')?.trim();
		if (sidParam) resume(sidParam);
		composer?.focus?.();
		return () => {
			if (copiedTimer) clearTimeout(copiedTimer);
		};
	});

	async function loadIdentity() {
		try {
			const cfg = await api.agent.config();
			provider = cfg.provider || '';
			model = cfg.model || '';
		} catch (e) {
			providerError = e.message || 'could not read the agent config';
		}
	}

	async function loadConversations() {
		try {
			const res = await api.agent.sessions();
			conversations = res.sessions || [];
		} catch {
			conversations = [];
		}
	}

	function fromHistory(messages) {
		const out = [];
		for (const m of messages || []) {
			const role = String(m.role || '');
			const text = String(m.content ?? '').trim();
			if (!text) continue;
			if (role === 'system' || role === 'result') continue;
			if (role === 'assistant' && (text.startsWith('{') || text.startsWith('[tool call]')))
				continue;
			out.push({ role: role === 'user' ? 'user' : 'assistant', content: text, tools: [] });
		}
		return out;
	}

	function relTime(ts) {
		const n = Number(ts);
		if (!Number.isFinite(n) || n <= 0) return '';
		const diff = Math.max(0, Date.now() / 1000 - n);
		if (diff < 60) return 'just now';
		if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
		if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
		if (diff < 86400 * 7) return `${Math.floor(diff / 86400)}d ago`;
		return new Date(n * 1000).toLocaleDateString();
	}

	function toggleToolTrace(index) {
		const next = new Set(expandedTools);
		if (next.has(index)) next.delete(index);
		else next.add(index);
		expandedTools = next;
	}

	function toolStats(tools) {
		const list = tools || [];
		const ok = list.filter((t) => t.status !== 'running' && t.ok).length;
		const fail = list.filter((t) => t.status !== 'running' && !t.ok).length;
		const running = list.filter((t) => t.status === 'running').length;
		const totalS = list.reduce((acc, t) => acc + (Number(t.duration_s) || 0), 0);
		return { count: list.length, ok, fail, running, totalS };
	}

	async function resolveProposal(action) {
		if (!sessionId) return;
		resolving = true;
		try {
			const out = await api.agent.approve(sessionId, action);
			const applied = !(out && out.ok === false);
			thread = [
				...thread,
				{
					role: 'assistant',
					content:
						action === 'approve'
							? applied
								? `Approved: ${pending?.summary || 'the change'} — applied.`
								: `Approval failed: ${pending?.summary || 'the change'} was not applied.`
							: `Rejected: ${pending?.summary || 'the change'} — nothing changed.`,
					tools: []
				}
			];
			pending = null;
			toast.success(action === 'approve' ? 'Approved and applied' : 'Rejected');
			if (!applied) toast.error(out.error || 'The change could not be applied');
		} catch (e) {
			toast.error(e?.message || 'Could not resolve the proposal');
		} finally {
			resolving = false;
		}
	}

	function appendLocalExchange(userText, assistantMarkdown) {
		thread = [
			...thread,
			{ role: 'user', content: userText, tools: [] },
			{ role: 'assistant', content: assistantMarkdown, tools: [], local: true }
		];
		atBottom = true;
		scrollToBottom(true);
	}

	function exportTranscript() {
		if (!thread.length) {
			toast.info('Nothing to export yet.');
			return;
		}
		const lines = [
			`# Axiom Research Desk — Chat Export`,
			sessionId ? `_Session: ${sessionId}_` : '_Draft conversation_',
			''
		];
		for (const turn of thread) {
			lines.push(turn.role === 'user' ? '## You' : '## Axiom');
			lines.push('');
			lines.push(turn.content || '');
			lines.push('');
		}
		const blob = new Blob([lines.join('\n')], { type: 'text/markdown;charset=utf-8' });
		const url = URL.createObjectURL(blob);
		const a = document.createElement('a');
		a.href = url;
		a.download = `axiom-chat-${sessionId || 'draft'}.md`;
		document.body.appendChild(a);
		a.click();
		a.remove();
		URL.revokeObjectURL(url);
		toast.success('Transcript downloaded');
	}

	function helpMarkdown() {
		const rows = SLASH_COMMANDS.map((c) => `| \`${c.usage}\` | ${c.description} |`).join('\n');
		return [
			'### Slash Commands',
			'',
			'| Command | What it does |',
			'| --- | --- |',
			rows
		].join('\n');
	}

	async function executeSlashCommand(raw) {
		const trimmed = raw.trim();
		const match = trimmed.match(/^\/([a-zA-Z]+)(?:\s+([\s\S]*))?$/);
		if (!match) return false;
		const cmd = match[1].toLowerCase();
		const arg = (match[2] || '').trim();
		const known = SLASH_COMMANDS.find((c) => c.name === cmd);
		if (!known) return false;

		slashOpenForced = false;
		slashDismissed = false;

		if (cmd === 'help') {
			input = '';
			appendLocalExchange('/help', helpMarkdown());
			return true;
		}
		if (cmd === 'new') {
			input = '';
			newConversation();
			return true;
		}
		if (cmd === 'export') {
			input = '';
			exportTranscript();
			return true;
		}
		if (cmd === 'morning') {
			input = '';
			try {
				const res = await api.agent.morningBrief({});
				const sid = res?.id || res?.session_id || '';
				const label = res?.title || 'Morning Brief';
				const link = sid
					? `[Open ${label}](/research?session=${encodeURIComponent(sid)})`
					: '[Open Research](/research)';
				appendLocalExchange(
					'/morning',
					`Started **${label}** in the background.\n\n- ${link}`
				);
				toast.success('Morning brief started');
				loadConversations();
			} catch (e) {
				error = e.message || 'could not start morning brief';
				toast.error(error);
			}
			return true;
		}

		// Commands that take arguments
		const parts = arg.split(/\s+/).filter(Boolean);
		if (cmd === 'stock') {
			const ticker = (parts[0] || '').toUpperCase();
			if (!ticker) {
				toast.error('Usage: /stock <TICKER> [question]');
				return true;
			}
			const question = parts.slice(1).join(' ');
			input = '';
			try {
				const res = await api.agent.stockResearch({
					symbol: ticker,
					question: question || undefined
				});
				const sid = res?.id || res?.session_id || '';
				const label = res?.title || `${ticker} Stock Research`;
				const reportLink = sid
					? `[Open report](/research?session=${encodeURIComponent(sid)})`
					: '[Open Research](/research)';
				appendLocalExchange(
					trimmed,
					`Started **${label}** in the background — it will gather quote, technicals, news, backtest, walk-forward, and event-study evidence.\n\n- ${reportLink}\n- [View Stock Research log](/stock-research)`
				);
				toast.success(`Stock research started for ${ticker}`);
				loadConversations();
			} catch (e) {
				error = e.message || `could not start stock research for ${ticker}`;
				toast.error(error);
			}
			return true;
		}

		if (cmd === 'dive') {
			const ticker = (parts[0] || '').toUpperCase();
			if (!ticker) {
				toast.error('Usage: /dive <TICKER>');
				return true;
			}
			input = '';
			await goto(`/dive/${encodeURIComponent(ticker)}`);
			return true;
		}

		if (cmd === 'verdict') {
			const ticker = (parts[0] || '').toUpperCase();
			if (!ticker) {
				toast.error('Usage: /verdict <TICKER> [question]');
				return true;
			}
			const question = parts.slice(1).join(' ');
			const prompt = question
				? `Give me a clear buy, hold, or avoid verdict on ${ticker} focusing on: ${question}. Ground your answer using live quote, technicals, news, and backtest/walk-forward evidence.`
				: `Give me a clear buy, hold, or avoid verdict on ${ticker}. Ground your answer using live quote, technicals, news, and backtest/walk-forward evidence.`;
			input = '';
			await sendPrompt(prompt);
			return true;
		}

		if (cmd === 'backtest') {
			const ticker = (parts[0] || '').toUpperCase();
			if (!ticker) {
				toast.error('Usage: /backtest <TICKER> [strategy]');
				return true;
			}
			const strat = parts.slice(1).join(' ');
			const prompt = strat
				? `Run a backtest and walk-forward validation on ${ticker} using the ${strat} strategy. Summarize returns, drawdown, Sharpe, and out-of-sample stability.`
				: `Run a backtest and walk-forward validation on ${ticker}. Summarize returns, drawdown, Sharpe, and out-of-sample stability.`;
			input = '';
			await sendPrompt(prompt);
			return true;
		}

		if (cmd === 'compare') {
			const sym1 = (parts[0] || '').toUpperCase();
			const sym2 = (parts[1] || '').toUpperCase();
			if (!sym1 || !sym2) {
				toast.error('Usage: /compare <SYM1> <SYM2>');
				return true;
			}
			const prompt = `Compare ${sym1} and ${sym2} side by side on recent price action, technical setup, fundamentals, key risks, and risk-adjusted performance.`;
			input = '';
			await sendPrompt(prompt);
			return true;
		}

		return false;
	}

	function selectSlashCommand(cmd) {
		slashOpenForced = false;
		slashDismissed = false;
		if (cmd.needsArg) {
			input = `/${cmd.name} `;
			composer?.focus?.();
		} else {
			input = '';
			executeSlashCommand(`/${cmd.name}`);
		}
	}

	async function send() {
		const text = input.trim();
		if (!text || busy) return;
		if (text.startsWith('/')) {
			const handled = await executeSlashCommand(text);
			if (handled) return;
		}
		input = '';
		slashOpenForced = false;
		slashDismissed = false;
		await sendPrompt(text);
	}

	async function sendPrompt(text) {
		error = '';
		thread = [...thread, { role: 'user', content: text, tools: [] }];

		const turn = { role: 'assistant', content: '', tools: [], streaming: true, error: '' };
		thread = [...thread, turn];
		const index = thread.length - 1;
		const patch = (fields) => {
			thread = thread.map((t, i) => (i === index ? { ...t, ...fields } : t));
		};

		busy = true;
		atBottom = true;
		const controller = new AbortController();
		abort = controller;
		scrollToBottom(true);

		try {
			await api.agent.chatStream(
				{ message: text, session_id: sessionId },
				{
					signal: controller.signal,
					onEvent: (name, payload) => {
						if (name === 'turn') {
							if (payload.session_id) sessionId = payload.session_id;
						} else if (name === 'tool') {
							const current = thread[index]?.tools || [];
							patch({ tools: [...current, { ...payload, status: 'running' }] });
						} else if (name === 'tool_result') {
							const current = thread[index]?.tools || [];
							patch({
								tools: current.map((t) =>
									t.name === payload.name && t.status === 'running'
										? { ...t, ...payload, status: 'done' }
										: t
								)
							});
						} else if (name === 'error') {
							patch({ error: payload.message || 'the turn failed' });
						} else if (name === 'done') {
							patch({
								content: payload.reply || '',
								streaming: false,
								error: payload.error || '',
								meta: payload
							});
							pending = payload.pending || null;
							if (payload.session_id) sessionId = payload.session_id;
						}
						scrollToBottom();
					}
				}
			);
		} catch (e) {
			const aborted = e?.name === 'AbortError';
			patch({
				streaming: false,
				error: aborted ? '' : e.message || 'the turn failed',
				content: thread[index]?.content || (aborted ? '_Stopped._' : '')
			});
			if (!aborted) error = e.message || 'the turn failed';
		} finally {
			busy = false;
			abort = null;
			thread = thread.map((t, i) => (i === index ? { ...t, streaming: false } : t));
			scrollToBottom();
			loadConversations();
		}
	}

	async function regenerate(assistantIndex) {
		if (busy) return;
		let prompt = '';
		for (let i = assistantIndex - 1; i >= 0; i--) {
			if (thread[i]?.role === 'user') {
				prompt = thread[i].content;
				break;
			}
		}
		if (!prompt) return;
		await sendPrompt(prompt);
	}

	function stop() {
		abort?.abort();
	}

	function newConversation() {
		if (busy) return;
		thread = [];
		sessionId = '';
		error = '';
		pending = null;
		expandedTools = new Set();
		if (window.innerWidth < 1024) sidebarOpen = false;
		composer?.focus?.();
	}

	async function resume(id) {
		if (busy) return;
		error = '';
		pending = null;
		expandedTools = new Set();
		if (window.innerWidth < 1024) sidebarOpen = false;
		try {
			const hist = await api.agent.chatHistory(id);
			const rows =
				Array.isArray(hist.transcript) && hist.transcript.length
					? hist.transcript
					: hist.messages;
			thread = fromHistory(rows);
			sessionId = id;
			if (!hist.has_ledger && !(hist.transcript || []).length) {
				error = 'This conversation has no recorded messages yet.';
			}
			atBottom = true;
			scrollToBottom(true);
		} catch (e) {
			error = e.message || 'could not load that conversation';
		}
	}

	async function deleteConversation(id, event) {
		event?.stopPropagation?.();
		if (busy) return;
		try {
			await api.agent.del(id);
			conversations = conversations.filter((c) => c.id !== id);
			if (sessionId === id) {
				thread = [];
				sessionId = '';
				pending = null;
			}
			toast.success('Conversation deleted');
		} catch (e) {
			toast.error(e.message || 'Could not delete conversation');
		}
	}

	function onInput() {
		slashDismissed = false;
		if (input.startsWith('/')) slashOpenForced = false;
	}

	function onKeydown(event) {
		if (showSlashMenu) {
			if (event.key === 'ArrowDown') {
				event.preventDefault();
				slashIndex = (slashIndex + 1) % slashMatches.length;
				return;
			}
			if (event.key === 'ArrowUp') {
				event.preventDefault();
				slashIndex = (slashIndex - 1 + slashMatches.length) % slashMatches.length;
				return;
			}
			if (event.key === 'Escape') {
				event.preventDefault();
				slashOpenForced = false;
				slashDismissed = true;
				return;
			}
			if ((event.key === 'Tab' || event.key === 'Enter') && !event.isComposing) {
				const chosen = slashMatches[slashIndex];
				if (chosen) {
					event.preventDefault();
					selectSlashCommand(chosen);
					return;
				}
			}
		}

		if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
			event.preventDefault();
			send();
		}
	}

	function scrollToBottom(force = false) {
		if (!force && !atBottom) return;
		requestAnimationFrame(() => {
			if (scroller) scroller.scrollTop = scroller.scrollHeight;
		});
	}

	function onScroll() {
		if (!scroller) return;
		const gap = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight;
		atBottom = gap < 64;
	}

	async function copyText(text, key) {
		try {
			await navigator.clipboard.writeText(text);
			copiedKey = key;
			if (copiedTimer) clearTimeout(copiedTimer);
			copiedTimer = setTimeout(() => {
				if (copiedKey === key) copiedKey = '';
			}, 1600);
		} catch {
			/* clipboard blocked */
		}
	}

	function elapsed(turn) {
		const ms = turn?.meta?.elapsed_ms;
		return typeof ms === 'number' ? `${(ms / 1000).toFixed(1)}s` : '';
	}
</script>

<div
	class="flex h-[calc(100dvh-6.5rem)] min-h-[34rem] overflow-hidden rounded-xl border border-border bg-card shadow-sm"
>
	<!-- ===================================================== history sidebar -->
	{#if sidebarOpen}
		<aside
			class="flex w-64 shrink-0 flex-col border-r border-border bg-muted/20 max-lg:fixed max-lg:inset-y-0 max-lg:left-0 max-lg:z-40 max-lg:w-72 max-lg:bg-background max-lg:shadow-xl"
		>
			<div class="flex items-center gap-2 border-b border-border p-3">
				<Button size="sm" class="flex-1 justify-start gap-1.5" onclick={newConversation} disabled={busy}>
					<IconPlus class="size-4" />
					New chat
				</Button>
				<Button
					variant="ghost"
					size="icon"
					class="size-8 shrink-0 lg:hidden"
					aria-label="Close conversations sidebar"
					onclick={() => (sidebarOpen = false)}
				>
					<IconPanelLeftClose class="size-4" />
				</Button>
			</div>

			<div class="border-b border-border p-2.5">
				<div class="relative">
					<IconSearch
						class="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground"
					/>
					<Input
						bind:value={convSearch}
						placeholder="Search conversations…"
						aria-label="Search conversations"
						class="h-8 pl-8 text-xs"
					/>
				</div>
			</div>

			<div class="flex-1 overflow-y-auto p-2">
				{#if filteredSessions.length === 0}
					<p class="px-2 py-6 text-center text-xs text-muted-foreground">
						{convSearch.trim() ? 'No matching chats.' : 'No conversations yet.'}
					</p>
				{:else}
					<div class="space-y-0.5">
						{#each filteredSessions as c (c.id)}
							<div
								class={cn(
									'group flex items-center gap-1 rounded-md border border-transparent px-2 py-1.5 transition-colors hover:bg-accent',
									sessionId === c.id && 'border-primary/25 bg-primary/10 text-foreground'
								)}
							>
								<button
									type="button"
									class="min-w-0 flex-1 text-left"
									onclick={() => resume(c.id)}
								>
									<span class="block truncate text-xs font-medium">{c.title || c.id}</span>
									<span class="block text-[10px] text-muted-foreground">
										{relTime(c.updated_at || c.created_at)}
									</span>
								</button>
								<button
									type="button"
									class="shrink-0 rounded p-1 text-muted-foreground opacity-0 transition-opacity hover:bg-destructive/10 hover:text-destructive focus:opacity-100 group-hover:opacity-100"
									aria-label={`Delete conversation ${c.title || c.id}`}
									onclick={(e) => deleteConversation(c.id, e)}
								>
									<IconTrash class="size-3.5" />
								</button>
							</div>
						{/each}
					</div>
				{/if}
			</div>

			<div class="border-t border-border px-3 py-2 text-[10px] text-muted-foreground">
				{chatSessions.length} {chatSessions.length === 1 ? 'conversation' : 'conversations'} saved
			</div>
		</aside>
	{/if}

	<!-- ===================================================== main chat column -->
	<div class="relative flex min-w-0 flex-1 flex-col">
		<!-- Compact header -->
		<header class="flex h-12 shrink-0 items-center justify-between gap-2 border-b border-border px-3">
			<div class="flex min-w-0 items-center gap-2">
				<Button
					variant="ghost"
					size="icon"
					class="size-8 shrink-0"
					aria-label={sidebarOpen ? 'Hide conversations sidebar' : 'Show conversations sidebar'}
					onclick={() => (sidebarOpen = !sidebarOpen)}
				>
					{#if sidebarOpen}
						<IconPanelLeftClose class="size-4" />
					{:else}
						<IconPanelLeftOpen class="size-4" />
					{/if}
				</Button>
				<h1 class="truncate text-sm font-semibold">Chat</h1>
				{#if provider}
					<StatusBadge tone="muted">{provider}{model ? ` · ${model}` : ''}</StatusBadge>
				{/if}
			</div>
			<div class="flex items-center gap-1.5">
				{#if sessionId}
					<Button
						variant="ghost"
						size="sm"
						class="h-7 gap-1 px-2 text-xs text-muted-foreground"
						href={`/research?session=${encodeURIComponent(sessionId)}`}
					>
						<IconExternalLink class="size-3.5" />
						<span class="hidden sm:inline">Audit trail</span>
					</Button>
				{/if}
				<Button
					variant="outline"
					size="sm"
					class="h-7 gap-1 px-2.5 text-xs"
					onclick={newConversation}
					disabled={busy || isEmpty}
				>
					<IconPlus class="size-3.5" />
					New
				</Button>
			</div>
		</header>

		{#if providerError}
			<div class="border-b border-warn/40 bg-warn/10 px-4 py-2 text-xs">
				Could not read the agent config: {providerError}
			</div>
		{/if}
		{#if error}
			<div class="border-b border-loss/40 bg-loss/10 px-4 py-2 text-xs">{error}</div>
		{/if}

		<!-- Transcript scroller -->
		<div
			bind:this={scroller}
			onscroll={onScroll}
			class="relative flex-1 overflow-y-auto px-4 py-6"
		>
			<div class="mx-auto max-w-3xl">
				{#if isEmpty}
					<div class="flex flex-col items-center justify-center py-10 text-center">
						<div
							class="mb-4 flex size-11 items-center justify-center rounded-2xl border border-primary/25 bg-primary/10 text-primary"
						>
							<IconSparkles class="size-5" />
						</div>
						<h2 class="text-2xl font-semibold tracking-tight">Axiom Research Desk</h2>
						<p class="mt-1.5 max-w-md text-sm text-muted-foreground">
							Ask a question directly — every answer runs through the desk's live tools,
							backtests, and data cache, and records its evidence trail.
						</p>

						<div class="mt-8 grid w-full max-w-2xl gap-2.5 text-left sm:grid-cols-2">
							{#each PROMPT_CARDS as card (card.label)}
								{@const CardIcon = card.Icon}
								<button
									type="button"
									class="group flex flex-col gap-1.5 rounded-xl border border-border bg-background/60 p-3.5 text-left transition-colors hover:border-primary/50 hover:bg-accent"
									onclick={() => {
										input = card.prompt;
										composer?.focus?.();
									}}
								>
									<div class="flex items-center gap-2 text-xs font-semibold text-foreground">
										<CardIcon class="size-3.5 text-primary" />
										{card.label}
									</div>
									<p class="line-clamp-2 text-xs text-muted-foreground">{card.prompt}</p>
								</button>
							{/each}
						</div>

						<p class="mt-6 text-xs text-muted-foreground">
							Type <kbd class="rounded border border-border bg-muted px-1.5 py-0.5 font-mono text-[11px]">/</kbd> for quick commands like <code class="font-mono text-[11px]">/stock</code>, <code class="font-mono text-[11px]">/verdict</code>, <code class="font-mono text-[11px]">/backtest</code>, and <code class="font-mono text-[11px]">/compare</code>.
						</p>
					</div>
				{:else}
					<div class="space-y-6">
						{#each thread as turn, i (i)}
							{#if turn.role === 'user'}
								<div class="group flex flex-col items-end gap-1">
									<div
										class="max-w-[85%] rounded-2xl rounded-br-sm border border-primary/25 bg-primary/10 px-4 py-2.5"
									>
										<p class="whitespace-pre-wrap break-words text-sm">{turn.content}</p>
									</div>
									<button
										type="button"
										class="flex items-center gap-1 px-1 text-[10px] text-muted-foreground opacity-0 transition-opacity hover:text-foreground focus:opacity-100 group-hover:opacity-100"
										onclick={() => copyText(turn.content, `u-${i}`)}
									>
										{#if copiedKey === `u-${i}`}
											<IconCheck class="size-3 text-gain" />
											Copied
										{:else}
											<IconCopy class="size-3" />
											Copy
										{/if}
									</button>
								</div>
							{:else}
								{@const stats = toolStats(turn.tools)}
								{@const traceOpen = Boolean(turn.streaming || expandedTools.has(i))}
								<div class="flex flex-col gap-2.5">
									<div class="flex flex-wrap items-center gap-2">
										<StatusBadge tone="info">axiom</StatusBadge>
										{#if elapsed(turn)}
											<span class="tnum text-[11px] text-muted-foreground">{elapsed(turn)}</span>
										{/if}
									</div>

									{#if stats.count > 0}
										<div class="rounded-lg border border-border bg-muted/25">
											<button
												type="button"
												class="flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs text-muted-foreground transition-colors hover:text-foreground"
												onclick={() => toggleToolTrace(i)}
											>
												{#if traceOpen}
													<IconChevronDown class="size-3.5 shrink-0" />
												{:else}
													<IconChevronRight class="size-3.5 shrink-0" />
												{/if}
												<span class="font-medium text-foreground">
													{stats.count} {stats.count === 1 ? 'tool call' : 'tool calls'}
												</span>
												{#if stats.running > 0}
													<span class="inline-flex size-1.5 animate-pulse rounded-full bg-primary"></span>
													<span>running…</span>
												{:else}
													{#if stats.ok > 0}
														<span class="inline-flex items-center gap-1">
															<span class="inline-flex size-1.5 rounded-full bg-gain"></span>
															<span class="tnum">{stats.ok}</span>
														</span>
													{/if}
													{#if stats.fail > 0}
														<span class="inline-flex items-center gap-1">
															<span class="inline-flex size-1.5 rounded-full bg-loss"></span>
															<span class="tnum">{stats.fail}</span>
														</span>
													{/if}
													{#if stats.totalS > 0}
														<span class="tnum">· {stats.totalS.toFixed(1)}s</span>
													{/if}
												{/if}
											</button>

											{#if traceOpen}
												<div class="grid gap-1 border-t border-border px-2.5 py-2">
													{#each turn.tools as t, ti (ti)}
														<div
															class="flex flex-wrap items-center gap-2 rounded-md bg-background/70 px-2.5 py-1.5 text-xs"
														>
															{#if t.status === 'running'}
																<span class="relative flex size-1.5">
																	<span
																		class="absolute inline-flex size-full animate-ping rounded-full bg-primary opacity-70"
																	></span>
																	<span
																		class="relative inline-flex size-1.5 rounded-full bg-primary"
																	></span>
																</span>
															{:else}
																<span
																	class={cn(
																		'inline-flex size-1.5 rounded-full',
																		t.ok ? 'bg-gain' : 'bg-loss'
																	)}
																></span>
															{/if}
															<code class="font-mono text-[11px] font-medium">{t.name}</code>
															{#if t.status === 'running'}
																<span class="text-muted-foreground">running…</span>
															{:else if t.duration_s != null}
																<span class="tnum text-muted-foreground">{t.duration_s}s</span>
															{/if}
															{#if t.summary}
																<span
																	class="min-w-0 flex-1 truncate text-muted-foreground"
																	title={t.summary}
																>
																	{t.summary}
																</span>
															{/if}
														</div>
													{/each}
												</div>
											{/if}
										</div>
									{/if}

									{#if turn.content}
										<div class="max-w-[78ch]">
											<Markdown content={turn.content} />
										</div>
									{:else if turn.streaming}
										<div class="flex items-center gap-2 text-sm text-muted-foreground">
											<span class="size-2 animate-pulse rounded-full bg-primary"></span>
											working…
										</div>
									{/if}

									{#if turn.error}
										<p class="text-xs text-warn">{turn.error}</p>
									{/if}

									{#if !turn.streaming && turn.content}
										<div class="flex flex-wrap items-center gap-1 pt-0.5">
											<Tooltip.Provider>
												<Tooltip.Root>
													<Tooltip.Trigger>
														<Button
															variant="ghost"
															size="sm"
															class="h-6 gap-1 px-2 text-[11px] text-muted-foreground hover:text-foreground"
															onclick={() => copyText(turn.content, `a-${i}`)}
														>
															{#if copiedKey === `a-${i}`}
																<IconCheck class="size-3 text-gain" />
																Copied
															{:else}
																<IconCopy class="size-3" />
																Copy
															{/if}
														</Button>
													</Tooltip.Trigger>
													<Tooltip.Content>Copy reply</Tooltip.Content>
												</Tooltip.Root>
											</Tooltip.Provider>

											{#if !turn.local}
												<Button
													variant="ghost"
													size="sm"
													class="h-6 gap-1 px-2 text-[11px] text-muted-foreground hover:text-foreground"
													onclick={() => regenerate(i)}
													disabled={busy}
												>
													<IconRefresh class="size-3" />
													Regenerate
												</Button>
											{/if}

											{#if turn.meta?.session_id}
												<Button
													variant="ghost"
													size="sm"
													class="h-6 gap-1 px-2 text-[11px] text-muted-foreground hover:text-foreground"
													href={`/research?session=${encodeURIComponent(turn.meta.session_id)}`}
												>
													<IconExternalLink class="size-3" />
													Audit trail →
												</Button>
											{/if}
										</div>
									{/if}
								</div>
							{/if}
						{/each}
					</div>
				{/if}
			</div>
		</div>

		{#if !atBottom && !isEmpty}
			<div class="pointer-events-none absolute right-0 bottom-36 left-0 flex justify-center">
				<Button
					variant="secondary"
					size="sm"
					class="pointer-events-auto h-7 gap-1 rounded-full border border-border shadow-md"
					onclick={() => {
						atBottom = true;
						scrollToBottom(true);
					}}
				>
					<IconArrowDown class="size-3.5" />
					Jump to latest
				</Button>
			</div>
		{/if}

		{#if pending?.kind === 'proposal'}
			<div class="mx-auto w-full max-w-3xl px-4 pb-2">
				<div class="rounded-xl border border-warn/40 bg-warn/10 px-4 py-3">
					<p class="text-sm font-medium">Approval needed</p>
					<p class="mt-0.5 text-sm text-muted-foreground">{pending.summary}</p>
					<p class="mt-1 text-xs text-muted-foreground">
						Nothing has been applied yet. Approving runs it once, here.
					</p>
					<div class="mt-2 flex items-center gap-2">
						<Button size="sm" onclick={() => resolveProposal('approve')} disabled={resolving}>
							{resolving ? 'Applying…' : 'Approve'}
						</Button>
						<Button
							size="sm"
							variant="outline"
							onclick={() => resolveProposal('reject')}
							disabled={resolving}
						>
							Reject
						</Button>
					</div>
				</div>
			</div>
		{/if}

		<!-- ========================================================== composer -->
		<div class="shrink-0 bg-card px-4 pt-2 pb-3">
			<div class="relative mx-auto max-w-3xl">
				{#if showSlashMenu}
					<div
						role="listbox"
						aria-label="Slash commands"
						class="absolute right-0 bottom-full left-0 z-30 mb-2 overflow-hidden rounded-xl border border-border bg-popover shadow-lg"
					>
						<div class="flex items-center justify-between border-b border-border px-3 py-1.5 text-[10px] font-semibold tracking-wider text-muted-foreground uppercase">
							<span>Commands</span>
							<span>↑↓ navigate · Enter select · Esc close</span>
						</div>
						<div class="max-h-64 overflow-y-auto p-1">
							{#each slashMatches as cmd, ci (cmd.name)}
								<button
									type="button"
									role="option"
									aria-selected={ci === slashIndex}
									class={cn(
										'flex w-full items-start justify-between gap-3 rounded-lg px-2.5 py-2 text-left transition-colors',
										ci === slashIndex
											? 'bg-accent text-foreground'
											: 'text-foreground hover:bg-accent/60'
									)}
									onmouseenter={() => (slashIndex = ci)}
									onclick={() => selectSlashCommand(cmd)}
								>
									<div class="min-w-0">
										<div class="flex items-center gap-2">
											<code class="font-mono text-xs font-semibold text-primary">/{cmd.name}</code>
											<span class="truncate font-mono text-[10px] text-muted-foreground">
												{cmd.usage}
											</span>
										</div>
										<p class="mt-0.5 text-xs text-muted-foreground">{cmd.description}</p>
									</div>
								</button>
							{/each}
						</div>
					</div>
				{/if}

				<div
					class="rounded-2xl border border-border bg-background shadow-sm transition-colors focus-within:border-primary/60"
				>
					<Textarea
						bind:this={composer}
						bind:value={input}
						oninput={onInput}
						onkeydown={onKeydown}
						rows={composerRows}
						placeholder="Ask the desk anything…  Type / for commands"
						class="min-h-[3.25rem] resize-none border-0 bg-transparent px-3.5 pt-3 pb-1 text-sm shadow-none focus-visible:ring-0"
						disabled={busy}
					/>
					<div class="flex items-center justify-between gap-2 px-2.5 pt-1 pb-2">
						<div class="flex items-center gap-2">
							<Button
								variant="ghost"
								size="sm"
								class="h-7 gap-1 px-2 text-xs text-muted-foreground hover:text-foreground"
								onclick={() => {
									slashOpenForced = !slashOpenForced;
									slashDismissed = false;
									slashIndex = 0;
									composer?.focus?.();
								}}
								disabled={busy}
							>
								<IconSlash class="size-3.5" />
								Commands
							</Button>
							<span class="hidden text-[11px] text-muted-foreground sm:inline">
								{provider ? `${provider} · ${model || 'no model set'}` : 'no provider configured'}
							</span>
						</div>
						<div class="flex items-center gap-1.5">
							<span class="hidden text-[10px] text-muted-foreground md:inline">
								Shift+Enter newline
							</span>
							{#if busy}
								<Button variant="outline" size="sm" class="h-8 gap-1.5 rounded-xl px-3" onclick={stop}>
									<IconSquare class="size-3.5" />
									Stop
								</Button>
							{:else}
								<Button size="sm" class="h-8 gap-1.5 rounded-xl px-3" onclick={send} disabled={!canSend}>
									<IconSend class="size-3.5" />
									Send
								</Button>
							{/if}
						</div>
					</div>
				</div>

				<p class="mt-1.5 text-center text-[10px] text-muted-foreground">
					Simulator figures are model output — check calibration before treating a level as an observation.
				</p>
			</div>
		</div>
	</div>
</div>
