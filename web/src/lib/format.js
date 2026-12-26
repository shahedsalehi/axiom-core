export function fmtMoney(v, digits = 0) {
	if (v === null || v === undefined || isNaN(v)) return '—';
	const sign = v < 0 ? '-' : '';
	return `${sign}$${Math.abs(v).toLocaleString('en-US', {
		minimumFractionDigits: digits,
		maximumFractionDigits: digits
	})}`;
}

export function fmtPct(v, digits = 2) {
	if (v === null || v === undefined || isNaN(v)) return '—';
	return `${(v * 100).toLocaleString('en-US', {
		minimumFractionDigits: digits,
		maximumFractionDigits: digits
	})}%`;
}

export function fmtNum(v, digits = 2) {
	if (v === null || v === undefined || isNaN(v)) return '—';
	return Number(v).toLocaleString('en-US', {
		minimumFractionDigits: digits,
		maximumFractionDigits: digits
	});
}

export function fmtSigned(v, digits = 2) {
	if (v === null || v === undefined || isNaN(v)) return '—';
	const n = Math.abs(Number(v)).toLocaleString('en-US', {
		minimumFractionDigits: digits,
		maximumFractionDigits: digits
	});
	return v < 0 ? `-${n}` : `+${n}`;
}

export function fmtDate(d) {
	if (!d) return '—';
	return d;
}

export function pctColor(v) {
	if (v === null || v === undefined || isNaN(v)) return 'var(--muted-foreground)';
	return v >= 0 ? 'var(--gain)' : 'var(--loss)';
}

export function toBps(v) {
	return (v * 10000).toFixed(1);
}
