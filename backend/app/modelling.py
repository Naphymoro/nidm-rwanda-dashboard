from typing import Dict, List
from .network_model import network_assumptions, rates as network_rates, run_network_model
from .schemas import ModelMode


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _normalize_compartments(state: Dict[str, float]) -> Dict[str, float]:
    total = sum(max(0.0, value) for value in state.values()) or 1.0
    return {key: max(0.0, value) / total for key, value in state.items()}


def run_prototype_adoption_curve(horizon_days: int, parameters: Dict[str, float]) -> List[Dict[str, float]]:
    adoption = float(parameters.get("initial_adoption", 0.10))
    influence = float(parameters.get("narrative_influence", 0.35))
    trust = float(parameters.get("trust_score", 0.60))
    barrier = float(parameters.get("barrier_score", 0.35))
    intervention = float(parameters.get("intervention_strength", 0.15))

    trajectory = []
    for day in range(horizon_days):
        social_push = influence * trust * adoption * (1.0 - adoption)
        policy_push = intervention * (1.0 - barrier) * (1.0 - adoption)
        resistance = barrier * 0.03 * adoption
        adoption = max(0.0, min(1.0, adoption + social_push + policy_push - resistance))
        trajectory.append({"day": float(day), "adoption": adoption})
    return trajectory


def compartmental_rates(parameters: Dict[str, float]) -> Dict[str, float]:
    """The daily rates of the S/M/T/I/R system from the model parameters (run_compartmental_model; shown by math_guide.py)."""
    trust = _clamp(float(parameters.get("trust_score", 0.60)))
    barrier = _clamp(float(parameters.get("barrier_score", 0.35)))
    phi = _clamp(float(parameters.get("narrative_influence", parameters.get("phi", 0.38))))
    intervention = _clamp(float(parameters.get("intervention_strength", 0.15)))
    inoculation_strength = _clamp(float(parameters.get("inoculation_strength", 0.0)))
    misinformation_risk = _clamp(float(parameters.get("misinformation_risk", 0.0)))
    misinformation_decay = _clamp(float(parameters.get("misinformation_decay", 0.0)))
    resistance_growth = _clamp(float(parameters.get("resistance_growth", 0.0)))
    reactance_penalty = _clamp(float(parameters.get("reactance_penalty", 0.0)))
    messenger_fit = _clamp(float(parameters.get("trusted_messenger_fit", 0.0)))
    return {
        "beta_t": float(parameters.get("beta_t", 0.035 * (1.0 + phi) * (0.65 + trust))),
        "beta_m": float(parameters.get("beta_m", 0.030 * (0.55 + barrier + misinformation_risk * 0.35 + reactance_penalty * 0.18))),
        "iota": float(parameters.get("iota", 0.006 + 0.020 * intervention + 0.030 * inoculation_strength + 0.010 * messenger_fit)),
        "rho": float(parameters.get("rho", 0.010 + 0.020 * trust + 0.012 * intervention + 0.010 * messenger_fit)),
        "sigma": float(parameters.get("sigma", 0.008 + 0.020 * inoculation_strength + 0.018 * misinformation_decay)),
        "mu": float(parameters.get("mu", 0.004 + 0.010 * barrier)),
        "gamma": float(parameters.get("gamma", 0.008 + 0.018 * intervention + 0.012 * trust + 0.012 * resistance_growth)),
        "eta": float(parameters.get("eta", 0.006 + 0.012 * trust + 0.006 * resistance_growth)),
        "waning": float(parameters.get("waning", 0.001 + 0.004 * max(0.0, barrier - trust))),
        # Adopters stop (back to S) at the household model's daily stop rate, so both models share one rule. Without it
        # R had no exit and adoption tended to 1 whatever the trust and barrier (they changed only the speed).
        "delta": float(parameters.get("delta", network_rates(parameters)["friction"])),
    }


EVIDENCE_PSEUDO_TRIALS = 12  # per accepted note, the signal update's convention (journey.py bayes stage)
PRIOR_COUNTS = 10.0  # the prior Beta(6, 4) / Beta(4, 6) carries 10 counts
BAND_SAMPLES = 50
BAND_SEED = 11


def initial_state(parameters: Dict[str, float]) -> Dict[str, float]:
    """Day-0 shares. Adoption (T + I + R) equals initial_adoption exactly, so a twin restarted from an observed level
    starts at that level. Within adopters and non-adopters the split follows the tool's convention: T and R share the
    adopters with a small inoculated share I; S and M share the rest with M rising with barrier and misinformation risk.
    Explicit S0..R0 override the rule (and are only rescaled to sum to one)."""
    barrier = _clamp(float(parameters.get("barrier_score", 0.35)))
    inoculation_strength = _clamp(float(parameters.get("inoculation_strength", 0.0)))
    misinformation_risk = _clamp(float(parameters.get("misinformation_risk", 0.0)))
    a = _clamp(float(parameters.get("initial_adoption", 0.10)))
    s_raw, m_raw = max(0.05, 0.72 - a * 0.30), 0.10 + barrier * 0.12 + misinformation_risk * 0.08
    t_raw, i_raw, r_raw = max(0.02, a * 0.50), 0.04 + inoculation_strength * 0.08, max(0.02, a * 0.50)
    if any(key in parameters for key in ("S0", "M0", "T0", "I0", "R0")):
        return _normalize_compartments({"S": float(parameters.get("S0", s_raw)), "M": float(parameters.get("M0", m_raw)),
                                        "T": float(parameters.get("T0", t_raw)), "I": float(parameters.get("I0", i_raw)),
                                        "R": float(parameters.get("R0", r_raw))})
    # Same relative split as the old rule, but rescaled within adopters (T, I, R) to sum to a and within non-adopters
    # (S, M) to sum to 1 - a. The old rule normalised all five together, so 0.05 started at 0.109 and 0.6 at 0.496.
    adopters, others = t_raw + i_raw + r_raw, s_raw + m_raw
    return {"S": (1.0 - a) * s_raw / others, "M": (1.0 - a) * m_raw / others,
            "T": a * t_raw / adopters, "I": a * i_raw / adopters, "R": a * r_raw / adopters}


def compartmental_path(horizon_days: int, parameters: Dict[str, float]) -> List[Dict[str, float]]:
    """One run of the S/M/T/I/R system: shares and adoption per model day, no band. Row 0 is the starting state
    (initial_state, adoption = initial_adoption); row d is the state after d daily steps."""
    state = initial_state(parameters)
    r = compartmental_rates(parameters)
    path: List[Dict[str, float]] = []
    for day in range(horizon_days):
        if day:
            change = compartmental_changes(state, r)
            # The changes sum to zero (compartmental_changes), so this rescaling only removes floating-point drift.
            # Until 2026-10-07 two flows had one end only and it silently corrected a leak of up to 0.2% of people a day.
            state = _normalize_compartments({key: state[key] + change[key] for key in state})
        path.append({"day": float(day), **state, "adoption": _clamp(state["T"] + state["I"] + state["R"])})
    return path


def compartmental_changes(state: Dict[str, float], r: Dict[str, float]) -> Dict[str, float]:
    """One day's change of each share. Every flow leaves one compartment and enters another, so the changes sum to zero
    and the population is conserved (scripts/test_model_soundness.py checks this on the raw changes)."""
    S, M, T, I, R = state["S"], state["M"], state["T"], state["I"], state["R"]
    flows = {  # (from, to): people moving per day
        ("S", "M"): r["beta_m"] * S * M,  # misinformation spreads by contact
        ("S", "T"): r["beta_t"] * S * (T + R),  # word of mouth from everyone who uses it (T and R)
        ("S", "I"): r["iota"] * S,  # outreach and inoculation
        ("M", "T"): r["rho"] * M,  # misinformed people convinced by trustworthy information
        ("M", "I"): r["sigma"] * M * max(I, 0.001),  # misinformed people inoculated
        ("M", "S"): r["waning"] * M,  # the misinformed view fades
        ("T", "S"): (r["waning"] + r["mu"] + r["delta"]) * T,  # fading, losing interest, stopping
        ("T", "R"): r["eta"] * T,  # convinced people settle
        ("I", "R"): r["gamma"] * I,  # inoculated people settle
        ("R", "S"): r["delta"] * R,  # settled adopters stop
    }
    change = {key: 0.0 for key in state}
    for (source, target), amount in flows.items():
        change[source] -= amount
        change[target] += amount
    return change


NOTE_SD_FLOOR = 0.05  # notes that agree exactly are still treated as if they spread this much (coder noise)
SINGLE_NOTE_SD = 0.25  # one note says nothing about spread; assume the wide end seen in live tests
RULE_MULTIPLIER_RANGE = (0.5, 2.0)  # the rules band varies beta_t and delta by these factors (log-uniform)
UNIT_LABEL = "model days (uncalibrated)"


def effective_trials(scores, cap_per_note: float = EVIDENCE_PSEUDO_TRIALS) -> float:
    """How many Bernoulli-like observations the notes are worth, from how much they agree (method of moments).

    A Beta(a, a + k) posterior on the mean score has SD about sqrt(m(1 - m)/k); matching it to the standard error of the
    mean of n notes, sd/sqrt(n), gives k = n m (1 - m) / sd^2. Notes that disagree are therefore worth fewer
    observations and give a wider interval than identical notes. The note SD is floored at NOTE_SD_FLOOR, one note is
    given SINGLE_NOTE_SD, and k is capped at the old convention of 12 per note so agreeing notes never count for more."""
    values = [min(0.99, max(0.01, float(v))) for v in scores if isinstance(v, (int, float))]
    n = len(values)
    if not n:
        return 0.0
    mean = sum(values) / n
    sd = SINGLE_NOTE_SD if n < 2 else max(NOTE_SD_FLOOR, (sum((v - mean) ** 2 for v in values) / (n - 1)) ** 0.5)
    return float(min(cap_per_note * n, max(1.0, n * mean * (1 - mean) / sd ** 2)))


def _concentration(parameters: Dict[str, float], name: str) -> float:
    """Beta concentration (alpha + beta) for trust or barrier: the signal update's when given, else the old count rule."""
    given = parameters.get(f"{name}_concentration")
    if given is not None:
        return max(2.0, float(given))
    notes = max(1.0, float(parameters.get("evidence_records", 3)))
    return PRIOR_COUNTS + EVIDENCE_PSEUDO_TRIALS * notes


def evidence_band(horizon_days: int, parameters: Dict[str, float], path_fn=None, vary_rules: bool = False) -> tuple:
    """10th and 90th percentile adoption per day when trust and barrier vary as much as the evidence allows.

    Trust and barrier are drawn from Beta distributions centred on the scores. Their concentration is trust_concentration
    / barrier_concentration when given (the signal update's posterior, which widens when notes disagree), else 10 prior
    counts plus 12 per accepted note (evidence_records; 3 when not given). With vary_rules the word-of-mouth rate beta_t
    and the stop rate delta are also multiplied by independent log-uniform factors in RULE_MULTIPLIER_RANGE: the
    'evidence + rules' band, which does not shrink as notes are added because more notes do not pin down the rules.
    The draws use a fixed seed, so a run is reproducible. path_fn returns one run's adoption series.
    """
    import numpy as np
    samples = int(parameters.get("uncertainty_samples", BAND_SAMPLES))
    path_fn = path_fn or (lambda p: [row["adoption"] for row in compartmental_path(horizon_days, p)])
    if samples <= 0:
        return None
    rng = np.random.default_rng(BAND_SEED)
    trust = min(0.99, max(0.01, float(parameters.get("trust_score", 0.60))))
    barrier = min(0.99, max(0.01, float(parameters.get("barrier_score", 0.35))))
    tc, bc = _concentration(parameters, "trust"), _concentration(parameters, "barrier")
    trusts, barriers = rng.beta(trust * tc, (1 - trust) * tc, samples), rng.beta(barrier * bc, (1 - barrier) * bc, samples)
    low, high = np.log(RULE_MULTIPLIER_RANGE[0]), np.log(RULE_MULTIPLIER_RANGE[1])
    multipliers = np.exp(rng.uniform(low, high, (samples, 2))) if vary_rules else np.ones((samples, 2))
    draws = []
    for t, b, (m_beta, m_delta) in zip(trusts, barriers, multipliers):
        drawn = {**parameters, "trust_score": float(t), "barrier_score": float(b), "uncertainty_samples": 0}
        if vary_rules:
            rates = compartmental_rates(drawn)
            drawn = {**drawn, "beta_t": rates["beta_t"] * float(m_beta), "delta": rates["delta"] * float(m_delta)}
        draws.append(path_fn(drawn))
    draws = np.array(draws)
    return np.percentile(draws, 10, axis=0), np.percentile(draws, 90, axis=0)


def run_compartmental_model(horizon_days: int, parameters: Dict[str, float]) -> List[Dict[str, float]]:
    """Run the documented NDIM S/M/T/I/R compartment system.

    Compartments are normalized proportions:
    S susceptible, M misinformed, T truth-aligned, I inoculated, R durable
    adoption/resistance. The policy-facing adoption signal is T + I + R. Two bands:
    adoption_lower/upper (evidence only): the 10th to 90th percentile when trust and barrier vary as much as the
    evidence allows; it narrows as notes are added. rules_lower/upper (evidence + rules): beta_t and delta also vary by
    x0.5 to x2; it shows how much the hand-set rules matter and does not collapse with more notes. Time is in model
    days, not calibrated to calendar time.
    """
    inoculation_strength = _clamp(float(parameters.get("inoculation_strength", 0.0)))
    misinformation_risk = _clamp(float(parameters.get("misinformation_risk", 0.0)))
    reactance_penalty = _clamp(float(parameters.get("reactance_penalty", 0.0)))
    path = compartmental_path(horizon_days, parameters)
    band = evidence_band(horizon_days, parameters)
    rules = evidence_band(horizon_days, parameters, vary_rules=True) if band is not None else None
    trajectory: List[Dict[str, float]] = []
    for day, row in enumerate(path):
        adoption = row["adoption"]
        low, high = (float(band[0][day]), float(band[1][day])) if band else (adoption, adoption)
        rlow, rhigh = (float(rules[0][day]), float(rules[1][day])) if rules else (low, high)
        trajectory.append(
            {
                **row,
                "misinformation": row["M"],
                "truth_aligned": row["T"],
                "inoculated": row["I"],
                "resistant": row["R"],
                "adoption_lower": _clamp(min(low, adoption)),
                "adoption_upper": _clamp(max(high, adoption)),
                "rules_lower": _clamp(min(rlow, low, adoption)),
                "rules_upper": _clamp(max(rhigh, high, adoption)),
                "inoculation_strength": inoculation_strength,
                "misinformation_risk": misinformation_risk,
                "reactance_penalty": reactance_penalty,
            }
        )
    return trajectory


def run_agent_based_proxy(horizon_days: int, parameters: Dict[str, float]) -> List[Dict[str, float]]:
    adoption = float(parameters.get("initial_adoption", 0.10))
    trust = float(parameters.get("trust_score", 0.60))
    barrier = float(parameters.get("barrier_score", 0.35))
    peer_effect = float(parameters.get("peer_effect", 0.08))
    media_effect = float(parameters.get("media_effect", 0.05))
    inoculation_strength = _clamp(float(parameters.get("inoculation_strength", 0.0)))
    misinformation_risk = _clamp(float(parameters.get("misinformation_risk", 0.0)))
    reactance_penalty = _clamp(float(parameters.get("reactance_penalty", 0.0)))
    messenger_fit = _clamp(float(parameters.get("trusted_messenger_fit", 0.0)))

    trajectory = []
    for day in range(horizon_days):
        local_contact = peer_effect * adoption * (1.0 - adoption)
        media_contact = (media_effect + inoculation_strength * 0.035 + messenger_fit * 0.020) * trust * (1.0 - adoption)
        friction = barrier * 0.025 + misinformation_risk * 0.008 + reactance_penalty * 0.010
        adoption = max(0.0, min(1.0, adoption + local_contact + media_contact - friction * adoption))
        uncertainty = 0.045 + 0.08 * (1.0 - _clamp(float(parameters.get("evidence_strength", parameters.get("confidence", 0.50)))))
        trajectory.append({
            "day": float(day),
            "adoption": adoption,
            "adoption_lower": _clamp(adoption - uncertainty),
            "adoption_upper": _clamp(adoption + uncertainty),
            "peer_pressure": local_contact,
            "media_pressure": media_contact,
            "inoculation_pressure": inoculation_strength,
            "reactance_penalty": reactance_penalty,
        })
    return trajectory


def run_hybrid_model(horizon_days: int, parameters: Dict[str, float]) -> List[Dict[str, float]]:
    """0.55 x population model + 0.45 x household network model (fixed weights, a tool convention).

    Day 0 is the starting level (initial_adoption) exactly. The network model's row i is the state after i + 1 daily
    steps, so it is shifted by one day to line up with the population model, whose row d is the state after d steps.
    The rules band comes from the population model (the network does not draw rules)."""
    comp = run_compartmental_model(horizon_days, parameters)
    abm = run_network_model(horizon_days, parameters)
    rows = []
    for i in range(horizon_days):
        c = comp[i]
        if i == 0:
            mix = {"adoption": c["adoption"], "adoption_lower": c["adoption"], "adoption_upper": c["adoption"]}
        else:
            a = abm[i - 1]
            mix = {key: 0.55 * c.get(key, c["adoption"]) + 0.45 * a.get(key, a["adoption"])
                   for key in ("adoption", "adoption_lower", "adoption_upper")}
        rows.append({
            "day": c["day"], **mix,
            "rules_lower": min(c.get("rules_lower", c["adoption"]), mix["adoption_lower"]),
            "rules_upper": max(c.get("rules_upper", c["adoption"]), mix["adoption_upper"]),
            "S": c.get("S", 0.0), "M": c.get("M", 0.0), "T": c.get("T", 0.0), "I": c.get("I", 0.0), "R": c.get("R", 0.0),
        })
    return rows


def run_digital_twin(model_mode: ModelMode, horizon_days: int, parameters: Dict[str, float]) -> List[Dict[str, float]]:
    if parameters.get("model_family") == "prototype_adoption_curve":
        return run_prototype_adoption_curve(horizon_days, parameters)
    if model_mode == ModelMode.compartmental:
        return run_compartmental_model(horizon_days, parameters)
    if model_mode == ModelMode.agent_based:
        return run_network_model(horizon_days, parameters)
    return run_hybrid_model(horizon_days, parameters)


def model_assumptions(model_mode: ModelMode, parameters: Dict[str, float]) -> Dict[str, object]:
    if parameters.get("model_family") == "prototype_adoption_curve":
        model_type = "prototype adoption curve fallback"
        compartments = []
    elif model_mode == ModelMode.compartmental:
        model_type = "Full NDIM compartment model"
        compartments = ["S", "M", "T", "I", "R"]
    elif model_mode == ModelMode.agent_based:
        model_type = "Network agent-based model"
        compartments = []
    else:
        model_type = "Hybrid NDIM model"
        compartments = ["S", "M", "T", "I", "R"]
    network = network_assumptions(parameters) if model_mode != ModelMode.compartmental and parameters.get("model_family") != "prototype_adoption_curve" else None
    return {
        "model_type": model_type,
        **({"network": network} if network else {}),
        "compartments": compartments,
        "note": "NDIM model outputs include uncertainty bands when evidence strength is available. adoption_lower/upper is "
                "the evidence-only band (trust and barrier vary with the evidence; it narrows with more notes). "
                "rules_lower/upper is the evidence + rules band (the word-of-mouth and stop rates also vary x0.5 to x2); "
                "it does not narrow with more notes. Both are 10th-90th percentiles of model runs, not data intervals.",
        "time_unit": UNIT_LABEL,
        "parameters": parameters,
        "inoculation_link": {
            "inoculation_strength": parameters.get("inoculation_strength", 0.0),
            "recommended_inoculation_strength": parameters.get("recommended_inoculation_strength", 0.0),
            "misinformation_risk": parameters.get("misinformation_risk", 0.0),
            "reactance_penalty": parameters.get("reactance_penalty", 0.0),
            "trusted_messenger_fit": parameters.get("trusted_messenger_fit", 0.0),
            "note": "When supplied by /inoculate, these parameters connect narrative diagnosis to the digital twin and policy intervention tests.",
        },
    }


# --- Fitting an adoption curve to an observed series (journey bayes stage) -------------------------------------------

FIT_MAX_RMSE = 0.05  # above this residual RMSE (share of households) the curve is reported as not fitted
FIT_PARAMS = ("A0", "p", "q", "delta")


def bass_discontinuance_curve(times, A0: float, p: float, q: float, delta: float, substeps: int = 20):
    """Adoption at the given times under dA/dt = (p + qA)(1 - A) - delta*A, from A(times[0]) = A0 (RK4 integration).

    Bass diffusion with a ceiling of 1 (the ceiling is not identifiable from a short series, so it is fixed), outside
    adoption p, imitation q and discontinuance delta. Rates are per unit of the times given."""
    import numpy as np
    times = np.asarray(times, dtype=float)

    def slope(a):
        return (p + q * a) * (1.0 - a) - delta * a

    a, out = float(A0), [float(A0)]
    for start, end in zip(times[:-1], times[1:]):
        h = (end - start) / substeps
        for _ in range(substeps):
            k1 = slope(a); k2 = slope(a + h * k1 / 2); k3 = slope(a + h * k2 / 2); k4 = slope(a + h * k3)
            a = min(1.0, max(0.0, a + h * (k1 + 2 * k2 + 2 * k3 + k4) / 6))
        out.append(a)
    return np.array(out)


def fit_adoption_series(series, times=None, sample_sizes=None) -> Dict[str, object]:
    """Least-squares fit (binomially weighted when sample sizes are given) of Bass diffusion with discontinuance to an
    observed adoption series. Returns status 'fitted' or 'not_fitted' and never claims a fit it did not make.

    Without times the observations are taken as equally spaced, one time unit apart, and the rates are per interval.
    Identifiability is judged from the Jacobian at the optimum: a parameter counts as identified when its approximate
    standard error on the log scale is below 0.7 (a factor of about 2) and there are more points than parameters."""
    import numpy as np
    from scipy.optimize import least_squares

    y = np.asarray([float(v) for v in (series or [])], dtype=float)
    assumptions = []
    base = {"method": "least squares fit of Bass diffusion with discontinuance, dA/dt = (p + qA)(1 - A) - delta*A",
            "parameters": None, "trajectory": None, "rmse": None, "identifiable": False, "identified": {},
            "points": int(len(y)), "assumptions": assumptions}
    if len(y) < 3 or not np.all(np.isfinite(y)) or np.any((y < 0) | (y > 1)):
        return {**base, "status": "not_fitted", "reason": "a fit needs at least 3 observed shares between 0 and 1"}
    if times is None:
        t = np.arange(len(y), dtype=float)
        assumptions.append("no dates given: observations assumed equally spaced, one interval apart; rates are per interval")
    else:
        t = np.asarray(times, dtype=float)
        if len(t) != len(y) or np.any(np.diff(t) <= 0):
            return {**base, "status": "not_fitted", "reason": "times must be increasing and match the series"}
    if sample_sizes is None:
        weights = np.ones_like(y)
        assumptions.append("no sample sizes given: every point weighted equally (unweighted least squares)")
    else:
        n = np.asarray(sample_sizes, dtype=float)
        weights = np.sqrt(n / np.maximum(np.clip(y, 0.02, 0.98) * (1 - np.clip(y, 0.02, 0.98)), 1e-6))
        weights = weights / weights.mean()
    assumptions.append("ceiling fixed at 1 (all households could adopt); a ceiling cannot be estimated from a short series")

    def unpack(theta):
        return 1 / (1 + np.exp(-theta[0])), *np.exp(theta[1:])

    def residuals(theta):
        return weights * (bass_discontinuance_curve(t, *unpack(theta)) - y)

    clipped = np.clip(y[0], 1e-3, 1 - 1e-3)
    best = None
    for p0 in (0.001, 0.02):
        for q0 in (0.05, 0.5):
            for d0 in (0.005, 0.1):
                start = np.array([np.log(clipped / (1 - clipped)), np.log(p0), np.log(q0), np.log(d0)])
                try:
                    res = least_squares(residuals, start, bounds=([-9, -12, -12, -12], [9, 1, 2, 1]), max_nfev=400)
                except Exception:  # numerical failure: try the next start
                    continue
                if best is None or res.cost < best.cost:
                    best = res
    if best is None:
        return {**base, "status": "not_fitted", "reason": "the optimiser failed from every starting point"}
    fitted = bass_discontinuance_curve(t, *unpack(best.x))
    rmse = float(np.sqrt(np.mean((fitted - y) ** 2)))
    values = dict(zip(FIT_PARAMS, (float(v) for v in unpack(best.x))))
    dof = len(y) - len(FIT_PARAMS)
    identified = {name: False for name in FIT_PARAMS}
    se = {name: None for name in FIT_PARAMS}
    if dof > 0:
        jac = best.jac
        s2 = float(np.sum(best.fun ** 2)) / dof
        try:
            cov = np.linalg.inv(jac.T @ jac) * max(s2, 1e-10)
            for i, name in enumerate(FIT_PARAMS):
                if cov[i, i] > 0 and np.isfinite(cov[i, i]):
                    se[name] = float(np.sqrt(cov[i, i]))
                    identified[name] = se[name] < 0.7
        except np.linalg.LinAlgError:
            pass
    out = {**base, "parameters": values, "log_scale_se": se, "trajectory": [float(v) for v in fitted],
           "observed": [float(v) for v in y], "times": [float(v) for v in t], "rmse": rmse,
           "identified": identified, "identifiable": all(identified.values())}
    if rmse > FIT_MAX_RMSE:
        return {**out, "status": "not_fitted", "parameters": None,
                "reason": f"the best curve misses the data (residual RMSE {rmse:.3f} > {FIT_MAX_RMSE})"}
    return {**out, "status": "fitted",
            "reason": None if out["identifiable"] else
            (f"fitted, but with {len(y)} points and {len(FIT_PARAMS)} parameters not every parameter is identified "
             "(many parameter sets fit about as well); read the curve, not the parameter values")}
