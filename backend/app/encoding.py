import json
import os
import re
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

from .schemas import EncodedNarrative, EncodingMode, NarrativeRecord
from .llm_prompts import NARRATIVE_ENCODING_SYSTEM_PROMPT, NARRATIVE_ENCODING_USER_TEMPLATE
from .sentiment import METHOD as SENTIMENT_METHOD, classify as classify_sentiment

try:
    from openai import OpenAI
except ImportError:
    OpenAI = None


PROVIDER_DEFAULTS: Dict[str, Dict[str, Optional[str]]] = {
    "openai": {"env": "OPENAI_API_KEY", "model": "gpt-4o-mini", "base_url": None},
    "azure-openai": {"env": "AZURE_OPENAI_API_KEY", "model": "gpt-4o-mini", "base_url": "AZURE_OPENAI_ENDPOINT"},
    "openrouter": {"env": "OPENROUTER_API_KEY", "model": "openai/gpt-4o-mini", "base_url": "https://openrouter.ai/api/v1"},
    "mistral": {"env": "MISTRAL_API_KEY", "model": "mistral-small-latest", "base_url": "https://api.mistral.ai/v1"},
    "anthropic": {"env": "ANTHROPIC_API_KEY", "model": "claude-opus-5-5", "base_url": "https://api.anthropic.com/v1/messages"},
    "gemini": {"env": "GEMINI_API_KEY", "model": "gemini-1.5-flash", "base_url": "https://generativelanguage.googleapis.com/v1beta"},
    "ollama": {"env": None, "model": "llama3.1", "base_url": "http://127.0.0.1:11434/api/chat"},
    "lmstudio": {"env": None, "model": "local-model", "base_url": "http://127.0.0.1:1234/v1"},
    "openai-compatible": {"env": "OPENAI_COMPATIBLE_API_KEY", "model": "local-model", "base_url": "OPENAI_COMPATIBLE_BASE_URL"},
    "local": {"env": None, "model": "llama3.1", "base_url": "http://127.0.0.1:11434/api/chat"},
    "deterministic": {"env": None, "model": "rule-based", "base_url": None},
}


def supported_llm_providers() -> Dict[str, Dict[str, Optional[str]]]:
    return PROVIDER_DEFAULTS


def normalize_provider(provider: Optional[str]) -> str:
    value = (provider or "openai").strip().lower()
    return value if value in PROVIDER_DEFAULTS else "openai-compatible"


def _default_base_url(provider: str) -> Optional[str]:
    raw = PROVIDER_DEFAULTS[provider].get("base_url")
    if raw and raw.endswith("_URL") or raw == "AZURE_OPENAI_ENDPOINT":
        return os.getenv(raw or "")
    return raw


def _provider_key(provider: str, api_key: Optional[str]) -> Optional[str]:
    if api_key:
        return api_key
    env_name = PROVIDER_DEFAULTS[provider].get("env")
    return os.getenv(env_name) if env_name else None


def llm_provider_status(
    provider: Optional[str] = None,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
) -> Dict[str, Any]:
    normalized = normalize_provider(provider)
    key = _provider_key(normalized, api_key)
    endpoint = base_url or _default_base_url(normalized)
    model_name = model or PROVIDER_DEFAULTS[normalized].get("model")
    local_provider = normalized in {"ollama", "lmstudio", "local", "deterministic"}
    configured = normalized == "deterministic" or local_provider or bool(key) or (normalized == "openai-compatible" and bool(endpoint))
    return {
        "provider": normalized,
        "model": model_name,
        "base_url_configured": bool(endpoint),
        "api_key_configured": bool(key),
        "credential_source": "session" if api_key else "environment" if key else "not_required" if local_provider else "endpoint_no_key" if normalized == "openai-compatible" and endpoint else "missing",
        "configured": configured,
    }


def _extract_json(text: str) -> Dict[str, Any]:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if "\n" in cleaned:
            cleaned = cleaned.split("\n", 1)[1]
    try:
        return json.loads(cleaned)
    except Exception:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start >= 0 and end > start:
            return json.loads(cleaned[start : end + 1])
        raise


def _encoded_from_data(record: NarrativeRecord, data: Dict[str, Any], mode: EncodingMode, note: str) -> EncodedNarrative:
    return EncodedNarrative(
        narrative_id=record.narrative_id,
        encoding_mode=mode,
        themes=data.get("themes", ["general"]),
        sentiment=data.get("sentiment", 0.0),
        adoption_barrier_score=data.get("adoption_barrier_score", 0.5),
        trust_score=data.get("trust_score", 0.5),
        confidence=data.get("confidence", 0.5),
        model_notes=note,
    )


# The keyword encoder (encode_rule_based), laid out so the math guide (math_guide.py) can show its arithmetic.
# Each list is counted as whole words or phrases in the lower-cased text; a word can count in several lists.
KEYWORDS = {
    "affordability": ["cost", "costly", "expensive", "price", "money", "loan", "subsidy", "afford", "market", "installment", "saving", "payment"],
    "fuel_access": ["wood", "firewood", "charcoal", "fuel", "lpg", "electricity", "pellet", "repair", "spare", "vendor", "maintenance", "warranty"],
    "safety": ["safe", "unsafe", "explode", "explosion", "burn", "pressure", "danger", "risk"],
    "habit": ["habit", "tradition", "always", "used", "taste", "family", "husband", "mother", "routine", "custom", "usual"],
    "health": ["smoke", "cough", "eyes", "chest", "health", "clinic", "child", "children", "hospital", "breathing"],
    "trust_positive": ["trust", "trusted", "believe", "demonstration", "showed", "trained", "health worker", "leader", "technician", "neighbour", "neighbor", "cooperative"],
    "trust_negative": ["distrust", "fake", "cheated", "broken", "failed", "rumor", "rumour", "doubt", "fear", "unsafe"],
    "misinformation": ["rumor", "rumour", "misleading", "claim", "heard", "explode", "poison", "witchcraft", "dangerous", "false", "myth"],
    "social": ["people", "neighbour", "neighbor", "group", "church", "cooperative", "women", "village", "leader", "family", "peer", "meeting", "market"],
    "emotion": ["worried", "afraid", "fear", "proud", "relieved", "tired", "angry", "hope", "happy", "regret", "ashamed", "stress", "confident"],
    "positive_stance": ["saved", "save", "faster", "less smoke", "clean", "convenient", "helped", "adopt", "try", "benefit", "accepted", "liked"],
    "negative_stance": ["not use", "refuse", "stopped", "avoid", "cannot", "can't", "too expensive", "unsafe", "difficult", "rejected", "against"],
    "local_grounding": ["district", "sector", "village", "market", "cell", "province", "community", "home"],
}
# Topic word lists, added to the clean-cooking lists above when a journey names its topic. Words a topic makes
# meaningful that the cooking lists miss: for vaccines the rumour vocabulary and clinic access, for AI in the classroom
# device access, data worries and the replacement fear, for the just transition livelihoods and fairness.
TOPIC_KEYWORDS = {
    "vaccines": {
        "misinformation": ["infertility", "infertile", "barren", "microchip", "tested on", "experiment", "video", "fainted"],
        "safety": ["side effect", "side effects", "fainted", "injection", "harm"],
        "trust_positive": ["nurse", "doctor", "health centre", "health center", "community health worker"],
        "affordability": ["transport", "travel", "trip", "costs", "fees"],
        "health": ["vaccine", "vaccinated", "cancer", "measles", "polio", "hpv"],
    },
    "ai_education": {
        "fuel_access": ["electricity", "internet", "tablet", "tablets", "device", "devices", "data bundle", "charger"],
        "safety": ["privacy", "records", "watched", "surveillance", "data goes"],
        "misinformation": ["replace teachers", "replace the teacher", "lose their jobs"],
        "trust_positive": ["school leader", "demonstrated"],  # not bare "teacher": teachers are as often afraid as trusted
        "affordability": ["fees", "costs", "data"],
        "positive_stance": ["learned", "learning", "improved", "pass", "explained"],
    },
    "just_transition": {
        "affordability": ["income", "jobs", "job", "livelihood", "wages", "school fees", "costs"],
        "trust_negative": ["unfair", "only the rich", "corrupt", "profit", "promised", "promise", "left behind"],
        "positive_stance": ["retraining", "trained", "hired", "earn more", "support the change"],
        "trust_positive": ["cooperative leader", "technician"],
        "habit": ["twenty years", "generations"],
    },
}
TOPICS = ("clean_cooking", *TOPIC_KEYWORDS)


def keyword_lists(topic: str | None = None) -> dict:
    """The clean-cooking lists plus the topic's additions (duplicates dropped, cooking lists first)."""
    extra = TOPIC_KEYWORDS.get(topic or "", {})
    return {name: list(dict.fromkeys(words + extra.get(name, []))) for name, words in KEYWORDS.items()}


# trust = 0.48 + sum(weight x count), then kept between 0.05 and 0.95; terms in this order.
TRUST_WEIGHTS = {"trust_positive": 0.060, "health": 0.025, "social": 0.010, "local_grounding": 0.018,
                 "trust_negative": -0.070, "misinformation": -0.025}
TRUST_BASE = 0.48
# barrier = 0.30 + pressure - relief, then kept between 0.05 and 0.95.
BARRIER_PRESSURE = {"affordability": 0.095, "fuel_access": 0.075, "safety": 0.07, "habit": 0.055, "negative_stance": 0.06,
                    "misinformation": 0.025}
BARRIER_RELIEF = {"positive_stance": 0.035, "health": 0.015}
BARRIER_BASE = 0.30


# Negation: a trust or benefit word with one of these among the three words before it counts the other way
# ("I do not trust" is distrust; "it did not save money" is a refusal), instead of raising trust.
NEGATORS = {"not", "no", "never", "nobody", "hardly", "cannot", "can't", "dont", "don't", "doesn't", "didn't", "won't",
            "isn't", "wasn't", "aren't", "weren't", "nor", "without", "longer"}
NEGATABLE = {"trust_positive": "trust_negative", "positive_stance": "negative_stance"}
NEGATION_WINDOW = 3


def negated(text: str, start: int) -> bool:
    before = re.findall(r"[a-z']+", text[max(0, start - 40):start])[-NEGATION_WINDOW:]
    return any(word in NEGATORS for word in before)


def keyword_counts(text: str, topic: str | None = None) -> dict:
    """How often each keyword list occurs in text (lower-cased), as whole words or phrases. Negated trust and benefit
    words are counted as distrust and refusal words instead. topic adds that topic's lists (TOPIC_KEYWORDS)."""
    lists = keyword_lists(topic)
    counts = {name: 0 for name in lists}
    for name, words in lists.items():
        taken = []  # within one list, a phrase inside a longer match counts once ("community health worker")
        for word in sorted(words, key=len, reverse=True):
            for match in re.finditer(rf"\b{re.escape(word)}\b", text):
                if any(start <= match.start() and match.end() <= end for start, end in taken):
                    continue
                taken.append((match.start(), match.end()))
                if name in NEGATABLE and negated(text, match.start()):
                    counts[NEGATABLE[name]] += 1
                else:
                    counts[name] += 1
    return counts


def trust_score(counts: dict) -> float:
    """Before clamping. Same order of operations as the formula it replaced, so the floats are identical."""
    value = TRUST_BASE
    for name, weight in TRUST_WEIGHTS.items():
        value = value + counts[name] * weight if weight > 0 else value - counts[name] * -weight
    return value


def barrier_score(counts: dict) -> float:
    pressure = 0.0
    for i, (name, weight) in enumerate(BARRIER_PRESSURE.items()):
        pressure = counts[name] * weight if i == 0 else pressure + counts[name] * weight
    relief = 0.0
    for i, (name, weight) in enumerate(BARRIER_RELIEF.items()):
        relief = counts[name] * weight if i == 0 else relief + counts[name] * weight
    return BARRIER_BASE + pressure - relief


def encode_rule_based(
    record: NarrativeRecord,
    mode: EncodingMode = EncodingMode.manual,
    note: str = "deterministic heuristic fallback",
    sentiment_text: Optional[str] = None,
    topic: Optional[str] = None,
) -> EncodedNarrative:
    """sentiment_text: the original wording when record.text is a checked English translation (the classifier reads Kinyarwanda)."""
    text = record.text.lower()
    provenance = record.metadata.provenance or {}
    tag_text = " ".join(str(tag).lower() for tag in (record.tags or []))
    route = str(provenance.get("evidence_mode") or record.metadata.source_type or "").lower()

    def clamp(value: float, low: float = 0.05, high: float = 0.95) -> float:
        return max(low, min(high, value))

    counts = keyword_counts(text, topic)
    affordability, fuel_access, safety, habit, health = (counts[k] for k in ("affordability", "fuel_access", "safety", "habit", "health"))
    trust_positive, trust_negative, misinformation, social = (counts[k] for k in ("trust_positive", "trust_negative", "misinformation", "social"))
    emotion, positive_stance, negative_stance, local_grounding = (counts[k] for k in ("emotion", "positive_stance", "negative_stance", "local_grounding"))
    if "for" in tag_text:
        positive_stance += 1
    if "against" in tag_text:
        negative_stance += 1
    if "mixed" in tag_text:
        positive_stance += 1
        negative_stance += 1
    if "indigenous" in route:
        local_grounding += 2
        confidence_bonus = 0.04
    elif "citizen" in route or "social" in route:
        confidence_bonus = -0.03
    else:
        confidence_bonus = 0.0
    if record.metadata.country:
        local_grounding += 1
    if record.metadata.admin_unit:
        local_grounding += 1
    if provenance.get("question_title") or provenance.get("evidence_mode_label"):
        local_grounding += 1
    counts.update(local_grounding=local_grounding, positive_stance=positive_stance, negative_stance=negative_stance)

    themes = []
    theme_scores = {
        "affordability": affordability,
        "fuel_access": fuel_access,
        "safety": safety,
        "habit": habit,
        "health": health,
        "trust": trust_positive + max(0, trust_negative - 1),
        "inoculation": misinformation + safety,
        "social_influence": social,
        "local_grounding": local_grounding,
    }
    for theme, score in theme_scores.items():
        if score > 0:
            themes.append(theme)

    barrier = clamp(barrier_score(counts))
    trust = clamp(trust_score(counts))
    confidence = clamp(0.38 + confidence_bonus + min(local_grounding, 5) * 0.045 + min(len(text.split()), 140) / 1150 + min(len(themes), 6) * 0.025)
    sentiment = clamp((positive_stance + trust_positive + health * 0.4 + emotion * 0.12 - negative_stance - trust_negative - safety * 0.2 - misinformation * 0.15) / 10, -0.8, 0.8)
    # The keyword sentiment read every Kinyarwanda tweet as neutral; the classifier, when installed, replaces it.
    # Trust, barrier and themes stay keyword-based (English).
    classified = classify_sentiment(sentiment_text or record.text)
    sentiment_note = (f"sentiment: {SENTIMENT_METHOD}, {classified['label']} "
                      f"(positive {classified['probabilities'].get('positive')}, negative {classified['probabilities'].get('negative')})"
                      if classified else "sentiment: English keyword heuristic")
    if classified:
        sentiment = classified['score']

    return EncodedNarrative(
        narrative_id=record.narrative_id,
        encoding_mode=mode,
        themes=themes or ["general"],
        sentiment=sentiment,
        adoption_barrier_score=round(barrier, 3),
        trust_score=round(trust, 3),
        confidence=round(confidence, 3),
        model_notes=(
            f"{note}; transparent content-sensitive heuristic used because no confirmed LLM result was available. "
            f"signals: barrier_terms={affordability + fuel_access + safety + habit}, trust_positive={trust_positive}, "
            f"trust_negative={trust_negative}, misinformation={misinformation}, emotion={emotion}, social={social}, "
            f"stance_tags={tag_text or 'none'}, local_grounding={local_grounding}; {sentiment_note}"
        ),
    )


def _chat_payload(record: NarrativeRecord) -> list[dict[str, str]]:
    prompt = NARRATIVE_ENCODING_USER_TEMPLATE.format(text=record.text)
    return [
        {"role": "system", "content": NARRATIVE_ENCODING_SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ]


def _encode_openai_compatible(
    record: NarrativeRecord,
    mode: EncodingMode,
    provider: str,
    api_key: Optional[str],
    base_url: Optional[str],
    model: Optional[str],
) -> EncodedNarrative:
    if not OpenAI:
        return encode_rule_based(record, mode, f"{provider} SDK unavailable; deterministic fallback")
    status = llm_provider_status(provider, api_key, base_url, model)
    key = _provider_key(status["provider"], api_key)
    if not key and status["provider"] not in {"lmstudio", "openai-compatible"}:
        return encode_rule_based(record, mode, f"{status['provider']} key missing; deterministic fallback")
    client_kwargs: Dict[str, Any] = {"api_key": key or "local"}
    endpoint = base_url or _default_base_url(status["provider"])
    if endpoint:
        client_kwargs["base_url"] = endpoint
    client = OpenAI(**client_kwargs)
    response = client.chat.completions.create(
        model=status["model"],
        messages=_chat_payload(record),
        temperature=0.2,
    )
    data = _extract_json(response.choices[0].message.content or "{}")
    return _encoded_from_data(record, data, mode, f"{status['provider']} LLM encoding; credential_source={status['credential_source']}")


def _post_json(url: str, body: Dict[str, Any], headers: Dict[str, str]) -> Dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={**headers, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as response:
        return json.loads(response.read().decode("utf-8"))


def _encode_anthropic(record: NarrativeRecord, mode: EncodingMode, api_key: Optional[str], model: Optional[str]) -> EncodedNarrative:
    key = _provider_key("anthropic", api_key)
    if not key:
        return encode_rule_based(record, mode, "anthropic key missing; deterministic fallback")
    body = {
        "model": model or PROVIDER_DEFAULTS["anthropic"]["model"],
        # Current Claude models think before answering and reject temperature (400); low effort keeps this fast.
        "max_tokens": 16000,
        "output_config": {"effort": "low"},
        "system": NARRATIVE_ENCODING_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": NARRATIVE_ENCODING_USER_TEMPLATE.format(text=record.text)}],
    }
    result = _post_json(
        PROVIDER_DEFAULTS["anthropic"]["base_url"] or "",
        body,
        {"x-api-key": key, "anthropic-version": "2023-06-01"},
    )
    content = "".join(part.get("text", "") for part in result.get("content", []) if isinstance(part, dict))
    return _encoded_from_data(record, _extract_json(content), mode, "anthropic LLM encoding; credential_source=session_or_environment")


def _encode_gemini(record: NarrativeRecord, mode: EncodingMode, api_key: Optional[str], model: Optional[str], base_url: Optional[str]) -> EncodedNarrative:
    key = _provider_key("gemini", api_key)
    if not key:
        return encode_rule_based(record, mode, "gemini key missing; deterministic fallback")
    model_name = model or PROVIDER_DEFAULTS["gemini"]["model"]
    root = (base_url or PROVIDER_DEFAULTS["gemini"]["base_url"] or "").rstrip("/")
    url = f"{root}/models/{model_name}:generateContent?key={key}"
    body = {
        "contents": [
            {
                "role": "user",
                "parts": [{"text": f"{NARRATIVE_ENCODING_SYSTEM_PROMPT}\n\n{NARRATIVE_ENCODING_USER_TEMPLATE.format(text=record.text)}"}],
            }
        ],
        "generationConfig": {"temperature": 0.2},
    }
    result = _post_json(url, body, {})
    text = result.get("candidates", [{}])[0].get("content", {}).get("parts", [{}])[0].get("text", "")
    return _encoded_from_data(record, _extract_json(text), mode, "gemini LLM encoding; credential_source=session_or_environment")


def _encode_ollama(record: NarrativeRecord, mode: EncodingMode, provider: str, base_url: Optional[str], model: Optional[str]) -> EncodedNarrative:
    endpoint = base_url or _default_base_url(provider) or PROVIDER_DEFAULTS["ollama"]["base_url"]
    model_name = model or PROVIDER_DEFAULTS[provider]["model"]
    body = {
        "model": model_name,
        "messages": _chat_payload(record),
        "stream": False,
        "options": {"temperature": 0.2},
    }
    result = _post_json(endpoint or "", body, {})
    text = result.get("message", {}).get("content", "")
    return _encoded_from_data(record, _extract_json(text), mode, f"{provider} local LLM encoding")


def encode_with_llm(
    record: NarrativeRecord,
    mode: EncodingMode = EncodingMode.ai,
    provider: Optional[str] = "openai",
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
) -> EncodedNarrative:
    normalized = normalize_provider(provider)
    if normalized == "deterministic":
        return encode_rule_based(record, mode, "deterministic fallback selected")
    try:
        if normalized == "anthropic":
            return _encode_anthropic(record, mode, api_key, model)
        if normalized == "gemini":
            return _encode_gemini(record, mode, api_key, model, base_url)
        if normalized in {"ollama", "local"}:
            return _encode_ollama(record, mode, normalized, base_url, model)
        return _encode_openai_compatible(record, mode, normalized, api_key, base_url, model)
    except (json.JSONDecodeError, urllib.error.URLError, TimeoutError, Exception) as exc:
        return encode_rule_based(record, mode, f"{normalized} failed: {type(exc).__name__}; deterministic fallback")


def encode_hybrid(
    record: NarrativeRecord,
    provider: Optional[str] = "openai",
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
) -> EncodedNarrative:
    encoded = encode_with_llm(record, EncodingMode.hybrid, provider, api_key, base_url, model)
    return encoded.model_copy(
        update={
            "encoding_mode": EncodingMode.hybrid,
            "reviewer_notes": "Hybrid mode: LLM/fallback score prepared for human review before modelling.",
            "model_notes": f"{encoded.model_notes}; hybrid review layer",
        }
    )


def encode_narrative(
    record: NarrativeRecord,
    mode: EncodingMode = EncodingMode.ai,
    provider: Optional[str] = "openai",
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
) -> EncodedNarrative:
    if mode == EncodingMode.ai:
        return encode_with_llm(record, EncodingMode.ai, provider, api_key, base_url, model)
    if mode == EncodingMode.hybrid:
        return encode_hybrid(record, provider, api_key, base_url, model)
    return encode_rule_based(record, EncodingMode.manual)
