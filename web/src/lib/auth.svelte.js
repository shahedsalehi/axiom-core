const BASE = import.meta.env.DEV ? '/api' : '/api';

const SIGNOUT = {
	enabled: false,
	authenticated: false,
	user: null,
	role: null,
	display_name: null,
	must_change_password: false
};

const current = $state({ ...SIGNOUT });
/** @type {Set<(value: typeof SIGNOUT) => void>} */
const subscribers = new Set();

function setAuth(next) {
	Object.assign(current, next);
	const snap = { ...current };
	for (const fn of subscribers) {
		try {
			fn(snap);
		} catch {
			/* ignore */
		}
	}
}

/** Reactive auth state (Svelte 5 $state-backed with store-compatible subscribe). */
export const auth = {
	subscribe(fn) {
		fn({ ...current });
		subscribers.add(fn);
		return () => subscribers.delete(fn);
	},
	get value() {
		return current;
	}
};

/** Convenience read of the current auth state (non-reactive outside Svelte). */
export function authState() {
	return { ...current };
}

export function isAdmin() {
	return current.role === 'admin';
}

function updateFromMe(data) {
	if (data && typeof data.enabled === 'boolean') {
		if (data.enabled) {
			setAuth({
				enabled: true,
				authenticated: !!data.authenticated,
				user: data.user ?? null,
				role: data.role ?? null,
				display_name: data.display_name ?? null,
				must_change_password: !!data.must_change_password
			});
		} else {
			setAuth({ ...SIGNOUT });
		}
	}
	return data;
}

export async function getMe() {
	const res = await fetch(`${BASE}/auth/me`, { credentials: 'same-origin' });
	if (!res.ok) {
		const fallback = { enabled: false };
		updateFromMe(fallback);
		return fallback;
	}
	const data = await res.json();
	updateFromMe(data);
	return data;
}

export async function login(username, password) {
	const res = await fetch(`${BASE}/auth/login`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		credentials: 'same-origin',
		body: JSON.stringify({ username, password })
	});
	const body = await res.json().catch(() => ({}));
	if (!res.ok) {
		const msg = body?.detail || body?.error || body?.message || 'Invalid credentials';
		const err = new Error(typeof msg === 'string' ? msg : JSON.stringify(msg));
		err.status = res.status;
		throw err;
	}
	if (body?.user) {
		setAuth({
			enabled: true,
			authenticated: true,
			user: body.user,
			role: body.role ?? null,
			display_name: body.display_name ?? null,
			must_change_password: !!body.must_change_password
		});
	} else {
		try {
			await getMe();
		} catch {
			/* ignore */
		}
	}
	return body;
}

export async function logout() {
	const res = await fetch(`${BASE}/auth/logout`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		credentials: 'same-origin',
		body: '{}'
	});
	const body = await res.json().catch(() => ({}));
	try {
		await getMe();
	} catch {
		setAuth({ ...SIGNOUT });
	}
	return body;
}
