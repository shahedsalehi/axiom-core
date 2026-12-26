<script>
	import '../app.css';
	// themes.css layers shadcn's own palettes + the switchable base colours over
	// app.css's structure, so it must come after it.
	import '../themes.css';
	import ThemePicker from '$lib/components/app/theme-picker.svelte';
	import { page } from '$app/state';
	import { goto } from '$app/navigation';
	import { api } from '$lib/api';
	import { auth, getMe, logout } from '$lib/auth.js';
	import { onMount, onDestroy } from 'svelte';
	import { cn } from '$lib/utils.js';

	// shadcn-svelte shell primitives. The sidebar owns navigation (and its own
	// Sheet on mobile), the command palette owns global search.
	import { Toaster } from '$lib/components/ui/sonner/index.js';
	import * as Sidebar from '$lib/components/ui/sidebar/index.js';
	import * as Command from '$lib/components/ui/command/index.js';
	import * as Dialog from '$lib/components/ui/dialog/index.js';
	import * as DropdownMenu from '$lib/components/ui/dropdown-menu/index.js';
	import * as Tooltip from '$lib/components/ui/tooltip/index.js';
	import * as Avatar from '$lib/components/ui/avatar/index.js';
	import * as Breadcrumb from '$lib/components/ui/breadcrumb/index.js';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Separator } from '$lib/components/ui/separator/index.js';
	import { ScrollArea } from '$lib/components/ui/scroll-area/index.js';

	// One small icon per route: the rail collapses to icons only, so every item
	// needs one to stay recognisable (and to have a tooltip target).
	import IconDashboard from '@lucide/svelte/icons/layout-dashboard';
	import IconMarket from '@lucide/svelte/icons/chart-candlestick';
	import IconCrypto from '@lucide/svelte/icons/bitcoin';
	import IconPortfolio from '@lucide/svelte/icons/wallet';
	import IconPlans from '@lucide/svelte/icons/clipboard-list';
	import IconChat from '@lucide/svelte/icons/message-circle';
	import IconResearch from '@lucide/svelte/icons/microscope';
	import IconEval from '@lucide/svelte/icons/clipboard-check';
	import IconIdeas from '@lucide/svelte/icons/lightbulb';
	import IconExplain from '@lucide/svelte/icons/circle-help';
	import IconMemos from '@lucide/svelte/icons/notebook-pen';
	import IconExperiments from '@lucide/svelte/icons/flask-conical';
	import IconJournal from '@lucide/svelte/icons/book-open';
	import IconPanel from '@lucide/svelte/icons/message-square';
	import IconDag from '@lucide/svelte/icons/git-branch';
	import IconVoice from '@lucide/svelte/icons/mic';
	import IconAnalytics from '@lucide/svelte/icons/chart-no-axes-combined';
	import IconBacktest from '@lucide/svelte/icons/history';
	import IconBuilder from '@lucide/svelte/icons/blocks';
	import IconStrategies from '@lucide/svelte/icons/list-checks';
	import IconMarketplace from '@lucide/svelte/icons/store';
	import IconBrokers from '@lucide/svelte/icons/plug';
	import IconBlotter from '@lucide/svelte/icons/table-2';
	import IconShortLocate from '@lucide/svelte/icons/trending-down';
	import IconStress from '@lucide/svelte/icons/gauge';
	import IconData from '@lucide/svelte/icons/database';
	import IconSurveillance from '@lucide/svelte/icons/radar';
	import IconUnusual from '@lucide/svelte/icons/activity';
	import IconCalendar from '@lucide/svelte/icons/calendar-days';
	import IconReport from '@lucide/svelte/icons/file-chart-column';
	import IconRuns from '@lucide/svelte/icons/repeat';
	import IconLogs from '@lucide/svelte/icons/scroll-text';
	import IconAudit from '@lucide/svelte/icons/file-search';
	import IconPrompts from '@lucide/svelte/icons/braces';
	import IconSkills from '@lucide/svelte/icons/graduation-cap';
	import IconJobs from '@lucide/svelte/icons/clock';
	import IconUsers from '@lucide/svelte/icons/users';
	import IconSettings from '@lucide/svelte/icons/settings';
	import IconDoctor from '@lucide/svelte/icons/stethoscope';
	import IconPuzzle from '@lucide/svelte/icons/puzzle';
	import IconSearch from '@lucide/svelte/icons/search';
	import IconSun from '@lucide/svelte/icons/sun';
	import IconMoon from '@lucide/svelte/icons/moon';
	import IconKey from '@lucide/svelte/icons/key-round';
	import IconSignOut from '@lucide/svelte/icons/log-out';
	import IconChevrons from '@lucide/svelte/icons/chevrons-up-down';

	let { children } = $props();

	const isStandalone = $derived(
		page.url.pathname.startsWith('/login') ||
			page.url.pathname.startsWith('/password') ||
			page.url.pathname.startsWith('/share/')
	);

	let health = $state(null);
	let meta = $state(null);
	let enabledModules = $state(null);
	let pluginUiItems = $state([]);
	let drawerOpen = $state(false);
	let authState = $state({ enabled: false, authenticated: false, user: null, role: null, display_name: null, must_change_password: false });

	// Global search state. The query is the Command palette's input value; the
	// results still come from the same `api.search` call as the hand-rolled bar.
	let searchQuery = $state('');
	let searchResults = $state([]);
	let searchOpen = $state(false);
	let searchLoading = $state(false);
	let searchError = $state('');
	let searchDebounce = null;
	// Monotonic id for the in-flight palette query (last write wins).
	let searchSeq = 0;

	// Core research desk navigation + dynamic Plugins section.
	// Optional/domain/experimental plugins appear automatically when enabled.
	const baseNav = [
		// 1. Research
		{ href: '/', label: 'Home', section: 'Research', Icon: IconDashboard },
		{ href: '/research', label: 'Research', section: 'Research', Icon: IconResearch, module: 'agent' },
		{ href: '/stock-research', label: 'Stock Research', section: 'Research', Icon: IconMarket, module: 'agent' },
		{ href: '/chat', label: 'Chat', section: 'Research', Icon: IconChat, module: 'agent' },
		{ href: '/plans', label: 'Plans', section: 'Research', Icon: IconPlans, module: 'plans' },
		{ href: '/experiments', label: 'Experiments', section: 'Research', Icon: IconExperiments },
		{ href: '/research/eval', label: 'Evaluation', section: 'Research', Icon: IconEval, secondary: true },

		// 2. Backtest & Data
		{ href: '/data', label: 'Market Data', section: 'Backtest & Data', Icon: IconData },
		{ href: '/backtest', label: 'Backtest', section: 'Backtest & Data', Icon: IconBacktest, module: 'backtests' },
		{ href: '/analytics', label: 'Analytics', section: 'Backtest & Data', Icon: IconAnalytics },
		{ href: '/strategies', label: 'Strategies', section: 'Backtest & Data', Icon: IconStrategies, module: 'library' },

		// 3. Plugins (dynamic UI entries injected below from enabled plugins)
		{ href: '/plugins', label: 'Manage Plugins', section: 'Plugins', Icon: IconMarketplace, module: 'plugins' },
		{ href: '/skills', label: 'Skills', section: 'Plugins', Icon: IconSkills, module: 'skills' },

		// 4. System
		{ href: '/jobs', label: 'Jobs', section: 'System', Icon: IconJobs, module: 'jobs' },
		{ href: '/audit', label: 'Audit', section: 'System', Icon: IconAudit, module: 'audit' },
		{ href: '/prompts', label: 'Prompts', section: 'System', Icon: IconPrompts, module: 'prompts', secondary: true },
		{ href: '/doctor', label: 'Doctor', section: 'System', Icon: IconDoctor },
		{ href: '/settings', label: 'Settings', section: 'System', Icon: IconSettings },
		{ href: '/users', label: 'Users', section: 'System', Icon: IconUsers, adminOnly: true }
	];

	const nav = $derived([
		...baseNav,
		...pluginUiItems.flatMap((p) => {
			if (Array.isArray(p.links) && p.links.length > 0) {
				return p.links.map((l) => ({
					href: l.href,
					label: l.label,
					section: 'Plugins',
					Icon: IconPuzzle
				}));
			}
			return [
				{
					href: `/ext/${encodeURIComponent(p.slug)}`,
					label: p.label || p.slug,
					section: 'Plugins',
					Icon: IconPuzzle
				}
			];
		})
	]);

	const sectionOrder = ['Research', 'Backtest & Data', 'Plugins', 'System'];

	// Keyboard-first navigation: 'g' then a route key.
	const keys = {
		b: '/backtest', p: '/portfolio', s: '/strategies',
		a: '/analytics', d: '/data', r: '/runs',
		e: '/economy', l: '/economy/lab',
		x: '/research', g: '/settings', h: '/', c: '/events',
		u: '/audit', y: '/prompts'
	};
	let pending = null;
	// 'g' starts a two-key chord. Without this a stale 'g' stayed armed forever, so a
	// 'd' typed minutes later jumped to /data instead of doing nothing.
	let pendingTimer = null;

	function armPending() {
		pending = 'g';
		if (pendingTimer) clearTimeout(pendingTimer);
		pendingTimer = setTimeout(() => (pending = null), 1500);
	}

	function clearPending() {
		pending = null;
		if (pendingTimer) {
			clearTimeout(pendingTimer);
			pendingTimer = null;
		}
	}

	let unsubscribeAuth = null;
	let authChecked = $state(false);

	onMount(async () => {
		unsubscribeAuth = auth.subscribe((v) => (authState = v));
		// single boot probe — cheap when auth disabled
		try {
			const me = await getMe();
			if (me?.enabled && !me?.authenticated) {
				const cur = page.url.pathname + page.url.search;
				if (
					!page.url.pathname.startsWith('/login') &&
					!page.url.pathname.startsWith('/share/')
				) {
					await goto(`/login?next=${encodeURIComponent(cur)}`, { replaceState: true });
				}
			} else if (me?.enabled && me?.authenticated && me?.must_change_password) {
				// A forced password change gates every other /api call (403), so send
				// the user straight to the change screen instead of a wall of errors.
				const cur = page.url.pathname + page.url.search;
				if (!page.url.pathname.startsWith('/password')) {
					await goto(`/password?next=${encodeURIComponent(cur)}&forced=1`, { replaceState: true });
				}
			}
		} catch {
			/* probe failure -> treat as disabled */
		}
		authChecked = true;
		// The theme and base colour are applied by the pre-paint script in app.html and
		// owned by <ThemePicker /> below. Nothing is read or applied here.

		window.addEventListener('keydown', onGlobalKeydown);
		window.addEventListener('axiom:plugins-changed', refreshPluginUiNav);
	});

	async function refreshPluginUiNav() {
		if (!canReadDesk) return;
		try {
			const res = await api.extPlugins.uiNav();
			if (Array.isArray(res?.plugins)) pluginUiItems = res.plugins;
		} catch {
			/* ignore transient refresh failure */
		}
	}

	const canReadDesk = $derived(
		!authState.enabled || (authState.authenticated && !authState.must_change_password)
	);

	$effect(() => {
		if (!authChecked) return;
		const readDesk = canReadDesk;
		let active = true;
		Promise.allSettled([
			api.health(),
			readDesk ? api.meta() : null,
			readDesk ? api.extPlugins.uiNav() : null
		]).then(([healthResult, metaResult, uiNavResult]) => {
			if (!active) return;
			health = healthResult.status === 'fulfilled' ? healthResult.value : { status: 'down' };
			meta = metaResult.status === 'fulfilled' ? metaResult.value : null;
			const names = health?.modules?.names;
			enabledModules = Array.isArray(names) ? new Set(names) : null;
			if (uiNavResult.status === 'fulfilled' && Array.isArray(uiNavResult.value?.plugins)) {
				pluginUiItems = uiNavResult.value.plugins;
			}
		});
		return () => {
			active = false;
		};
	});

	// `onMount` cannot return cleanup from an async callback (the return value would be a
	// Promise, which Svelte ignores), so teardown lives here. It used to be absent
	// entirely: the auth store kept this component subscribed after teardown and the
	// keydown listener stayed on `window`, so every later auth change wrote to a dead
	// component and the shell leaked a handler per remount.
	onDestroy(() => {
		unsubscribeAuth?.();
		unsubscribeAuth = null;
		window.removeEventListener('keydown', onGlobalKeydown);
		window.removeEventListener('axiom:plugins-changed', refreshPluginUiNav);
		if (pendingTimer) clearTimeout(pendingTimer);
	});

	async function handleLogout() {
		try {
			await logout();
		} catch {
			/* ignore */
		}
		await goto('/login', { replaceState: true });
	}

	const path = $derived(page.url.pathname);

	// Plan P3-2: the Lab surface is collapsed by default. 40+ items in one column made the
	// three that matter (Today, Plans, Journal) hard to find; the routes are unchanged, so
	// nothing is lost and `verify_ui` still renders every page.
	let labOpen = $state(false);

	const isAdmin = $derived(authState.enabled && authState.authenticated && authState.role === 'admin');

	const visibleNav = $derived(
		nav.filter(
			(item) =>
				(!item.adminOnly || isAdmin) &&
				(!item.module || !enabledModules || enabledModules.has(item.module))
		)
	);

	const sections = $derived.by(() =>
		sectionOrder
			.map((label) => ({
				label,
				items: visibleNav.filter((item) => item.section === label && !item.secondary)
			}))
			.filter((section) => section.items.length > 0)
	);

	const labItems = $derived(visibleNav.filter((item) => item.secondary));

	// The palette lists the same routes as a command menu. Filtering is ours
	// (the Command root runs with shouldFilter={false} so the server results are
	// never filtered away by cmdk).
	const paletteSections = $derived.by(() => {
		const q = searchQuery.trim().toLowerCase();
		return sectionOrder
			.map((label) => ({
				label,
				items: visibleNav.filter(
					(item) =>
						item.section === label &&
						(!q || item.label.toLowerCase().includes(q) || label.toLowerCase().includes(q))
				)
			}))
			.filter((section) => section.items.length > 0);
	});

	function isActive(href) {
		if (href === '/') return path === '/';
		const under = path === href || path.startsWith(`${href}/`);
		if (!under) return false;
		// Nested routes (e.g. /economy/lab) previously highlighted BOTH the parent and the
		// child. Only the deepest matching nav entry is the current page.
		return !nav.some(
			(other) =>
				other.href !== href &&
				other.href.startsWith(`${href}/`) &&
				(path === other.href || path.startsWith(`${other.href}/`))
		);
	}

	// Header location crumb: the deepest nav entry the current path sits under.
	const current = $derived.by(() => {
		let match = null;
		for (const item of nav) {
			if (item.adminOnly && !isAdmin) continue;
			if (item.href === '/') {
				if (path === '/') match = item;
				continue;
			}
			if (path === item.href || path.startsWith(`${item.href}/`)) {
				if (!match || item.href.length > match.href.length) match = item;
			}
		}
		return match;
	});
	const currentLabel = $derived(current?.label ?? 'Axiom');
	const currentSection = $derived(current?.section ?? 'Research Desk');

	const userLabel = $derived(authState.display_name || authState.user || '');
	// 'Axiom Research Desk' -> 'AT' when we have no account to name.
	const userInitials = $derived(
		userLabel
			.split(/[\s._-]+/)
			.filter(Boolean)
			.slice(0, 2)
			.map((part) => part[0])
			.join('')
			.toUpperCase() || 'AX'
	);

	// The shadcn Sidebar renders its own Sheet below `md`; `drawerOpen` mirrors
	// whatever that Sheet is doing, because the legacy stylesheet still keys its
	// scroll lock off the `.drawer-open` body class.
	let navTriggerEl = $state(null);
	let lastPath = null;

	$effect(() => {
		// The shadcn Sidebar renders its own Sheet below `md`; `drawerOpen` mirrors
		// whatever that Sheet is doing, because the legacy stylesheet still keys its
		// scroll lock off the `.drawer-open` body class.
		//
		// Observe body's DIRECT children only. The Sheet portal is inserted/removed
		// there, while the old `subtree: true` observer re-ran a whole-document
		// querySelector on every mutation anywhere — every streamed log line, table row
		// and quote tick during live updates. The signal we need is one child appearing
		// or disappearing, not every text node in the page changing.
		const sync = () => (drawerOpen = !!document.querySelector('[data-slot="sidebar"][data-mobile="true"]'));
		const observer = new MutationObserver(sync);
		observer.observe(document.body, { childList: true });
		sync();
		return () => observer.disconnect();
	});

	$effect(() => {
		if (typeof document !== 'undefined') {
			document.body.classList.toggle('drawer-open', drawerOpen);
		}
	});

	$effect(() => {
		// Close the mobile sheet on navigation, the way the hand-rolled drawer
		// closed itself. The toggle lives inside the Sidebar, so we drive its
		// trigger rather than poking at the sidebar's internals.
		const p = path;
		if (lastPath !== null && lastPath !== p && drawerOpen) navTriggerEl?.click();
		lastPath = p;
	});

	// The old bar debounced at 250ms and only searched from two characters up.
	$effect(() => {
		const q = searchQuery;
		const trimmed = q.trim();
		if (trimmed.length < 2) {
			searchResults = [];
			searchLoading = false;
			searchError = '';
			return;
		}
		searchLoading = true;
		searchError = '';
		searchDebounce = setTimeout(() => runSearch(q), 250);
		return () => {
			if (searchDebounce) clearTimeout(searchDebounce);
		};
	});

	function onGlobalKeydown(e) {
		// ⌘K / Ctrl-K owns the command palette, even from inside an input.
		if ((e.metaKey || e.ctrlKey) && (e.key === 'k' || e.key === 'K')) {
			e.preventDefault();
			clearPending();
			searchOpen = !searchOpen;
			return;
		}
		// While the mobile sheet is open the shell owns the keyboard; the Sheet
		// handles its own Escape.
		if (drawerOpen) return;
		const t = e.target;
		if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable)) return;
		if (searchOpen) {
			if (e.key === 'Escape') searchOpen = false;
			return;
		}
		if (pending) {
			if (e.key === 'Escape') {
				clearPending();
				return;
			}
			const href = keys[e.key];
			clearPending();
			if (href) {
				e.preventDefault();
				goto(href);
			}
			return;
		}
		// '/' opens the palette (it focuses the palette's input), which is where
		// the hand-rolled search box used to put the focus.
		if (e.key === '/') {
			e.preventDefault();
			searchOpen = true;
			return;
		}
		if (e.key === 'g') armPending();
	}

	async function runSearch(q) {
		const trimmed = q.trim();
		if (trimmed.length < 2) {
			searchResults = [];
			searchLoading = false;
			searchError = '';
			return;
		}
		// Only the newest query may publish. Typing "appl" and then "apple" starts two
		// requests, and the first can land last: without this sequence guard the palette
		// showed results for a prefix the user had already replaced.
		const seq = ++searchSeq;
		searchLoading = true;
		searchError = '';
		try {
			const r = await api.search(trimmed, 20);
			if (seq !== searchSeq) return;
			searchResults = (r.results || []).slice(0, 10);
		} catch (e) {
			if (seq !== searchSeq) return;
			searchError = e.message || 'search failed';
			searchResults = [];
		} finally {
			if (seq === searchSeq) searchLoading = false;
		}
	}

	function closeSearch() {
		searchOpen = false;
		searchQuery = '';
		searchResults = [];
	}

	function closeSearchAndGo(href) {
		closeSearch();
		goto(href);
	}

	function selectResult(r) {
		const href = r.href;
		closeSearch();
		if (href) goto(href);
	}
</script>

{#if isStandalone}
	<main class="min-h-screen bg-background text-foreground">
		{@render children()}
	</main>
	<Toaster richColors position="top-right" />
{:else}
<Sidebar.Provider>
	<Sidebar.Root collapsible="icon">
		<Sidebar.Header>
			<Sidebar.Menu>
				<Sidebar.MenuItem>
					<Sidebar.MenuButton size="lg" tooltipContent="Axiom Research Desk">
						{#snippet child({ props })}
							<a href="/" {...props}>
								<span class="flex aspect-square size-8 items-center justify-center rounded-lg bg-primary text-xs font-bold text-primary-foreground">
									AX
								</span>
								<span class="grid flex-1 text-left text-sm leading-tight">
									<span class="truncate font-semibold">Axiom Research Desk</span>
									<span class="truncate text-xs text-muted-foreground">
										{meta ? `v${meta.version}` : 'Research desk'}
									</span>
								</span>
							</a>
						{/snippet}
					</Sidebar.MenuButton>
				</Sidebar.MenuItem>
			</Sidebar.Menu>
		</Sidebar.Header>

		<Sidebar.Content>
			<ScrollArea
				class="min-h-0 flex-1 [&_[data-slot=scroll-area-viewport]]:[scrollbar-width:none] [&_[data-slot=scroll-area-viewport]]:[&::-webkit-scrollbar]:hidden"
			>
				{#each sections as section (section.label)}
					<Sidebar.Group>
						<Sidebar.GroupLabel>{section.label}</Sidebar.GroupLabel>
						<Sidebar.GroupContent>
							<Sidebar.Menu>
								{#each section.items as { href, label, Icon } (href)}
									<Sidebar.MenuItem>
										<Sidebar.MenuButton isActive={isActive(href)} tooltipContent={label}>
											{#snippet child({ props })}
												<a {href} {...props}>
													<Icon />
													<span>{label}</span>
												</a>
											{/snippet}
										</Sidebar.MenuButton>
									</Sidebar.MenuItem>
								{/each}
							</Sidebar.Menu>
						</Sidebar.GroupContent>
					</Sidebar.Group>
				{/each}
				{#if labItems.length > 0}
					<Sidebar.Group>
						<button
							type="button"
							class="flex w-full items-center justify-between rounded-md px-2 py-1 text-xs font-medium text-muted-foreground hover:text-foreground"
							onclick={() => (labOpen = !labOpen)}
							aria-expanded={labOpen}
							title="Secondary & Quant Lab tools"
						>
							<span>More &amp; Lab</span>
							<span aria-hidden="true">{labOpen ? '−' : '+'}</span>
						</button>
						{#if labOpen}
							<Sidebar.GroupContent>
								<Sidebar.Menu>
									{#each labItems as { href, label, Icon } (href)}
										<Sidebar.MenuItem>
											<Sidebar.MenuButton isActive={isActive(href)} tooltipContent={label}>
												{#snippet child({ props })}
													<a {href} {...props}>
														<Icon />
														<span>{label}</span>
													</a>
												{/snippet}
											</Sidebar.MenuButton>
										</Sidebar.MenuItem>
									{/each}
								</Sidebar.Menu>
							</Sidebar.GroupContent>
						{/if}
					</Sidebar.Group>
				{/if}
			</ScrollArea>
		</Sidebar.Content>

		{#if authState.enabled && authState.authenticated}
			<Sidebar.Footer>
				<Sidebar.Menu>
					<Sidebar.MenuItem>
						<DropdownMenu.Root>
							<DropdownMenu.Trigger>
								{#snippet child({ props })}
									<Sidebar.MenuButton size="lg" {...props}>
										<Avatar.Root size="sm" class="rounded-lg">
											<Avatar.Fallback class="rounded-lg bg-primary text-xs font-semibold text-primary-foreground">
												{userInitials}
											</Avatar.Fallback>
										</Avatar.Root>
										<span class="grid flex-1 text-left text-sm leading-tight">
											<span class="truncate font-medium">{userLabel}</span>
											<span class="truncate text-xs text-muted-foreground">
												{authState.role === 'admin' ? 'Administrator' : 'Member'}
											</span>
										</span>
										<IconChevrons class="ms-auto size-4" />
									</Sidebar.MenuButton>
								{/snippet}
							</DropdownMenu.Trigger>
							<DropdownMenu.Content side="top" align="start" sideOffset={8} class="w-56">
								<DropdownMenu.Label>
									<span class="flex flex-col gap-0.5">
										<span class="truncate text-sm font-medium text-foreground">{userLabel}</span>
										{#if authState.user}
											<span class="truncate text-xs text-muted-foreground">@{authState.user}</span>
										{/if}
									</span>
								</DropdownMenu.Label>
								<DropdownMenu.Separator />
								<DropdownMenu.Item>
									{#snippet child({ props })}
										<a href={authState.must_change_password ? '/password?forced=1' : '/password'} {...props}>
											<IconKey />
											{authState.must_change_password ? 'Set password' : 'Change password'}
										</a>
									{/snippet}
								</DropdownMenu.Item>
								<DropdownMenu.Separator />
								<DropdownMenu.Item variant="destructive" onSelect={() => handleLogout()}>
									<IconSignOut />
									Sign out
								</DropdownMenu.Item>
							</DropdownMenu.Content>
						</DropdownMenu.Root>
					</Sidebar.MenuItem>
				</Sidebar.Menu>
			</Sidebar.Footer>
		{/if}

		<Sidebar.Rail />
	</Sidebar.Root>

	<Sidebar.Inset>
		<header class="sticky top-0 z-20 flex h-14 shrink-0 items-center gap-2 border-b border-border bg-background/95 px-3 backdrop-blur md:px-4">
			<Sidebar.Trigger bind:ref={navTriggerEl} aria-label="Toggle navigation" />
			<Separator orientation="vertical" class="mx-1 h-5" />
			<Breadcrumb.Root class="hidden min-w-0 sm:block">
				<Breadcrumb.List class="flex-nowrap">
					<Breadcrumb.Item class="shrink-0 text-xs">{currentSection}</Breadcrumb.Item>
					<Breadcrumb.Separator />
					<Breadcrumb.Item class="min-w-0">
						<Breadcrumb.Page class="truncate text-xs font-medium">{currentLabel}</Breadcrumb.Page>
					</Breadcrumb.Item>
				</Breadcrumb.List>
			</Breadcrumb.Root>

			<div class="ms-auto flex shrink-0 items-center gap-2">
				<Button
					variant="outline"
					size="sm"
					class="gap-2 text-muted-foreground"
					aria-label="Global search"
					onclick={() => (searchOpen = true)}
				>
					<IconSearch class="size-4" />
					<span class="hidden sm:inline">Search</span>
					<span class="hidden font-mono text-[10px] tracking-wider md:inline">⌘K</span>
				</Button>

				<span
					class="flex items-center gap-1.5"
					title={health === null
						? 'Checking the backend…'
						: health.status === 'ok'
							? 'Backend online'
							: 'Backend offline'}
				>
					<span
						class={cn(
							'size-2 shrink-0 rounded-full',
							health === null ? 'bg-muted-foreground/50' : health.status === 'ok' ? 'bg-gain' : 'bg-loss'
						)}
						aria-hidden="true"
					></span>
					<span class="sr-only">
						{health === null ? 'Checking backend' : health.status === 'ok' ? 'Backend online' : 'Backend offline'}
					</span>
					<span class="hidden text-xs text-muted-foreground sm:inline" aria-hidden="true">
						API {health === null ? '…' : health.status === 'ok' ? 'online' : 'offline'}
					</span>
				</span>

				{#if meta}
					<span class="hidden text-xs text-muted-foreground xl:inline" aria-hidden="true">
						· v{meta.version} · {meta.universe_size} symbols
					</span>
				{/if}

				<ThemePicker />
			</div>
		</header>

		<div class="min-w-0 flex-1 px-3 py-4 md:px-6 md:py-6">
			<div class="mx-auto w-full max-w-[1680px]">{@render children()}</div>
		</div>
	</Sidebar.Inset>

	<Dialog.Root bind:open={searchOpen}>
		<Dialog.Content class="top-1/3 translate-y-0 overflow-hidden p-0 sm:max-w-lg" showCloseButton={false}>
			<Dialog.Header class="sr-only">
				<Dialog.Title>Global search</Dialog.Title>
				<Dialog.Description>Search pages, plans, ideas, memos, journals and runs.</Dialog.Description>
			</Dialog.Header>
			<Command.Root shouldFilter={false} loop>
				<Command.Input
					bind:value={searchQuery}
					placeholder="Search pages, plans, ideas, memos…"
					aria-label="Global search"
					autofocus
				/>
				<Command.List>
					<Command.Empty>No matches for “{searchQuery}”.</Command.Empty>
					{#if searchLoading}
						<Command.Loading class="px-2 py-6 text-center text-sm text-muted-foreground">
							Searching…
						</Command.Loading>
					{/if}
					{#if searchError}
						<div class="px-2 py-3 text-center text-xs text-destructive">{searchError}</div>
					{/if}

					{#each paletteSections as section (section.label)}
						<Command.Group heading={section.label}>
							{#each section.items as { href, label, Icon } (href)}
								<Command.Item value={`page:${href}`} onSelect={() => closeSearchAndGo(href)}>
									<Icon />
									<span class="truncate">{label}</span>
								</Command.Item>
							{/each}
						</Command.Group>
					{/each}

					{#if searchResults.length}
						<Command.Separator />
						<Command.Group heading="Results">
							{#each searchResults as r (r.kind + r.id)}
								<Command.Item value={`result:${r.kind}:${r.id}`} onSelect={() => selectResult(r)}>
									<span class="rounded border border-border bg-muted px-1.5 py-0.5 text-[10px] font-medium tracking-wide text-muted-foreground uppercase">
										{r.kind}
									</span>
									<span class="min-w-0 flex-1 truncate">{r.title || r.id}</span>
									{#if r.symbol}
										<span class="text-xs text-muted-foreground">{r.symbol}</span>
									{/if}
									{#if r.date}
										<span class="text-xs text-muted-foreground">{r.date}</span>
									{/if}
									{#if r.snippet}
										<span class="hidden max-w-[45%] truncate text-xs text-muted-foreground lg:inline">
											{r.snippet}
										</span>
									{/if}
								</Command.Item>
							{/each}
						</Command.Group>
					{/if}
				</Command.List>
			</Command.Root>
		</Dialog.Content>
	</Dialog.Root>
	<Toaster richColors position="top-right" />
</Sidebar.Provider>
{/if}
