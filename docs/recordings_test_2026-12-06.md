# Recordings test — 6 December 2026

Interview recordings from the study's Drive folder, run offline through NDIM: Kinyarwanda speech-to-text → English
translation → privacy gate → encoding → models → digital twin → "no stoves" sandbox. Nothing was sent to Claude or
any other online service. Only short, non-identifying excerpts are quoted here; the transcripts stay off the repository.

## Samples

| Recording | Length | Speech | Human-style reference on Drive |
|---|---|---|---|
| 261205_1439 | 3.3 min | mostly English | provisional machine transcript + translation |
| 261205_1119 | 6.7 min | Kinyarwanda | provisional machine transcript + translation |
| 261205_0006, 261205_0027, 240628_2257 | 8–9 min | Kinyarwanda | text only (audio over the connector's 10 MB limit) |

The Drive "English" files are themselves provisional machine output (many `[?]` and "translation uncertain" windows),
so they are a rough reference, not ground truth. A fluent listener still has to verify any transcript before it is
used as evidence.

## Speech-to-text and translation (this computer, 4 CPU cores)

| Recording | Audio | Speech-to-text | Translation | Total |
|---|---|---|---|---|
| 261205_1439 | 196 s | 89 s | 33 s | 0.6× real time |
| 261205_1119 | 403 s | 123 s | 56 s | 0.45× real time |

Models: `leophill/whisper-large-v3-turbo-sw-kinyarwanda-ct2` (speech) and NLLB-200 600M int8 (translation).

Quality, read side by side with the Drive version:

* 1119: NDIM gives "in total … took about forty-five minutes"; the Drive version reads "took about a minute" and
  inserts "the average cost of drinking beer". NDIM's translation keeps the interview's structure (questions about
  fuel, time, cost, smoke, stories about gas) and is clearly more usable.
* 1439 (English speech): the Kinyarwanda model also transcribes English well: "The cost is a bit higher compared to
  the gas option that I use currently", "electric and gas … safer than fire because they don't have open flames".
* Still wrong in places: names and codes ("UHN019 ricoding"), some words ("electric stop" for stove). Speaker turns
  are not separated.

## Encoding (keyword reader)

| Recording | Source | Trust | Barrier | Sentiment | Rumour stance |
|---|---|---|---|---|---|
| 1439 | Drive text | 0.51 | 0.32 | +0.16 | none |
| 1439 | NDIM audio | 0.50 | 0.34 | +0.20 | none |
| 1119 | Drive text | 0.49 | 0.34 | 0.00 | spreading (false: "everything I heard took…") |
| 1119 | NDIM audio | 0.50 | 0.33 | −0.01 | spreading ("a lot of stories that people talk about gas") |
| 0006 | Drive text | 0.51 | 0.35 | +0.03 | reported |
| 0027 | Drive text | 0.50 | 0.35 | +0.01 | spreading |
| 2257 | Drive text | 0.50 | 0.33 | 0.00 | none |

Findings:

* **Fixed today: interviewer questions were read as the participant's words.** "Have you heard stories about safety or
  taste of the food?" was counted as a rumour that is spreading. Questions addressed to "you" (with a question mark, or
  starting "tell me / do you / have you …" as machine transcripts lose the mark) are now left out of every count, and
  out of the sandbox's evidence excerpts. Test: `scripts/test_encoder.py::InterviewTests`.
* Scores sit near the neutral point (trust ≈ 0.5, barrier ≈ 0.33) for whole interviews. A long interview mixes many
  topics; one record per interview flattens it. For the workshop, split interviews into answers (one record per
  question/answer) for readable scores.
* Both sources give almost the same scores, so the encoder is not sensitive to which translation was used — but it is
  also reading little signal from either.

## Models and twin

All stages ran (compartmental, agents, regional, graph, digital, bayes, rl, inoculation). The digital twin refuses to
run without the researcher's observed adoption; for this pipeline test it was given an **illustrative placeholder**
(adoption 0.5, no shifts), labelled as such. Bayes: trust 0.52 ± 0.06, barrier 0.35 ± 0.06; the adoption curve is
honestly reported as "not fitted" (no observed series).

## Sandbox: "what if participants had not received stoves?" (hypothetical)

Eight named, overridable assumptions (barrier +0.17 in total, trust −0.08, misinformation risk +0.15, slower rumour
fading, weaker outreach and word of mouth, half the starting adoption). On the five Drive transcripts:
projected final adoption 86% → 78% (−7 points, uncalibrated model days). Top messages to test:

1. Prebunk — "The upfront price is too high" (evidence: "The cost is a bit higher compared to the gas option…").
2. Prebunk — "Food tastes bad or different".
3. Prebunk — "It is not our tradition / habit of cooking on charcoal".

Every sandbox output is marked hypothetical and is never written into the journey's records or export.
