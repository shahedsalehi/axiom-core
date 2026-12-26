/**
 * R-multiple position sizing.
 *
 * For stocks the risk unit is the stop distance; for a long option the premium is the
 * maximum loss, so `multiplier=100` makes risk/contract `premium × 100`, not
 * `(premium − stop) × 100`. The latter understated the risk by 100x in the ticket.
 *
 * @param {Object} params
 * @param {number|null|undefined} params.entry
 * @param {number|null|undefined} params.stop
 * @param {number|null|undefined} params.target
 * @param {number|null|undefined} params.riskAmount  amount willing to lose, in currency
 * @param {number} [params.multiplier]  1 for shares, 100 for one option contract
 * @returns {Object}
 */
export function computePositionSize({ entry, stop, target, riskAmount, multiplier = 1 }) {
	const e = Number(entry);
	const hasStop = stop != null && stop !== '';
	const s = hasStop ? Number(stop) : NaN;
	const t = target != null && target !== '' ? Number(target) : null;
	const risk = Number(riskAmount);
	const m = Number(multiplier) > 0 ? Number(multiplier) : 1;
	const isOption = m > 1;

	if (!Number.isFinite(e) || !Number.isFinite(risk) || risk <= 0) {
		return {
			riskPerShare: null,
			qty: null,
			positionValue: null,
			maxLoss: null,
			potentialGain: null,
			rMultiple: null
		};
	}

	// A stock is sized by its stop; an option is sized by its premium and needs no stop.
	if (!isOption && !Number.isFinite(s)) {
		return {
			riskPerShare: null,
			qty: null,
			positionValue: null,
			maxLoss: null,
			potentialGain: null,
			rMultiple: null
		};
	}

	const riskPerUnit = isOption ? e * m : Math.abs(e - s);
	if (!Number.isFinite(riskPerUnit) || riskPerUnit === 0) {
		return {
			riskPerShare: 0,
			qty: null,
			positionValue: null,
			maxLoss: null,
			potentialGain: null,
			rMultiple: null
		};
	}

	const qty = Math.floor(risk / riskPerUnit);
	const positionValue = qty * e * m;
	const maxLoss = qty * riskPerUnit;
	const targetDistance = t != null && Number.isFinite(t) ? Math.abs(t - e) : null;
	const potentialGain = targetDistance != null ? qty * targetDistance * m : null;
	const stopDistance = Number.isFinite(s) ? Math.abs(e - s) : null;
	const rMultiple =
		stopDistance != null && stopDistance > 0 && targetDistance != null
			? targetDistance / stopDistance
			: null;

	return {
		riskPerShare: riskPerUnit,
		qty,
		positionValue,
		maxLoss,
		potentialGain,
		rMultiple
	};
}
