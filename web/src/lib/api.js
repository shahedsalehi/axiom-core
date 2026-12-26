import { auth } from './auth.js';

const BASE = import.meta.env.DEV ? '/api' : '/api';

let _authEnabled = false;
auth.subscribe((v) => {
	_authEnabled = !!v?.enabled;
});

async function request(path, options = {}) {
	const { timeoutMs, ...fetchOptions } = options;
	const controller = new AbortController();
	const timer = timeoutMs ? setTimeout(() => controller.abort(), timeoutMs) : null;
	let res;
	try {
		res = await fetch(`${BASE}${path}`, {
			credentials: 'same-origin',
			headers: { 'Content-Type': 'application/json' },
			signal: controller.signal,
			...fetchOptions
		});
	} catch (e) {
		if (timer && controller.signal.aborted) {
			throw new Error(`request timed out after ${Math.round(timeoutMs / 1000)}s`);
		}
		throw e;
	} finally {
		if (timer) clearTimeout(timer);
	}
	if (res.status === 401) {
		const isAuthRoute = path.startsWith('/auth/') || path.startsWith('/portal/');
		const onLoginPage =
			typeof window !== 'undefined' &&
			(window.location.pathname.startsWith('/login') || window.location.pathname.startsWith('/portal'));
		if (!isAuthRoute && !onLoginPage && _authEnabled) {
			if (typeof window !== 'undefined') {
				const next = encodeURIComponent(window.location.pathname + window.location.search);
				window.location.assign(`/login?next=${next}`);
			}
		}
	}
	if (!res.ok) {
		let detail = `HTTP ${res.status}`;
		let code = '';
		try {
			const body = await res.json();
			if (body?.detail) detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail);
			else if (body?.error) detail = String(body.error);
			else if (body?.code) detail = String(body.code);
			if (body?.code) code = String(body.code);
			// Pending forced password change: the middleware answers 403 with
			// {"code":"password_change_required"} so the SPA can route to the change
			// screen instead of showing a raw error. Mirrors the 401 redirect above.
			if (
				res.status === 403 &&
				code === 'password_change_required' &&
				!path.startsWith('/auth/') &&
				typeof window !== 'undefined'
			) {
				const onPasswordPage = window.location.pathname.startsWith('/password');
				if (!onPasswordPage) {
					const next = encodeURIComponent(window.location.pathname + window.location.search);
					window.location.assign(`/password?next=${next}`);
				}
			}
		} catch {
			/* ignore */
		}
		const err = new Error(detail);
		err.status = res.status;
		if (code) err.code = code;
		throw err;
	}
	// A couple of audit endpoints answer text/plain on purpose (the raw call
	// bodies, which are meant to be copied or diffed). `res.json()` on those
	// threw a parse error that looked like a server fault, so read by content
	// type: JSON unless the server said otherwise.
	const ctype = res.headers.get('content-type') || '';
	if (ctype && !ctype.includes('json')) return res.text();
	return res.json();
}

export const api = {
	// --- auth / multi-user ---------------------------------------------------
	listUsers: () => request('/admin/users'),
	createUser: (body) => request('/admin/users', { method: 'POST', body: JSON.stringify(body) }),
	updateUser: (id, body) =>
		request(`/admin/users/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(body) }),
	resetUserPassword: (id, body) =>
		request(`/admin/users/${encodeURIComponent(id)}/password`, {
			method: 'POST',
			body: JSON.stringify(body)
		}),
	deleteUser: (id) => request(`/admin/users/${encodeURIComponent(id)}`, { method: 'DELETE' }),
	changePassword: (current, next) =>
		request('/auth/password', {
			method: 'POST',
			body: JSON.stringify({ current_password: current, new_password: next })
		}),

	health: () => request('/health'),
	// --- the swing desk (plan P1/P3) ------------------------------------------
	today: (fx = null) => request(fx ? `/today?fx_cad_usd=${fx}` : '/today'),
	portfolioPolicy: () => request('/portfolio/policy'),
	savePortfolioPolicy: (body) => request('/portfolio/policy', { method: 'PUT', body: JSON.stringify(body) }),
	portfolioPositions: (status = 'open') => request(`/portfolio/positions?status=${encodeURIComponent(status)}`),
	patchPortfolioPosition: (id, body) =>
		request(`/portfolio/positions/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(body) }),
	importHoldings: (body) => request('/portfolio/import', { method: 'POST', body: JSON.stringify(body) }),
	allocation: (params = {}) =>
		request('/portfolio/allocation?' + new URLSearchParams(Object.entries(params)).toString()),
	portfolioSync: (body = {}) => request('/portfolio/sync', { method: 'POST', body: JSON.stringify(body) }),
	sizeIdea: (body) => request('/portfolio/size', { method: 'POST', body: JSON.stringify(body) }),
	portfolioShadows: (status) =>
		request('/portfolio/shadows' + (status ? `?status=${encodeURIComponent(status)}` : '')),
	evaluateShadows: (body = {}) =>
		request('/portfolio/shadows/evaluate', { method: 'POST', body: JSON.stringify(body) }),
	weeklyReview: () => request('/portfolio/weekly-review'),
	recordNavCashFlows: (day, payload) =>
		request(`/portfolio/nav/cash-flows/${encodeURIComponent(day)}`, {
			method: 'PUT',
			body: JSON.stringify(payload)
		}),
	portfolioReadiness: () => request('/portfolio/readiness'),
	tickerContext: (symbol, planId, ideaId) => {
		const params = new URLSearchParams();
		if (planId) params.set('plan_id', planId);
		if (ideaId) params.set('idea_id', ideaId);
		return request(`/portfolio/ticker-context/${encodeURIComponent(symbol)}?${params}`);
	},
	execution: {
		state: () => request('/execution/state'),
		submit: (body) => request('/execution/submit', { method: 'POST', body: JSON.stringify(body) }),
		trim: (body) => request('/execution/trim', { method: 'POST', body: JSON.stringify(body) }),
		close: (body) => request('/execution/close', { method: 'POST', body: JSON.stringify(body) }),
		stop: (body) => request('/execution/stop', { method: 'POST', body: JSON.stringify(body) }),
		halt: (body = {}) => request('/execution/halt', { method: 'POST', body: JSON.stringify(body) }),
		resume: () => request('/execution/resume', { method: 'POST', body: '{}' }),
		arm: (body) => request('/execution/arm', { method: 'POST', body: JSON.stringify(body) }),
		dayGuard: () => request('/execution/day-guard'),
		checkDayEntry: (body) =>
			request('/execution/day-guard/check', { method: 'POST', body: JSON.stringify(body) }),
		dayReplay: (body) => request('/execution/day-replay', { method: 'POST', body: JSON.stringify(body) })
	},
	notify: {
		config: () => request('/notify/config'),
		saveConfig: (body) => request('/notify/config', { method: 'PUT', body: JSON.stringify(body) }),
		test: () => request('/notify/test', { method: 'POST', body: '{}' }),
		telegramChat: () => request('/notify/telegram/chat')
	},
	connectivity: () => request('/connectivity'),
	connectivityLog: (n = 20) => request('/connectivity/log?n=' + n),
	meta: () => request('/meta'),
	activity: (limit = 800) => request(`/activity?limit=${limit}`),
	universe: () => request('/universe'),
	strategies: () => request('/strategies'),
	plugins: {
		list: () => request('/strategies/plugins'),
		create: (payload) => request('/strategies/plugins', { method: 'POST', body: JSON.stringify(payload) })
	},
	marketplace: {
		list: () => request('/plugins'),
		sync: () => request('/plugins/sync', { method: 'POST', body: '{}' }),
		reload: () => request('/plugins/reload', { method: 'POST', body: '{}' }),
		enable: (slug) => request(`/plugins/${encodeURIComponent(slug)}/enable`, { method: 'POST', body: '{}' }),
		disable: (slug) => request(`/plugins/${encodeURIComponent(slug)}/disable`, { method: 'POST', body: '{}' })
	},
	extPlugins: {
		list: () => request('/plugins'),
		sync: () => request('/plugins/sync', { method: 'POST', body: '{}' }),
		reload: () => request('/plugins/reload', { method: 'POST', body: '{}' }),
		enable: (slug) => request(`/plugins/${encodeURIComponent(slug)}/enable`, { method: 'POST', body: '{}' }),
		disable: (slug) => request(`/plugins/${encodeURIComponent(slug)}/disable`, { method: 'POST', body: '{}' }),
		verify: (slug, strict = false) =>
			request(`/plugins/${encodeURIComponent(slug)}/verify?strict=${strict ? 'true' : 'false'}`, {
				method: 'POST',
				body: '{}'
			}),
		uiNav: () => request('/plugins/ui-nav'),
		ui: (slug, view) => {
			const q = view ? `?view=${encodeURIComponent(view)}` : '';
			return request(`/plugins/${encodeURIComponent(slug)}/ui${q}`);
		},
		routes: (slug) => request(`/plugins/${encodeURIComponent(slug)}/routes`),
		getSettings: (slug) => request(`/plugins/${encodeURIComponent(slug)}/settings`),
		saveSettings: (slug, values) =>
			request(`/plugins/${encodeURIComponent(slug)}/settings`, {
				method: 'PUT',
				body: JSON.stringify({ values })
			}),
		extRequest: (slug, method, path, body) => {
			const rel = String(path || '/').startsWith('/') ? String(path || '/') : `/${path}`;
			const init = { method: String(method || 'GET').toUpperCase() };
			if (body !== undefined && init.method !== 'GET' && init.method !== 'DELETE') {
				init.body = JSON.stringify(body);
			}
			return request(`/ext/${encodeURIComponent(slug)}${rel}`, init);
		}
	},
	symbols: () => request('/symbols'),
	data: (symbol, { start, end, limit } = {}) => {
		const q = new URLSearchParams();
		if (start) q.set('start', start);
		if (end) q.set('end', end);
		if (limit) q.set('limit', String(limit));
		return request(`/data/${encodeURIComponent(symbol)}?${q}`);
	},
	profile: (symbol) => request(`/profile/${encodeURIComponent(symbol)}`),
	dataQuality: (symbol) => request(`/data/${encodeURIComponent(symbol)}/quality`),
	// Decision-level evaluation of the debate prompts (TradingAgents study, P1).
	// Why did this run fail? The same payload as the diagnose_run tool.
	agentDiagnose: (sid) => request(`/agent/sessions/${encodeURIComponent(sid)}/diagnose`),
	agentEvalStart: (body) => request('/agent/eval', { method: 'POST', body: JSON.stringify(body) }),
	agentEvalRuns: (limit = 20) => request(`/agent/eval/runs?limit=${limit}`),
	agentEvalRun: (runId) => request(`/agent/eval/runs/${encodeURIComponent(runId)}`),
	agentEvalSettle: (runId) => request(`/agent/eval/runs/${encodeURIComponent(runId)}/settle`, { method: 'POST' }),
	agentEvalCompare: (baseline, candidate) => request(`/agent/eval/compare?${new URLSearchParams({ baseline, candidate })}`),
	// Backfill the archive from Finnhub company-news (free tier: last year only).
	archiveBackfill: (body) =>
		request('/data/documents/backfill', { method: 'POST', body: JSON.stringify(body) }),
	archiveStatus: () => request('/data/documents/backfill'),
	// The point-in-time news archive: what was published on or before `as_of`.
	dataDocuments: (asOf = '', symbol = '', limit = 50) => {
		const q = new URLSearchParams({ limit: String(limit) });
		if (asOf) q.set('as_of', asOf);
		if (symbol) q.set('symbol', symbol);
		return request(`/data/documents?${q}`);
	},
	// Per-provider market-data health (Yahoo, stooq): failures, rate limits, latency.
	// The literal path is registered before `/data/{symbol}`, so it is never read as a ticker.
	dataProviders: (hours = 24, failures = 10) => {
		const q = new URLSearchParams({ hours: String(hours), failures: String(failures) });
		return request(`/data/providers?${q}`);
	},
	dataFetches: ({ limit = 100, provider = '', symbol = '', failuresOnly = false } = {}) => {
		const q = new URLSearchParams({ limit: String(limit) });
		if (provider) q.set('provider', provider);
		if (symbol) q.set('symbol', symbol);
		if (failuresOnly) q.set('failures_only', 'true');
		return request(`/data/fetches?${q}`);
	},
	patterns: (symbol, { timeframes = '1d,1w' } = {}) => {
		const q = new URLSearchParams();
		q.set('timeframes', timeframes);
		return request(`/patterns/${encodeURIComponent(symbol)}?${q}`);
	},
	intraday: (symbol, { period, interval, limit } = {}) => {
		const q = new URLSearchParams();
		if (period) q.set('period', period);
		if (interval) q.set('interval', interval);
		if (limit) q.set('limit', String(limit));
		return request(`/intraday/${encodeURIComponent(symbol)}?${q}`);
	},
	backtest: (payload) => request('/backtest', { method: 'POST', body: JSON.stringify(payload) }),
	walkforward: (payload) => request('/backtest/walkforward', { method: 'POST', body: JSON.stringify(payload) }),
	walkforwardRefit: (payload) => request('/backtest/walkforward-refit', { method: 'POST', body: JSON.stringify(payload) }),
	walkforwardHeatmap: (payload) => request('/backtest/walkforward-heatmap', { method: 'POST', body: JSON.stringify(payload) }),
	significance: (payload) => request('/backtest/significance', { method: 'POST', body: JSON.stringify(payload) }),
	pbo: (payload) => request('/backtest/pbo', { method: 'POST', body: JSON.stringify(payload) }),
	ensemble: (payload) => request('/backtest/ensemble', { method: 'POST', body: JSON.stringify(payload) }),
	portfolioConstruction: (payload) => request('/portfolio/construction', { method: 'POST', body: JSON.stringify(payload) }),
	stress: (payload) => request('/backtest/stress', { method: 'POST', body: JSON.stringify(payload) }),
	stressbook: (paper = true) => request(`/risk/stressbook?paper=${paper}`),
	stressbookCustom: (payload) => request('/risk/stressbook', { method: 'POST', body: JSON.stringify(payload) }),
	dividends: (payload) => request('/backtest/dividends', { method: 'POST', body: JSON.stringify(payload) }),
	regimes: (payload) => request('/backtest/regimes', { method: 'POST', body: JSON.stringify(payload) }),
	backtestMultiframe: (payload) => request('/backtest/multiframe', { method: 'POST', body: JSON.stringify(payload) }),
	intradayBacktest: (payload) => request('/backtest/intraday', { method: 'POST', body: JSON.stringify(payload) }),
	sweep: (payload) => request('/backtest/sweep', { method: 'POST', body: JSON.stringify(payload) }),
	traintest: (payload) => request('/backtest/traintest', { method: 'POST', body: JSON.stringify(payload) }),
	curvefit: (payload) => request('/backtest/curvefit', { method: 'POST', body: JSON.stringify(payload) }),
	signalQuality: (payload) => request('/backtest/signal-quality', { method: 'POST', body: JSON.stringify(payload) }),
	mlSignals: (payload) => request('/backtest/ml-signals', { method: 'POST', body: JSON.stringify(payload) }),
	kelly: (payload) => request('/backtest/kelly', { method: 'POST', body: JSON.stringify(payload) }),
	recovery: (payload) => request('/backtest/recovery', { method: 'POST', body: JSON.stringify(payload) }),
	scenarios: (payload) => request('/backtest/scenarios', { method: 'POST', body: JSON.stringify(payload) }),
	diversify: (payload) => request('/basket/diversified', { method: 'POST', body: JSON.stringify(payload) }),
	quotes: (symbols) => request('/quotes', { method: 'POST', body: JSON.stringify({ symbols }) }),
	correlation: (payload) => request('/correlation', { method: 'POST', body: JSON.stringify(payload) }),
	correlationRolling: (payload, window = 63, step = 5) =>
		request(`/correlation/rolling?window=${window}&step=${step}`, { method: 'POST', body: JSON.stringify(payload) }),
	montecarlo: (payload) => request('/montecarlo', { method: 'POST', body: JSON.stringify(payload) }),
	retirement: (payload) => request('/retirement', { method: 'POST', body: JSON.stringify(payload) }),
	download: (payload) => request('/download', { method: 'POST', body: JSON.stringify(payload) }),
	seed: () => request('/download/seed', { method: 'POST' }),
	portfolio: (payload) => request('/portfolio/backtest', { method: 'POST', body: JSON.stringify(payload) }),
	positionsMark: (payload) => request('/portfolio/positions-mark', { method: 'POST', body: JSON.stringify(payload) }),
	paper: {
		list: () => request('/paper'),
		track: (payload) => request('/paper/track', { method: 'POST', body: JSON.stringify(payload) }),
		sync: () => request('/paper/sync', { method: 'POST', body: '{}' }),
		del: (id) => request(`/paper/${id}`, { method: 'DELETE' })
	},
	alpaca: {
		config: () => request('/alpaca/config'),
		saveConfig: (payload) => request('/alpaca/config', { method: 'PUT', body: JSON.stringify(payload) }),
		status: (paper = true) => request(`/alpaca/status?paper=${paper}`),
		account: (paper = true) => request(`/alpaca/account?paper=${paper}`),
		positions: (paper = true) => request(`/alpaca/positions?paper=${paper}`),
		orders: (paper = true, status = 'all', limit = 50, symbol = '') =>
			request(`/alpaca/orders?status=${encodeURIComponent(status)}&limit=${limit}&symbol=${encodeURIComponent(symbol)}&paper=${paper}`),
		clock: (paper = true) => request(`/alpaca/clock?paper=${paper}`),
		portfolioHistory: (paper = true, period = '1M', timeframe = '1D') =>
			request(`/alpaca/portfolio-history?period=${period}&timeframe=${timeframe}&paper=${paper}`),
		placeOrder: (payload, paper = true) => request(`/alpaca/orders?paper=${paper}`, { method: 'POST', body: JSON.stringify(payload) }),
		cancelOrder: (id, paper = true) => request(`/alpaca/orders/${id}?paper=${paper}`, { method: 'DELETE' }),
		order: (id, paper = true) => request(`/alpaca/orders/${id}?paper=${paper}`),
		replaceOrder: (id, payload, paper = true) => request(`/alpaca/orders/${id}?paper=${paper}`, { method: 'PATCH', body: JSON.stringify(payload) }),
		quote: (symbol, paper = true) => request(`/alpaca/quote/${encodeURIComponent(symbol)}?paper=${paper}`),
		closePosition: (symbol, paper = true) => request(`/alpaca/positions/${encodeURIComponent(symbol)}?paper=${paper}`, { method: 'DELETE' }),
		closeAll: (paper = true) => request(`/alpaca/close-all?paper=${paper}`, { method: 'POST', body: '{}' }),
		executePlan: (payload, paper = true) => request(`/alpaca/execute-plan?paper=${paper}`, { method: 'POST', body: JSON.stringify(payload) }),
		buyMorningBrief: (payload) => request('/alpaca/buy-morning-brief', { method: 'POST', body: JSON.stringify(payload) })
	},
	shortlocate: (symbols, paper = null) => {
		const body = { symbols };
		if (paper != null) body.paper = paper;
		return request('/shortlocate', { method: 'POST', body: JSON.stringify(body) });
	},
	shortlocateSymbol: (symbol, paper = null) => {
		let q = '';
		if (paper != null) q = `?paper=${paper}`;
		return request(`/shortlocate/${encodeURIComponent(symbol)}${q}`);
	},
	blotter: {
		list: (limit = 100, paper = null) => request(`/blotter?limit=${limit}${paper === null ? '' : `&paper=${paper}`}`),
		planVsExecution: (paper = null) => request(`/blotter/plan-vs-execution${paper === null ? '' : `?paper=${paper}`}`)
	},
	brokers: {
		overview: (paper = null) => request(`/brokers${paper === null ? '' : `?paper=${paper}`}`),
		positions: (paper = null) => request(`/brokers/positions${paper === null ? '' : `?paper=${paper}`}`),
		orders: (limit = 50, paper = null) =>
			request(`/brokers/orders?limit=${limit}${paper === null ? '' : `&paper=${paper}`}`),
		cash: (paper = null) => request(`/brokers/cash${paper === null ? '' : `?paper=${paper}`}`)
	},
	screener: (payload) => request('/screener', { method: 'POST', body: JSON.stringify(payload) }),
	compare: (payload) => request('/compare', { method: 'POST', body: JSON.stringify(payload) }),
	resolve: (symbol) => request('/symbols/resolve', { method: 'POST', body: JSON.stringify({ symbol }) }),
	runs: {
		list: () => request('/runs'),
		save: (payload) => request('/runs', { method: 'POST', body: JSON.stringify(payload) }),
		get: (id) => request(`/runs/${id}`),
		del: (id) => request(`/runs/${id}`, { method: 'DELETE' })
	},
	library: {
		list: () => request('/library'),
		create: (payload) => request('/library', { method: 'POST', body: JSON.stringify(payload) }),
		get: (id) => request(`/library/${id}`),
		del: (id) => request(`/library/${id}`, { method: 'DELETE' }),
		record: (id, payload) => request(`/library/${id}/record`, { method: 'POST', body: JSON.stringify(payload) }),
		compare: (ids) => request('/library/compare', { method: 'POST', body: JSON.stringify({ ids }) }),
		presets: () => request('/library/presets'),
		importPreset: (payload) => request('/library/presets/import', { method: 'POST', body: JSON.stringify(payload) })
	},
	agent: {
		config: (includeKey = false) =>
			request(`/agent/config${includeKey ? '?include_key=true' : ''}`),
		// Fetch the stored API keys for an explicit "reveal" in the Settings form.
		// They are deliberately absent from a normal page load so a credential never
		// rides along on an ordinary request.
		configWithKeys: () => request('/agent/config?include_key=true'),
		saveConfig: (payload) => request('/agent/config', { method: 'PUT', body: JSON.stringify(payload) }),
		deskRun: (payload = {}) => request('/agent/desk-run', { method: 'POST', body: JSON.stringify(payload) }),
		stockResearch: (payload = {}) =>
			request('/agent/stock-research', { method: 'POST', body: JSON.stringify(payload) }),
		providers: () => request('/agent/providers'),
		// --- conversation (the /chat page). One LLM turn over the agent's own tool
		// registry, filed as a `kind="chat"` session so it is auditable and appears
		// on the Research page like any other session.
		chat: (body) =>
			request('/agent/chat', { method: 'POST', body: JSON.stringify(body), timeoutMs: 300000 }),
		chatHistory: (sid) => request(`/agent/chat/${encodeURIComponent(sid)}/history`),
		// Streaming variant. `EventSource` cannot POST, so this reads the SSE body off a
		// fetch response directly and dispatches each `event:`/`data:` frame to `onEvent`.
		// `signal` lets the caller abort mid-turn.
		chatStream: async (body, { onEvent, signal } = {}) => {
			const res = await fetch(`${BASE}/agent/chat/stream`, {
				method: 'POST',
				credentials: 'same-origin',
				headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
				body: JSON.stringify(body),
				signal
			});
			if (!res.ok) {
				let detail = `HTTP ${res.status}`;
				try {
					const b = await res.json();
					detail = b?.detail || b?.error || detail;
				} catch {
					/* not json */
				}
				throw new Error(String(detail));
			}
			if (!res.body) throw new Error('this browser cannot stream responses');

			const reader = res.body.getReader();
			const decoder = new TextDecoder();
			let buffer = '';
			let final = null;

			/** Parse one complete SSE frame ("event: x\ndata: {...}"). */
			const dispatch = (frame) => {
				let name = 'message';
				const dataLines = [];
				for (const line of frame.split('\n')) {
					if (line.startsWith('event:')) name = line.slice(6).trim();
					else if (line.startsWith('data:')) dataLines.push(line.slice(5).trim());
				}
				if (!dataLines.length) return;
				let payload;
				try {
					payload = JSON.parse(dataLines.join('\n'));
				} catch {
					return;
				}
				if (name === 'done') final = payload;
				onEvent?.(name, payload);
			};

			for (;;) {
				const { done, value } = await reader.read();
				if (done) break;
				buffer += decoder.decode(value, { stream: true });
				// Frames are separated by a blank line. The server writes "\n\n", but a
				// proxy (or a future server) may normalise to CRLF, and then `indexOf('\n\n')`
				// never matches: every frame sits in the buffer and a working turn looks like
				// a hang. Normalise as we go — a CRLF split across two chunks is rejoined
				// here before the search, so the boundary case is covered too.
				if (buffer.includes('\r')) buffer = buffer.replace(/\r\n/g, '\n');
				let idx;
				while ((idx = buffer.indexOf('\n\n')) >= 0) {
					const frame = buffer.slice(0, idx);
					buffer = buffer.slice(idx + 2);
					if (frame.trim()) dispatch(frame);
				}
			}
			if (buffer.trim()) dispatch(buffer);
			return final;
		},
		sessions: () => request('/agent/sessions'),
		create: (payload) => request('/agent/sessions', { method: 'POST', body: JSON.stringify(payload) }),
		get: (id) => request(`/agent/sessions/${id}`),
		evidence: (id) => request(`/agent/sessions/${id}/evidence`),
		del: (id) => request(`/agent/sessions/${id}`, { method: 'DELETE' }),
		run: (id) => request(`/agent/sessions/${id}/run`, { method: 'POST', body: '{}' }),
		approve: (id, action) => request(`/agent/sessions/${id}/approve`, { method: 'POST', body: JSON.stringify({ action }) }),
		parseBrief: (payload) => request('/agent/parse-brief', { method: 'POST', body: JSON.stringify(payload) }),
		learnings: () => request('/agent/learnings'),
		addLearning: (payload) => request('/agent/learnings', { method: 'POST', body: JSON.stringify(payload) }),
		teach: (payload) => request('/agent/learnings/teach', { method: 'POST', body: JSON.stringify(payload) }),
		delLearning: (id) => request(`/agent/learnings/${id}`, { method: 'DELETE' }),
		// P1-4: move a learning into the shared (global) memory partition.
		promoteLearning: (id, payload = {}) => request(`/agent/learnings/${id}/promote`, { method: 'POST', body: JSON.stringify(payload) }),
		share: (id) => request(`/agent/sessions/${id}/share`, { method: 'POST', body: '{}' }),
		marketContext: () => request('/agent/market-context', { timeoutMs: 25000 }),
		models: (provider, baseUrl = '') =>
			request(`/agent/models?provider=${encodeURIComponent(provider)}&base_url=${encodeURIComponent(baseUrl)}`),
		fetchModels: (payload) => request('/agent/models', { method: 'POST', body: JSON.stringify(payload) }),
		rag: (q, symbols = '', strategies = '', top_k = 8) =>
			request(`/agent/rag?q=${encodeURIComponent(q)}&symbols=${encodeURIComponent(symbols)}&strategies=${encodeURIComponent(strategies)}&top_k=${top_k}`),
		ragSearchVault: (q, symbols = '', top_k = 8) =>
			request(`/agent/rag/search?q=${encodeURIComponent(q)}&symbols=${encodeURIComponent(symbols)}&top_k=${top_k}`),
		ragVault: (payload) => request('/agent/rag/vault', { method: 'POST', body: JSON.stringify(payload) }),
		lint: (sid) => request(`/agent/sessions/${sid}/lint`, { method: 'POST', body: '{}' }),
		morningBrief: (payload) => request('/agent/morning-brief', { method: 'POST', body: JSON.stringify(payload) }),
		weeklyBrief: (payload) => request('/agent/weekly-brief', { method: 'POST', body: JSON.stringify(payload) }),
		cryptoBrief: (payload) => request('/agent/crypto-brief', { method: 'POST', body: JSON.stringify(payload) }),
		panel: {
			run: (payload) => request('/agent/panel', { method: 'POST', body: JSON.stringify(payload) }),
			presets: () => request('/agent/panels'),
			savePreset: (payload) => request('/agent/panels', { method: 'POST', body: JSON.stringify(payload) }),
			delPreset: (name) => request(`/agent/panels/${encodeURIComponent(name)}`, { method: 'DELETE' })
		},
		dag: {
			plan: (payload) => request('/agent/dag/plan', { method: 'POST', body: JSON.stringify(payload) }),
			get: (planId) => request(`/agent/dag/${encodeURIComponent(planId)}`),
			update: (planId, payload) => request(`/agent/dag/${encodeURIComponent(planId)}`, { method: 'PUT', body: JSON.stringify(payload) }),
			approve: (planId) => request(`/agent/dag/${encodeURIComponent(planId)}/approve`, { method: 'POST', body: '{}' }),
			run: (planId) => request(`/agent/dag/${encodeURIComponent(planId)}/run`, { method: 'POST', body: '{}' }),
			runStatus: (runId) => request(`/agent/dag/runs/${encodeURIComponent(runId)}`),
			artifact: (runId, taskId, format = 'json') => request(`/agent/dag/runs/${encodeURIComponent(runId)}/artifacts/${encodeURIComponent(taskId)}?format=${format}`),
			evidence: (runId) => request(`/agent/dag/runs/${encodeURIComponent(runId)}/evidence`)
		},
		portfolioReview: (payload) => request('/agent/portfolio-review', { method: 'POST', body: JSON.stringify(payload) })
	},
	voice: {
		briefing: () => request('/voice/briefing'),
		refresh: () => request('/voice/briefing/refresh', { method: 'POST', body: '{}' }),
		audio: () => `${BASE}/voice/briefing/audio`
	},
	// --- audit & tracing (features #91/#92/#94) -------------------------------
	// The ledger: every LLM call and outbound API call, the decisions they
	// produced, and the provenance of every export handed to a human.
	// --- prompt registry (feature #93) ---------------------------------------
	// Every prompt the app sends, with its version history. Version 0 is the
	// shipped prompt (kept in code, never the DB), so "reset" is always safe.
	prompts: {
		list: () => request('/prompts'),
		bundle: () => request('/prompts/bundle'),
		export: (format = 'json') => request(`/prompts/export?format=${encodeURIComponent(format)}`),
		get: (id) => request(`/prompts/${encodeURIComponent(id)}`),
		versions: (id) => request(`/prompts/${encodeURIComponent(id)}/versions`),
		version: (id, v) => request(`/prompts/${encodeURIComponent(id)}/versions/${v}`),
		diff: (id, a, b) => request(`/prompts/${encodeURIComponent(id)}/diff?a=${a}&b=${b}`),
		publish: (id, payload) => request(`/prompts/${encodeURIComponent(id)}`, { method: 'POST', body: JSON.stringify(payload) }),
		activate: (id, version) =>
			request(`/prompts/${encodeURIComponent(id)}/activate`, { method: 'POST', body: JSON.stringify({ version }) }),
		reset: (id) => request(`/prompts/${encodeURIComponent(id)}/reset`, { method: 'POST', body: '{}' }),
		delVersions: (id) => request(`/prompts/${encodeURIComponent(id)}/versions`, { method: 'DELETE' }),
		preview: (id, payload) => request(`/prompts/${encodeURIComponent(id)}/preview`, { method: 'POST', body: JSON.stringify(payload) }),
		testRun: (id, payload) =>
			request(`/prompts/${encodeURIComponent(id)}/test-run`, { method: 'POST', body: JSON.stringify(payload), timeoutMs: 180000 })
	},
	// --- jobs (P2) ------------------------------------------------------------
	// Scheduled work: report / skill / plan / command. A job owns its cadence; the
	// run history is append-only, so the page never invents a status.
	jobs: {
		list: ({ includeDisabled = true } = {}) =>
			request(`/jobs?include_disabled=${includeDisabled ? 'true' : 'false'}`),
		get: (id) => request(`/jobs/${encodeURIComponent(id)}`),
		create: (payload) => request('/jobs', { method: 'POST', body: JSON.stringify(payload) }),
		update: (id, payload) =>
			request(`/jobs/${encodeURIComponent(id)}`, { method: 'PUT', body: JSON.stringify(payload) }),
		remove: (id) => request(`/jobs/${encodeURIComponent(id)}`, { method: 'DELETE' }),
		pause: (id) => request(`/jobs/${encodeURIComponent(id)}/pause`, { method: 'POST', body: '{}' }),
		resume: (id) => request(`/jobs/${encodeURIComponent(id)}/resume`, { method: 'POST', body: '{}' }),
		runNow: (id) => request(`/jobs/${encodeURIComponent(id)}/run`, { method: 'POST', body: '{}' }),
		runs: (id, limit = 50) =>
			request(`/jobs/${encodeURIComponent(id)}/runs?limit=${encodeURIComponent(limit)}`),
		seed: (enabled = false) => request('/jobs/seed', { method: 'POST', body: JSON.stringify({ enabled }) }),
		recentRuns: ({ limit = 50, status = '' } = {}) => {
			const q = new URLSearchParams({ limit: String(limit) });
			if (status) q.set('status', status);
			return request(`/jobs/runs?${q}`);
		},
		run: (runId) => request(`/jobs/runs/${encodeURIComponent(runId)}`)
	},
	// --- skills (P1) ----------------------------------------------------------
	// Procedures the agent can load on demand: SKILL.md + bundled reference files.
	// Writing is a versioned store operation, so every edit is reversible.
	skills: {
		list: ({ source = '', tag = '', enabled = '' } = {}) => {
			const q = new URLSearchParams();
			if (source) q.set('source', source);
			if (tag) q.set('tag', tag);
			if (enabled !== '') q.set('enabled', String(enabled));
			const suffix = q.toString() ? `?${q}` : '';
			return request(`/skills${suffix}`);
		},
		get: (slug) => request(`/skills/${encodeURIComponent(slug)}`),
		refresh: () => request('/skills/refresh', { method: 'POST', body: '{}' }),
		write: (slug, payload) =>
			request(`/skills/${encodeURIComponent(slug)}`, {
				method: 'POST',
				body: JSON.stringify(payload)
			}),
		remove: (slug) => request(`/skills/${encodeURIComponent(slug)}`, { method: 'DELETE' }),
		enable: (slug) =>
			request(`/skills/${encodeURIComponent(slug)}/enable`, { method: 'POST', body: '{}' }),
		disable: (slug) =>
			request(`/skills/${encodeURIComponent(slug)}/disable`, { method: 'POST', body: '{}' }),
		versions: (slug) => request(`/skills/${encodeURIComponent(slug)}/versions`),
		rollback: (slug, version) =>
			request(`/skills/${encodeURIComponent(slug)}/rollback`, {
				method: 'POST',
				body: JSON.stringify({ version })
			}),
		file: (slug, path) =>
			request(`/skills/${encodeURIComponent(slug)}/files/${path.split('/').map(encodeURIComponent).join('/')}`)
	},
	audit: {
		stats: ({ since = '', until = '', days = null } = {}) => {
			const q = new URLSearchParams();
			if (since) q.set('since', since);
			if (until) q.set('until', until);
			if (days != null) q.set('days', String(days));
			return request(`/audit/stats?${q}`);
		},
		models: ({ since = '', until = '', days = null } = {}) => {
			const q = new URLSearchParams();
			if (since) q.set('since', since);
			if (until) q.set('until', until);
			if (days != null) q.set('days', String(days));
			return request(`/audit/models?${q}`);
		},
		calls: ({ session_id = '', role = '', provider = '', model = '', prompt_id = '', ok = null, q = '', since = '', until = '', days = null, min_tokens = null, limit = 100, offset = 0 } = {}) => {
			const p = new URLSearchParams();
			if (session_id) p.set('session_id', session_id);
			if (role) p.set('role', role);
			if (provider) p.set('provider', provider);
			if (model) p.set('model', model);
			if (prompt_id) p.set('prompt_id', prompt_id);
			if (ok !== null) p.set('ok', String(ok));
			if (q) p.set('q', q);
			if (since) p.set('since', since);
			if (until) p.set('until', until);
			if (days != null) p.set('days', String(days));
			if (min_tokens != null) p.set('min_tokens', String(min_tokens));
			p.set('limit', String(limit));
			p.set('offset', String(offset));
			return request(`/audit/calls?${p}`);
		},
		call: (id, body = true) => request(`/audit/calls/${encodeURIComponent(id)}?body=${body}`),
		callRaw: (id) => request(`/audit/calls/${encodeURIComponent(id)}/raw`),
		http: ({ session_id = '', provider = '', kind = '', method = '', ok = null, q = '', since = '', until = '', days = null, limit = 100, offset = 0 } = {}) => {
			const p = new URLSearchParams();
			if (session_id) p.set('session_id', session_id);
			if (provider) p.set('provider', provider);
			if (kind) p.set('kind', kind);
			if (method) p.set('method', method);
			if (ok !== null) p.set('ok', String(ok));
			if (q) p.set('q', q);
			if (since) p.set('since', since);
			if (until) p.set('until', until);
			if (days != null) p.set('days', String(days));
			p.set('limit', String(limit));
			p.set('offset', String(offset));
			return request(`/audit/http?${p}`);
		},
		httpRow: (id) => request(`/audit/http/${encodeURIComponent(id)}`),
		decisions: ({ session_id = '', plan_id = '', subject = '', kind = '', outcome = '', actor = '', since = '', until = '', days = null, limit = 200, offset = 0 } = {}) => {
			const p = new URLSearchParams();
			if (session_id) p.set('session_id', session_id);
			if (plan_id) p.set('plan_id', plan_id);
			if (subject) p.set('subject', subject);
			if (kind) p.set('kind', kind);
			if (outcome) p.set('outcome', outcome);
			if (actor) p.set('actor', actor);
			if (since) p.set('since', since);
			if (until) p.set('until', until);
			if (days != null) p.set('days', String(days));
			p.set('limit', String(limit));
			p.set('offset', String(offset));
			return request(`/audit/decisions?${p}`);
		},
		decision: (id) => request(`/audit/decisions/${encodeURIComponent(id)}`),
		timeline: (sessionId, limit = 2000) =>
			request(`/audit/timeline?session_id=${encodeURIComponent(sessionId)}&limit=${limit}`),
		sessionCalls: (sid, limit = 500) =>
			request(`/audit/sessions/${encodeURIComponent(sid)}/calls?limit=${limit}`),
		sessionCost: (sid) => request(`/audit/sessions/${encodeURIComponent(sid)}/cost`),
		conversation: (sid, limit = 500) =>
			request(`/audit/sessions/${encodeURIComponent(sid)}/conversation?limit=${limit}`),
		// Publication bundles (feature #95): one self-describing, hash-verified zip.
		buildExport: (payload) =>
			request('/audit/export', { method: 'POST', body: JSON.stringify(payload), timeoutMs: 180000 }),
		exports: (limit = 100) => request(`/audit/exports?limit=${limit}`),
		exportDownloadUrl: (id) => `${BASE}/audit/exports/${encodeURIComponent(id)}/download`,
		deleteExport: (id) => request(`/audit/exports/${encodeURIComponent(id)}`, { method: 'DELETE' }),
		sessionDecisions: (sid, limit = 200) =>
			request(`/audit/sessions/${encodeURIComponent(sid)}/decisions?limit=${limit}`),
		backfillDecisions: (sid) =>
			request(`/audit/sessions/${encodeURIComponent(sid)}/decisions/backfill`, { method: 'POST', body: '{}' }),
		config: () => request('/audit/config'),
		saveConfig: (payload) => request('/audit/config', { method: 'PUT', body: JSON.stringify(payload) }),
		purge: (payload) => request('/audit/purge', { method: 'POST', body: JSON.stringify(payload) })
	},
	plans: {
		list: () => request('/plans'),
		create: (payload) => request('/plans', { method: 'POST', body: JSON.stringify(payload) }),
		get: (id) => request(`/plans/${id}`),
		researchExport: (id) => request(`/plans/${encodeURIComponent(id)}?research_export=true`),
		evidence: (id) => request(`/plans/${id}/evidence`),
		diff: (payload) => request('/plans/diff', { method: 'POST', body: JSON.stringify(payload) }),
		validate: (id) => request(`/plans/${id}/validate`, { method: 'POST', body: '{}' }),
		simulate: (id, date) => request(`/plans/${id}/simulate`, { method: 'POST', body: JSON.stringify({ date }) }),
		evaluateHistory: (payload = {}) => request('/plans/evaluate-history', { method: 'POST', body: JSON.stringify(payload) }),
		calibration: () => request('/plans/calibration'),
		del: (id) => request(`/plans/${id}`, { method: 'DELETE' })
	},
	explain: {
		list: () => request('/explain'),
		detail: (id) => request(`/explain/${encodeURIComponent(id)}`)
	},
	memos: {
		list: () => request('/memos'),
		get: (id) => request(`/memos/${id}`),
		save: (payload) => request('/memos', { method: 'POST', body: JSON.stringify(payload) }),
		status: (id, status) => request(`/memos/${id}/status`, { method: 'POST', body: JSON.stringify({ status }) }),
		health: () => request('/memos/research-health')
	},
	report: {
		performance: (period = 'monthly') => request(`/report/performance?period=${encodeURIComponent(period)}`)
	},
	share: (id) => request(`/shares/${id}`),
	journal: {
		list: () => request('/journal'),
		add: (payload) => request('/journal', { method: 'POST', body: JSON.stringify(payload) }),
		del: (id) => request(`/journal/${id}`, { method: 'DELETE' }),
		insights: () => request('/journal/insights')
	},
	surveillance: (days = 30) => request(`/surveillance?days=${days}`),
	alerts: {
		list: () => request('/alerts'),
		add: (payload) => request('/alerts', { method: 'POST', body: JSON.stringify(payload) }),
		del: (id) => request(`/alerts/${id}`, { method: 'DELETE' }),
		check: () => request('/alerts/check', { method: 'POST', body: '{}' }),
		addWebhook: (payload) => request('/alerts/webhooks', { method: 'POST', body: JSON.stringify(payload) }),
		delWebhook: (url) => request(`/alerts/webhooks?url=${encodeURIComponent(url)}`, { method: 'DELETE' })
	},
	experiments: {
		list: (symbol = '', strategy = '', source = '', start = '', end = '') => {
			const q = new URLSearchParams();
			if (symbol) q.set('symbol', symbol);
			if (strategy) q.set('strategy', strategy);
			if (source) q.set('source', source);
			if (start) q.set('start', start);
			if (end) q.set('end', end);
			return request(`/experiments?${q.toString()}`);
		},
		best: (metric = 'sharpe', source = '', start = '', end = '') => {
			const q = new URLSearchParams();
			q.set('metric', metric);
			if (source) q.set('source', source);
			if (start) q.set('start', start);
			if (end) q.set('end', end);
			return request(`/experiments?${q.toString()}`);
		},
		del: (id) => request(`/experiments/${id}`, { method: 'DELETE' }),
		clear: (source = '') => {
			let q = '';
			if (source) q = `?source=${encodeURIComponent(source)}`;
			return request(`/experiments${q}`, { method: 'DELETE' });
		}
	},
	options: {
		expiries: (symbol) => request(`/options/${encodeURIComponent(symbol)}/expiries`),
		chain: (symbol, expiry, force = false) => request(`/options/${encodeURIComponent(symbol)}/chain?expiry=${encodeURIComponent(expiry)}&force=${force}`),
		analytics: (symbol, expiry, spot = null, force = false) => {
			let q = `expiry=${encodeURIComponent(expiry)}&force=${force}`;
			if (spot != null) q += `&spot=${spot}`;
			return request(`/options/${encodeURIComponent(symbol)}/analytics?${q}`);
		},
		backtest: (payload) => request('/backtest/options', { method: 'POST', body: JSON.stringify(payload) }),
		scenario: (payload) => request('/options/scenario', { method: 'POST', body: JSON.stringify(payload) }),
		snapshot: (symbol) => request(`/options/${encodeURIComponent(symbol)}/snapshot`, { method: 'POST', body: '{}' }),
		ivRank: (symbol, lookback = 365) => request(`/options/${encodeURIComponent(symbol)}/iv-rank?lookback=${lookback}`),
		termStructure: (symbol) => request(`/options/${encodeURIComponent(symbol)}/term-structure`)
	},
	events: (days = 30, pastDays = 90) => request(`/events?days=${days}&past_days=${pastDays}`),
	unusual: (symbols = null, days = 30) => {
		const q = new URLSearchParams({ days: String(days) });
		if (symbols && symbols.length) q.set('symbols', symbols.join(','));
		return request(`/unusual?${q.toString()}`);
	},
	watchlists: {
		list: () => request('/watchlists'),
		create: ({ name, symbols = [], color } = {}) => request('/watchlists', { method: 'POST', body: JSON.stringify({ name, symbols, color }) }),
		del: (name) => request(`/watchlists/${encodeURIComponent(name)}`, { method: 'DELETE' }),
		rename: (name, new_name) => request(`/watchlists/${encodeURIComponent(name)}/rename`, { method: 'POST', body: JSON.stringify({ new_name }) }),
		addSymbol: (name, symbol) => request(`/watchlists/${encodeURIComponent(name)}/symbols`, { method: 'POST', body: JSON.stringify({ symbol }) }),
		removeSymbol: (name, symbol) => request(`/watchlists/${encodeURIComponent(name)}/symbols/${encodeURIComponent(symbol)}`, { method: 'DELETE' }),
		alerts: (name) => request(`/watchlists/${encodeURIComponent(name)}/alerts`)
	},
	search: (q, limit = 20) => request(`/search?q=${encodeURIComponent(q)}&limit=${limit}`),
	crypto: {
		summary: (top = 20) => request(`/crypto/summary?top=${top}`, { timeoutMs: 25000 })
	},
	// Economic simulator. `state` never triggers a network fetch; `refreshState` may, and
	// is given a long timeout because an uncached FRED pull takes ~75s. Everything else
	// is local computation or a database read.
	econ: {
		state: (detail = 'summary') => request(`/econ/state?detail_level=${encodeURIComponent(detail)}`),
		refreshState: (allowNetwork = false) =>
			request('/econ/state/refresh', {
				method: 'POST',
				body: JSON.stringify({ allow_network: allowNetwork }),
				timeoutMs: 180000
			}),
		anomalies: (limit = 12) => request(`/econ/anomalies?limit=${limit}`),
		targets: () => request('/econ/targets'),
		scenario: (body) =>
			request('/econ/scenario', { method: 'POST', body: JSON.stringify(body), timeoutMs: 60000 }),
		library: () => request('/econ/library'),
		libraryOne: (id) => request(`/econ/library/${encodeURIComponent(id)}`),
		network: () => request('/econ/network'),
		validation: () => request('/econ/validation'),
		estimation: (refresh = false) =>
			request(`/econ/estimation${refresh ? '?refresh=true' : ''}`, {
				timeoutMs: refresh ? 180000 : 30000
			}),
		sensitivity: (body) =>
			request('/econ/sensitivity', { method: 'POST', body: JSON.stringify(body), timeoutMs: 120000 }),
		outlook: (body) =>
			request('/econ/outlook', { method: 'POST', body: JSON.stringify(body), timeoutMs: 120000 }),
		forks: (limit = 50) => request(`/econ/forks?limit=${limit}`),
		fork: (id) => request(`/econ/forks/${encodeURIComponent(id)}`),
		lineage: (id) => request(`/econ/forks/${encodeURIComponent(id)}/lineage`),
		transmission: (source, deltaPct, maxOrder = 3) =>
			request(
				`/econ/transmission?source_variable=${encodeURIComponent(source)}&delta_pct=${deltaPct}&max_order=${maxOrder}`
			),
		scenarios: () => request('/econ/scenarios'),
		saveScenario: (body) => request('/econ/scenarios', { method: 'POST', body: JSON.stringify(body) }),
		deleteScenario: (id) => request(`/econ/scenarios/${encodeURIComponent(id)}`, { method: 'DELETE' }),
		briefing: (narrate = false) => request(`/econ/briefing?narrate=${narrate ? 'true' : 'false'}`, {
			timeoutMs: narrate ? 120000 : 30000
		}),
		// The investigative report runs a bounded agent loop over the econ tools — it calls
		// the model several times and executes real Monte Carlo scenarios, so it needs a
		// generous timeout. `deterministic_only` returns the instant briefing instead.
		report: (body = {}) =>
			request('/econ/report', { method: 'POST', body: JSON.stringify(body), timeoutMs: 300000 }),
		reports: (limit = 25) => request(`/econ/reports?limit=${limit}`),
		// The report's tool-call budget, so the page can show what it will actually do.
		reportSettings: () => request('/econ/report/settings'),
		counts: () => request('/econ/counts')
	},
};
