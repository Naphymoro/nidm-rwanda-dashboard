import json
import os
import re
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

from .schemas import EncodedNarrative, EncodingMode, NarrativeRecord
from .llm_prompts import NARRATIVE_ENCODING_SYSTEM_PROMPT, encoding_prompt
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
    "anthropic": {"env": "ANTHROPIC_API_KEY", "model": "claude-haiku-5-5", "base_url": "https://api.anthropic.com/v1/messages"},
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
# Each list is matched as whole words or phrases in the lower-cased text, with simple inflections ("trust" also matches
# "trusts", "trusted", "trusting"). It is an indicator, not a measurement: it counts words, it does not read meaning.
KEYWORDS = {
    "affordability": ["cost", "costly", "expensive", "price", "money", "loan", "subsidy", "afford", "installment", "saving", "payment"],
    "fuel_access": ["wood", "firewood", "charcoal", "fuel", "lpg", "electricity", "pellet", "repair", "spare", "vendor", "maintenance", "warranty"],
    "safety": ["unsafe", "not safe", "explode", "explosion", "burn", "pressure", "danger", "risk"],
    "habit": ["habit", "tradition", "always", "used to", "taste", "routine", "custom", "usual"],
    "health": ["smoke", "cough", "eyes", "chest", "health", "clinic", "child", "children", "hospital", "breathing"],
    "trust_positive": ["trust", "trusted", "believe", "rely", "respected", "demonstration", "showed"],
    "messenger": ["health worker", "leader", "technician", "neighbour", "neighbor", "cooperative"],
    "trust_negative": ["distrust", "mistrust", "fake", "cheated", "trick", "broken", "failed", "doubt", "suspicious"],
    "misinformation": ["rumor", "rumour", "misleading", "claim", "heard", "explode", "poison", "witchcraft", "dangerous"],
    "social": ["people", "neighbour", "neighbor", "group", "church", "cooperative", "women", "village", "leader", "family", "peer", "meeting"],
    "emotion": ["worried", "worries", "afraid", "fear", "scared", "proud", "relieved", "tired", "angry", "hope", "happy", "regret", "ashamed", "stress", "confident"],
    "feeling_positive": ["proud", "relieved", "hope", "happy", "confident", "glad", "pleased", "willing", "love", "great", "enjoy"],
    "feeling_negative": ["worried", "worries", "worry", "afraid", "fear", "scared", "tired", "angry", "regret", "ashamed", "stress", "anxious"],
    "positive_stance": ["saved", "save", "faster", "less smoke", "cleaner", "clean air", "convenient", "helped", "adopt", "try", "benefit", "accepted", "liked", "safe"],
    "negative_stance": ["not use", "refuse", "stopped", "avoid", "cannot", "can't", "too expensive", "difficult", "rejected", "against", "delay"],
    "local_grounding": ["district", "sector", "village", "market", "cell", "province", "community", "home"],
}
# Topic word lists, added to the clean-cooking lists above when a journey names its topic. Words a topic makes
# meaningful that the cooking lists miss: for vaccines the rumour vocabulary and clinic access, for AI in the classroom
# device access, data worries and the replacement fear, for the just transition livelihoods and fairness.
TOPIC_KEYWORDS = {
    "vaccines": {
        "misinformation": ["infertility", "infertile", "barren", "microchip", "tested on", "experiment", "video", "faint", "fainted", "fainting"],
        "safety": ["side effect", "side effects", "fainted", "injection", "harm"],
        "messenger": ["nurse", "doctor", "health centre", "health center", "community health worker"],
        "affordability": ["transport", "travel", "trip", "costs", "fees"],
        "health": ["vaccine", "vaccinated", "cancer", "measles", "polio", "hpv"],
    },
    "ai_education": {
        "fuel_access": ["electricity", "internet", "tablet", "tablets", "device", "devices", "data bundle", "charger"],
        "safety": ["privacy", "records", "watched", "surveillance", "data goes"],
        "misinformation": ["replace teachers", "replace the teacher", "lose their jobs"],
        "trust_positive": ["demonstrated"],
        "messenger": ["school leader"],  # not bare "teacher": teachers are as often afraid as trusted
        "affordability": ["fees", "costs", "data"],
        "positive_stance": ["learned", "learning", "improved", "pass", "explained"],
    },
    "just_transition": {
        "affordability": ["income", "jobs", "job", "livelihood", "wages", "school fees", "costs"],
        "trust_negative": ["unfair", "only the rich", "corrupt", "profit", "promised", "promise", "left behind"],
        "misinformation": ["big companies"],
        "positive_stance": ["retraining", "trained", "hired", "earn more", "support the change"],
        "messenger": ["cooperative leader", "technician"],
        "habit": ["twenty years", "generations"],
    },
}
TOPICS = ("clean_cooking", *TOPIC_KEYWORDS)
ALL_TOPICS = "*"  # keyword_lists("*"): every topic's additions, for a reader that does not know the journey's topic


def keyword_lists(topic: str | None = None) -> dict:
    """The clean-cooking lists plus the topic's additions (duplicates dropped, cooking lists first)."""
    extras = list(TOPIC_KEYWORDS.values()) if topic == ALL_TOPICS else [TOPIC_KEYWORDS.get(topic or "", {})]
    return {name: list(dict.fromkeys(words + [w for extra in extras for w in extra.get(name, [])])) for name, words in KEYWORDS.items()}


# Scores are linear in length-normalised counts: n_k = (matches of list k) x LENGTH_REF / max(words, LENGTH_FLOOR).
# A note of about LENGTH_REF words keeps its raw counts; a long transcript is not read as stronger evidence just because
# it is long, and one transcript scores close to the mean of the notes it was made from. Repeated sentences count once.
LENGTH_REF = 30
LENGTH_FLOOR = 20
# trust = 0.50 + sum(weight x n), then kept between 0.05 and 0.95; terms in this order. Only trust and distrust words,
# messengers named, and the stance taken towards a rumour move trust (not health, social or place words, not metadata).
TRUST_WEIGHTS = {"trust_positive": 0.080, "messenger": 0.020, "rumour_rejected": 0.060,
                 "trust_negative": -0.090, "misinformation": -0.030, "rumour_endorsed": -0.070}
TRUST_BASE = 0.50
# barrier = 0.30 + pressure - relief, then kept between 0.05 and 0.95.
BARRIER_PRESSURE = {"affordability": 0.095, "fuel_access": 0.075, "safety": 0.07, "habit": 0.055, "negative_stance": 0.06,
                    "misinformation": 0.025, "feeling_negative": 0.03}
BARRIER_RELIEF = {"positive_stance": 0.035, "health": 0.015}
BARRIER_BASE = 0.30
# sentiment = (benefit + good feelings - refusal - bad feelings) / 4: evaluative words only, no trust words, so the
# sentiment indicator is not the trust indicator again.
SENTIMENT_DIVISOR = 4.0
DERIVED_LISTS = ("rumour_rejected", "rumour_endorsed")


# Negation: a word with one of these among the three words before it counts the other way or not at all.
NEGATORS = {"not", "no", "never", "nobody", "noone", "hardly", "cannot", "can't", "dont", "don't", "doesn't", "didn't", "won't",
            "isn't", "wasn't", "aren't", "weren't", "nor", "without", "longer", "neither", "none"}
NEGATABLE = {"trust_positive": "trust_negative", "positive_stance": "negative_stance", "feeling_positive": "feeling_negative"}
NEGATED_TO_TRUST = {"distrust", "mistrust", "doubt", "suspicious"}  # "I do not distrust" leans to trust
NEGATION_DROPS = {"trust_negative", "negative_stance", "feeling_negative", "safety"}  # "no danger", "not worried": not counted
NEGATION_DROP_WORDS = {"expensive", "costly", "difficult"}  # "not expensive" is no cost barrier ("no money" still is)
NEGATION_WINDOW = 3

# Rumour stance, decided sentence by sentence. A rumour sentence has a rumour word or a hearsay frame ("people say",
# "sellers in the market say"). Rejection: "not true", "false", "a lie", "nobody believes". Endorsement: "believe the
# rumour", "believe them/it" after a rumour, "it proves". Spreading: someone says, shares, warns, repeats it.
# Hearsay subjects are the unnamed crowd and interested sellers, not parents or neighbours giving their own view.
HEARSAY = re.compile(r"\b(?:people|they|some|many|others|everyone|traders|sellers|vendors)"
                     r"\b(?:\s+[a-z']+){0,4}?\s+(?:say|says|said|warn|warns|warned|claim|claims|claimed|tell|told)\b")
REJECTION = re.compile(r"\b(?:not true|isn't true|wasn't true|untrue|false|a lie|lies|lying|nonsense|myths?|wrong|no truth|"
                       r"no evidence|not real|debunk\w*)\b")
SPREAD = re.compile(r"\b(?:say|says|said|told|tell|tells|warn\w*|shar(?:e|es|ed|ing)|repeat\w*|going around|spread\w*|claim\w*|"
                    r"on the radio|whatsapp|facebook)\b")
ENDORSE_OBJECTS = r"(?:the\s+)?(?:rumou?rs?|story|stories|claims?|them|it|this|that|these|those|what)\b"
BELIEF = re.compile(rf"\bbeliev(?:e|es|ed|ing)\s+{ENDORSE_OBJECTS}")
PROOF = re.compile(r"\b(?:proves?|proved|is true|it's true|must be true)\b")
TRUST_OBJECTS = {"him", "her", "them", "you", "us", "me", "in"}


def negated(text: str, start: int) -> bool:
    before = re.findall(r"[a-z']+", text[max(0, start - 40):start])[-NEGATION_WINDOW:]
    return any(word in NEGATORS for word in before)


def _pattern(word: str) -> str:
    """Whole word or phrase; the last word may take -s, -es, -ed, -d or -ing ("trusts", "trusted", "trusting")."""
    escaped = re.escape(word)
    last = word.split()[-1]
    if not re.fullmatch(r"[a-z]{3,}", last):
        return rf"\b{escaped}\b"
    if last.endswith("e"):
        return rf"\b(?:{escaped}(?:s|d)?|{re.escape(word[:-1])}ing)\b"
    return rf"\b{escaped}(?:s|es|ed|ing)?\b"


# An interviewer's question to the participant ("have you heard stories about safety?", "do you trust that person?")
# carries the interviewer's words, not the participant's: it is left out of every count. A question without "you"
# ("why would I pay for gas?") is the participant's own and stays.
INTERVIEWER_QUESTION = re.compile(r"\b(?:you|your|yours|yourself)\b")


# Machine transcripts often lose the question mark: an interviewer's prompt is also known by how it opens.
INTERVIEWER_OPENER = re.compile(r"^\W*(?:so,? |and |now,? |ok(?:ay)?,? )?(?:(?:please |can you |could you )?tell (?:me|us)"
                                r"|you(?:'re| are)? (?:going to |gonna |will )?tell (?:me|us)"
                                r"|do you|did you|have you|are you|were you|would you|could you|can you"
                                r"|what do you|what did you|how do you|how did you|who (?:taught|told) you)\b")


def is_interviewer_question(sentence: str) -> bool:
    text = sentence.strip().lower()
    return bool(INTERVIEWER_QUESTION.search(text)) and (text.endswith("?") or bool(INTERVIEWER_OPENER.search(text)))


def _dedupe_sentences(text: str):
    """The text with exactly repeated sentences and interviewer questions left out, its sentences, how many repeats
    were dropped, and the questions left out."""
    seen, kept, questions = set(), [], []
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text.strip()):
        key = " ".join(re.findall(r"[a-z0-9']+", sentence))
        if key and is_interviewer_question(sentence):
            questions.append(sentence.strip())
            continue
        if not key or key in seen:
            continue
        seen.add(key)
        kept.append(sentence.strip())
    raw = len([s for s in re.split(r"(?<=[.!?])\s+|\n+", text.strip()) if re.findall(r"[a-z0-9']+", s)])
    return " ".join(kept), kept, raw - len(kept) - len(questions), questions


def analyse_text(text: str, topic: str | None = None) -> dict:
    """Every list's matches in text (lower-cased), with negation and rumour stance applied.

    Returns counts (raw, after negation and stance), matches (the words each count came from), negated words,
    the rumour sentences with their stance, the number of words and the length scale."""
    lower = (text or "").lower()
    joined, sentences, repeats, questions = _dedupe_sentences(lower)
    bounds, position = [], 0
    for sentence in sentences:
        start = joined.find(sentence, position)
        bounds.append((start, start + len(sentence)))
        position = start + len(sentence)

    def sentence_of(offset: int) -> int:
        for i, (start, end) in enumerate(bounds):
            if offset < end + 1:
                return i
        return max(0, len(bounds) - 1)

    lists = keyword_lists(topic)
    counts = {name: 0 for name in [*lists, *DERIVED_LISTS]}
    matches = {name: [] for name in counts}
    negated_words, raw = [], {name: [] for name in lists}
    for name, words in lists.items():
        taken = []  # within one list, a phrase inside a longer match counts once ("community health worker")
        for word in sorted(words, key=len, reverse=True):
            for match in re.finditer(_pattern(word), joined):
                if any(start <= match.start() and match.end() <= end for start, end in taken):
                    continue
                taken.append((match.start(), match.end()))
                raw[name].append((match.start(), match.end(), word, match.group(0)))

    # A word inside a longer messenger phrase ("health" in "community health worker") belongs to the messenger only.
    spans = [(start, end) for start, end, _, _ in raw["messenger"]]
    for name in raw:
        if name != "messenger":
            raw[name] = [m for m in raw[name] if not any(s <= m[0] and m[1] <= e and m[1] - m[0] < e - s for s, e in spans)]

    # Rumour stance per sentence.
    rumour_in = {}
    for start, end, word, found in raw["misinformation"]:
        rumour_in.setdefault(sentence_of(start), []).append(found)
    for match in HEARSAY.finditer(joined):
        rumour_in.setdefault(sentence_of(match.start()), []).append(match.group(0))
    consumed_belief = set()  # "believe" offsets read as a stance towards a rumour, not as trust
    stances = {}
    for i, (start, end) in enumerate(bounds):
        sentence = joined[start:end]
        context = i in rumour_in or (i - 1) in rumour_in
        if not context:
            continue
        rejection = REJECTION.search(sentence)
        endorse, reject, cues = 0, bool(rejection), [rejection.group(0)] if rejection else []
        for match in BELIEF.finditer(sentence):
            pronoun_only = not re.search(r"rumou?r|story|stor|claim", match.group(0))
            if pronoun_only and i not in rumour_in and (i - 1) not in rumour_in:
                continue
            consumed_belief.add(start + match.start())
            cues.append(("not " if negated(joined, start + match.start()) else "") + match.group(0))
            if negated(joined, start + match.start()):
                reject = True
            else:
                endorse += 1
        if i not in rumour_in and not endorse and not reject:
            continue
        proof = PROOF.search(sentence)
        if proof and not re.search(r"\b(?:if|whether)\b[^.]*\bis true", sentence):
            endorse += 1
            cues.append(proof.group(0))
        spread = i in rumour_in and (bool(SPREAD.search(sentence)) or any(HEARSAY.search(h) for h in rumour_in.get(i, [])))
        stance = ("endorsed" if endorse else "contested" if reject and spread else "rejected" if reject
                  else "spreading" if spread else "reported")
        stances[i] = {"sentence": sentences[i], "stance": stance, "cues": cues}
        if reject:
            counts["rumour_rejected"] += 1
            matches["rumour_rejected"].append(next((c for c in cues if REJECTION.search(c) or c.startswith("not ")), "rejected"))
        if endorse:
            counts["rumour_endorsed"] += endorse
            matches["rumour_endorsed"].extend(c for c in cues if not REJECTION.search(c) and not c.startswith("not "))

    for name, found_items in raw.items():
        for start, end, word, found in sorted(found_items):
            target = name
            if name in ("misinformation", "safety") and stances.get(sentence_of(start), {}).get("stance") == "rejected":
                matches["rumour_rejected"].append(f"{found} (rejected)")
                continue
            if name == "trust_positive" and word == "believe":
                if start in consumed_belief:
                    continue
                after = re.findall(r"[a-z']+", joined[end:end + 40])[:3]
                if not (after and after[0] in TRUST_OBJECTS) and not any(m[0] >= end and m[0] - end < 25 for m in raw["messenger"]):
                    matches.setdefault("not_counted", []).append(f"{found} (a claim, not trust)")
                    continue
            if negated(joined, start):
                if name in NEGATABLE:
                    target = NEGATABLE[name]
                elif name == "trust_negative" and word in NEGATED_TO_TRUST:
                    target = "trust_positive"
                elif name in NEGATION_DROPS or word in NEGATION_DROP_WORDS:
                    target = None
                if target != name:
                    negated_words.append(f"{found} ({name}{' -> ' + target if target else ', not counted'})")
                if target is None:
                    continue
            counts[target] += 1
            matches[target].append(found if target == name else f"not {found}")
    hearsay = [h for i in sorted(rumour_in) for h in rumour_in[i] if HEARSAY.fullmatch(h)]
    for phrase in hearsay:
        if stances.get(sentence_of(joined.find(phrase)), {}).get("stance") != "rejected":
            counts["misinformation"] += 1
            matches["misinformation"].append(phrase)
    words = len(re.findall(r"[a-z0-9']+", joined))
    order = ["endorsed", "spreading", "contested", "reported", "rejected"]
    found_stances = [s["stance"] for s in stances.values()]
    overall = next((s for s in order if s in found_stances), "none")
    # "People say X. It is not true." is spread in one sentence and rejected in the next: the note contests it.
    if overall in ("spreading", "reported") and "rejected" in found_stances:
        overall = "contested"
    return {"counts": counts, "matches": {k: v for k, v in matches.items() if v}, "negated": negated_words,
            "rumours": list(stances.values()), "rumour_stance": overall, "words": words,
            "scale": LENGTH_REF / max(words, LENGTH_FLOOR), "repeats_dropped": repeats,
            "interviewer_questions_dropped": len(questions)}


def keyword_counts(text: str, topic: str | None = None) -> dict:
    """How often each keyword list occurs in text (lower-cased), as whole words or phrases (raw counts, repeated
    sentences once). Negated trust and benefit words count as distrust and refusal; rumour words in a sentence that
    rejects the rumour count as rumour_rejected; "believe the rumour" counts as rumour_endorsed, not trust."""
    return analyse_text(text, topic)["counts"]


def scaled_counts(counts: dict, scale: float) -> dict:
    """Counts per LENGTH_REF words (see LENGTH_REF): what the scores are linear in."""
    return {name: value * scale for name, value in counts.items()}


def trust_score(counts: dict) -> float:
    """Before clamping."""
    value = TRUST_BASE
    for name, weight in TRUST_WEIGHTS.items():
        value += counts.get(name, 0) * weight
    return value


def barrier_score(counts: dict) -> float:
    pressure = sum(counts.get(name, 0) * weight for name, weight in BARRIER_PRESSURE.items())
    relief = sum(counts.get(name, 0) * weight for name, weight in BARRIER_RELIEF.items())
    return BARRIER_BASE + pressure - relief


def sentiment_score(counts: dict) -> float:
    return (counts.get("positive_stance", 0) + counts.get("feeling_positive", 0)
            - counts.get("negative_stance", 0) - counts.get("feeling_negative", 0)) / SENTIMENT_DIVISOR


def encode_rule_based(
    record: NarrativeRecord,
    mode: EncodingMode = EncodingMode.manual,
    note: str = "deterministic heuristic fallback",
    sentiment_text: Optional[str] = None,
    topic: Optional[str] = None,
) -> EncodedNarrative:
    """sentiment_text: the original wording when record.text is a checked English translation (the classifier reads Kinyarwanda).

    Scores read the text only: the note's country, place and question do not move trust, barrier or confidence."""
    provenance = record.metadata.provenance or {}
    tag_text = " ".join(str(tag).lower() for tag in (record.tags or []))
    route = str(provenance.get("evidence_mode") or record.metadata.source_type or "").lower()

    def clamp(value: float, low: float = 0.05, high: float = 0.95) -> float:
        return max(low, min(high, value))

    analysis = analyse_text(record.text, topic)
    raw = analysis["counts"]
    scaled = scaled_counts(raw, analysis["scale"])
    for tag, lists in (("for", ("positive_stance",)), ("against", ("negative_stance",)), ("mixed", ("positive_stance", "negative_stance"))):
        if tag in tag_text:
            for name in lists:
                scaled[name] += 1
    if "indigenous" in route:
        confidence_bonus = 0.04
    elif "citizen" in route or "social" in route:
        confidence_bonus = -0.03
    else:
        confidence_bonus = 0.0

    theme_scores = {
        "affordability": raw["affordability"],
        "fuel_access": raw["fuel_access"],
        "safety": raw["safety"],
        "habit": raw["habit"],
        "health": raw["health"],
        "trust": raw["trust_positive"] + raw["messenger"] + max(0, raw["trust_negative"] - 1),
        "inoculation": raw["misinformation"] + raw["safety"] + raw["rumour_rejected"] + raw["rumour_endorsed"],
        "social_influence": raw["social"],
        "local_grounding": raw["local_grounding"] + (2 if "indigenous" in route else 0),
    }
    themes = [theme for theme, score in theme_scores.items() if score > 0]

    barrier = clamp(barrier_score(scaled))
    trust = clamp(trust_score(scaled))
    signals = sum(len(set(words)) for name, words in analysis["matches"].items() if name not in ("local_grounding", "not_counted"))
    confidence = clamp(0.20 + confidence_bonus + 0.05 * min(signals, 6) + 0.10 * min(analysis["words"], 120) / 120
                       + 0.02 * min(len(themes), 5))
    sentiment = clamp(sentiment_score(scaled), -0.8, 0.8)
    # The keyword sentiment read every Kinyarwanda tweet as neutral; the classifier, when installed, replaces it.
    # Trust, barrier and themes stay keyword-based (English).
    classified = classify_sentiment(sentiment_text or record.text)
    sentiment_note = (f"sentiment: {SENTIMENT_METHOD}, {classified['label']} "
                      f"(positive {classified['probabilities'].get('positive')}, negative {classified['probabilities'].get('negative')})"
                      if classified else "sentiment: English keyword heuristic")
    if classified:
        sentiment = classified['score']
    matched = "; ".join(f"{name}: {', '.join(dict.fromkeys(words))}" for name, words in analysis["matches"].items())
    evidence = {
        "topic": topic or "clean_cooking",
        "words": analysis["words"],
        "length_scale": round(analysis["scale"], 3),
        "repeated_sentences_dropped": analysis["repeats_dropped"],
        "interviewer_questions_dropped": analysis.get("interviewer_questions_dropped", 0),
        "matches": {name: list(dict.fromkeys(words)) for name, words in analysis["matches"].items()},
        "counts": {name: value for name, value in raw.items() if value},
        "negated": analysis["negated"],
        "rumour_stance": analysis["rumour_stance"],
        "rumours": [{"sentence": r["sentence"], "stance": r["stance"], "cues": r["cues"]} for r in analysis["rumours"]],
    }

    return EncodedNarrative(
        narrative_id=record.narrative_id,
        encoding_mode=mode,
        themes=themes or ["general"],
        sentiment=sentiment,
        adoption_barrier_score=round(barrier, 3),
        trust_score=round(trust, 3),
        confidence=round(confidence, 3),
        keyword_evidence=evidence,
        model_notes=(
            f"{note}; transparent content-sensitive keyword indicator used because no confirmed LLM result was available. "
            f"signals: barrier_terms={raw['affordability'] + raw['fuel_access'] + raw['safety'] + raw['habit']}, "
            f"trust_positive={raw['trust_positive']}, trust_negative={raw['trust_negative']}, misinformation={raw['misinformation']}, "
            f"rumour_stance={analysis['rumour_stance']}, words={analysis['words']}, stance_tags={tag_text or 'none'}; "
            f"matched: {matched or 'none'}; {sentiment_note}"
        ),
    )


def _chat_payload(record: NarrativeRecord) -> list[dict[str, str]]:
    prompt = encoding_prompt(record.text)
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
    """Claude through the official SDK and the journey's reader (structured output, quotes checked against the note)."""
    from . import claude_encoder  # imported here: claude_encoder imports inoculation, which imports this module
    if not _provider_key("anthropic", api_key):
        return encode_rule_based(record, mode, "anthropic key missing; deterministic fallback")
    encoded, _, _ = claude_encoder.read_one(record, _provider_key("anthropic", api_key), model)
    return encoded.model_copy(update={"encoding_mode": mode})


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
                "parts": [{"text": f"{NARRATIVE_ENCODING_SYSTEM_PROMPT}\n\n{encoding_prompt(record.text)}"}],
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
