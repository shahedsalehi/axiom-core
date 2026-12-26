"""Lightweight Gaussian HMM (feature #53) — numpy only, no hmmlearn.

Implements a multivariate Gaussian-emission hidden Markov model with
Baum-Welch (EM) fitting and Viterbi decoding. Used to classify market
regimes (bull/bear/choppy, or low/medium/high vol) from return + realized
vol features. Deliberately dependency-free so it runs in the verify gate
without a scipy/sklearn install.

The math is the standard forward-backward algorithm with log-space
stabilization; emissions are per-state Gaussian with full covariance.
"""

from __future__ import annotations

import numpy as np


class GaussianHMM:
    """Gaussian-emission HMM fit with EM (Baum-Welch), decoded with Viterbi."""

    def __init__(
        self,
        n_states: int = 3,
        n_iter: int = 80,
        tol: float = 1e-4,
        seed: int = 0,
    ) -> None:
        self.n_states = int(n_states)
        self.n_iter = int(n_iter)
        self.tol = float(tol)
        self.rng = np.random.default_rng(seed)
        self.means: np.ndarray | None = None       # (k, d)
        self.covs: np.ndarray | None = None        # (k, d, d)
        self.A: np.ndarray | None = None           # (k, k) transition
        self.pi: np.ndarray | None = None          # (k,) initial
        self._logliks: list[float] = []

    def _init_params(self, X: np.ndarray) -> None:
        T, d = X.shape
        k = self.n_states
        # init: k-means-lite via sorted splits on the first principal axis
        if T >= k * 4:
            center = X - X.mean(axis=0)
            proj = center @ self.rng.normal(size=d)
            order = np.argsort(proj)
            splits = np.array_split(order, k)
            means = np.array([X[s].mean(axis=0) for s in splits])
        else:
            idx = np.linspace(0, T - 1, k).astype(int)
            means = X[idx].copy()
        self.means = means
        self.covs = np.array([np.cov(X.T) + 1e-6 * np.eye(d) for _ in range(k)])
        self.A = np.full((k, k), 0.9 / k)
        self.A[np.eye(k, dtype=bool)] += 0.1
        self.A = self.A / self.A.sum(axis=1, keepdims=True)
        self.pi = np.full(k, 1.0 / k)

    @staticmethod
    def _gauss(x: np.ndarray, mu: np.ndarray, cov: np.ndarray) -> float:
        d = len(mu)
        diff = x - mu
        try:
            sign, logdet = np.linalg.slogdet(cov)
            if sign <= 0:
                return 1e-12
            return np.exp(-0.5 * (d * np.log(2 * np.pi) + logdet + diff @ np.linalg.inv(cov) @ diff))
        except np.linalg.LinAlgError:  # noqa: BLE001
            return 1e-12

    def _emission(self, X: np.ndarray) -> np.ndarray:
        """(T, k) emission probabilities (densities)."""
        T = X.shape[0]
        B = np.empty((T, self.n_states))
        for t in range(T):
            for s in range(self.n_states):
                B[t, s] = self._gauss(X[t], self.means[s], self.covs[s])
        B[B <= 0] = 1e-300
        return B

    def _forward_backward(self, B: np.ndarray) -> tuple[np.ndarray, np.ndarray, float]:
        T, k = B.shape
        alpha = np.zeros((T, k))
        c = np.zeros(T)
        alpha[0] = self.pi * B[0]
        c[0] = alpha[0].sum()
        if c[0] == 0:
            c[0] = 1e-300
        alpha[0] /= c[0]
        for t in range(1, T):
            alpha[t] = (alpha[t - 1] @ self.A) * B[t]
            c[t] = alpha[t].sum()
            if c[t] == 0:
                c[t] = 1e-300
            alpha[t] /= c[t]
        beta = np.zeros((T, k))
        beta[-1] = 1.0
        for t in range(T - 2, -1, -1):
            beta[t] = (self.A @ (B[t + 1] * beta[t + 1])) / c[t + 1]
            beta[t] = np.nan_to_num(beta[t], nan=0.0, posinf=0.0, neginf=0.0)
        loglik = np.log(c).sum()
        return alpha, beta, loglik

    def fit(self, X: np.ndarray) -> "GaussianHMM":
        X = np.asarray(X, dtype=float)
        if X.ndim == 1:
            X = X[:, None]
        T, d = X.shape
        if T < 30:
            raise ValueError("Need at least 30 observations for an HMM.")
        self._init_params(X)
        prev = -np.inf
        for _ in range(self.n_iter):
            B = self._emission(X)
            alpha, beta, loglik = self._forward_backward(B)
            self._logliks.append(float(loglik))
            gamma = alpha * beta
            gamma = gamma / gamma.sum(axis=1, keepdims=True)
            # xi: (T-1, k, k) joint state transition probs
            xi = np.zeros((T - 1, self.n_states, self.n_states))
            for t in range(T - 1):
                joint = (
                    alpha[t][:, None]
                    * self.A
                    * B[t + 1][None, :]
                    * beta[t + 1][None, :]
                )
                denom = joint.sum()
                if denom > 0:
                    xi[t] = joint / denom
            # M-step
            self.pi = gamma[0]
            self.A = xi.sum(axis=0)
            self.A = self.A / (self.A.sum(axis=1, keepdims=True) + 1e-300)
            self.means = (gamma.T @ X) / (gamma.sum(axis=0)[:, None] + 1e-300)
            for s in range(self.n_states):
                diff = X - self.means[s]
                w = gamma[:, s]
                self.covs[s] = (diff * w[:, None]).T @ diff / (w.sum() + 1e-300)
                self.covs[s] += 1e-6 * np.eye(d)
            if abs(loglik - prev) < self.tol:
                break
            prev = loglik
        return self

    def predict(self, X: np.ndarray) -> np.ndarray:
        """Viterbi decode -> most likely state sequence (ints 0..k-1)."""
        X = np.asarray(X, dtype=float)
        if X.ndim == 1:
            X = X[:, None]
        T = X.shape[0]
        B = self._emission(X)
        k = self.n_states
        delta = np.zeros((T, k))
        psi = np.zeros((T, k), dtype=int)
        delta[0] = np.log(self.pi + 1e-300) + np.log(B[0] + 1e-300)
        for t in range(1, T):
            for s in range(k):
                cand = delta[t - 1] + np.log(self.A[:, s] + 1e-300)
                psi[t, s] = int(np.argmax(cand))
                delta[t, s] = cand[psi[t, s]] + np.log(B[t, s] + 1e-300)
        states = np.zeros(T, dtype=int)
        states[-1] = int(np.argmax(delta[-1]))
        for t in range(T - 2, -1, -1):
            states[t] = psi[t + 1, states[t + 1]]
        return states

    def transition_matrix(self) -> np.ndarray:
        return self.A.copy()
