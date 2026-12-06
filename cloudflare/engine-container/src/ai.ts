// The research assistant's model, on Workers AI. The engine (backend/app/agent.py, provider "openai-compatible") calls
// /__ai/v1/chat/completions on this Worker with NDIM_AI_TOKEN; the Worker answers through the AI binding, which speaks
// the same chat-completions format (streaming and tool calls included), so no outside API key or company is involved.
//
// Costs stay inside the free allowance: the Worker picks the model (the engine cannot ask for a dearer one), caps the
// reply length, stops for the day once NDIM_AI_DAILY_NEURONS are used (Workers AI gives 10,000 a day free), and limits
// each visitor's assistant messages per day (visitorAllowed, checked on /agent/chat before the engine sees it).
//
// Recordings: the engine (backend/app/transcription.py) sends interview audio to /__ai/v1/audio/transcriptions, an
// OpenAI-style multipart route answered by Whisper on Workers AI. The audio is passed through, never stored. Its Neurons
// count against the same daily cap as the assistant, and transcribed audio minutes have their own daily cap
// (NDIM_AI_DAILY_AUDIO_MINUTES) and per-visitor count (NDIM_AI_VISITOR_RECORDINGS, checked on /engine/transcribe).

export interface AiEnv {
  AI: Ai;
  DB: D1Database;
  NDIM_AI_TOKEN?: string;
  NDIM_AI_MODEL?: string;
  NDIM_AI_DAILY_NEURONS?: string;
  NDIM_AI_VISITOR_MESSAGES?: string;
  NDIM_AI_WHISPER_MODEL?: string;
  NDIM_AI_DAILY_AUDIO_MINUTES?: string;
  NDIM_AI_VISITOR_RECORDINGS?: string;
  NDIM_AI_MAX_AUDIO_MB?: string;
}

const DAILY_NEURONS = 9000; // under the free 10,000, leaving room for replies already streaming when the cap is reached
const VISITOR_MESSAGES = 40;
const MAX_TOKENS = 3000; // reasoning models (GLM, DeepSeek) spend part of it thinking; 1500 left some answers empty
const WHISPER = "@cf/openai/whisper-large-v3-turbo";
const NEURONS_PER_AUDIO_MINUTE = 46.63; // Workers AI price list for whisper-large-v3-turbo ($0.00051 an audio minute)
const DAILY_AUDIO_MINUTES = 60; // about 2,800 Neurons: recordings cannot use up the assistant's day on their own
const VISITOR_RECORDINGS = 10;
const MAX_AUDIO_MB = 25;
const RESETS = "It resets at 00:00 UTC (2 a.m. in Kigali). Journeys and every NDIM tool still work with the buttons.";

const today = () => new Date().toISOString().slice(0, 10);

// The engine shows error.message to the researcher (agent.py _raise_for).
const refusal = (message: string, status: number) =>
  new Response(JSON.stringify({ error: { message } }), { status, headers: { "Content-Type": "application/json", "Cache-Control": "no-store" } });

async function sha256(text: string) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export function toBase64(bytes: Uint8Array) {
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(binary);
}

function record(env: AiEnv, neurons: number) {
  return env.DB.prepare(
    "INSERT INTO ai_usage (day, requests, neurons) VALUES (?, 1, ?) " +
    "ON CONFLICT(day) DO UPDATE SET requests = requests + 1, neurons = neurons + excluded.neurons",
  ).bind(today(), neurons).run();
}

/** Counts the visitor's assistant message (or recording); false once they have used today's share. */
export async function visitorAllowed(request: Request, env: AiEnv, kind: "messages" | "recordings" = "messages") {
  const day = today();
  const visitor = (await sha256(`${request.headers.get("CF-Connecting-IP") || "unknown"}|${day}`)).slice(0, 32);
  const [table, limit] = kind === "messages"
    ? ["ai_visitors", Number(env.NDIM_AI_VISITOR_MESSAGES || VISITOR_MESSAGES)]
    : ["ai_audio_visitors", Number(env.NDIM_AI_VISITOR_RECORDINGS || VISITOR_RECORDINGS)];
  try {
    const row = await env.DB.prepare(
      `INSERT INTO ${table} (day, visitor, ${kind}) VALUES (?, ?, 1) ` +
      `ON CONFLICT(day, visitor) DO UPDATE SET ${kind} = ${kind} + 1 RETURNING ${kind} AS used`,
    ).bind(day, visitor).first<{ used: number }>();
    return (row?.used ?? 1) <= limit;
  } catch (error) {
    console.error(`visitor ${kind} count failed; letting the request through (the daily cap still holds)`, error);
    return true;
  }
}

export function visitorRefusal(kind: "messages" | "recordings" = "messages") {
  // Engine routes' errors are read as {detail}, like the engine's own.
  const what = kind === "messages" ? "assistant messages" : "recording transcriptions";
  return new Response(JSON.stringify({ detail: `You have used today's ${what} on this demo. ${RESETS}` }),
    { status: 429, headers: { "Content-Type": "application/json", "Cache-Control": "no-store" } });
}

export async function aiProxy(request: Request, env: AiEnv, ctx: ExecutionContext): Promise<Response> {
  const token = (request.headers.get("Authorization") || "").replace(/^Bearer\s+/i, "");
  if (!env.NDIM_AI_TOKEN || token !== env.NDIM_AI_TOKEN || request.method !== "POST") return new Response("Not Found", { status: 404 });
  const path = new URL(request.url).pathname;
  if (path === "/__ai/v1/audio/transcriptions") return transcription(request, env, ctx);
  if (!env.NDIM_AI_MODEL || path !== "/__ai/v1/chat/completions") return new Response("Not Found", { status: 404 });

  let used: { neurons: number } | null;
  try {
    used = await env.DB.prepare("SELECT neurons FROM ai_usage WHERE day = ?").bind(today()).first<{ neurons: number }>();
  } catch (error) {
    console.error("reading today's AI usage failed; refusing (the cap must hold)", error);
    return refusal("The research assistant is unavailable right now. Try again in a minute.", 503);
  }
  if ((used?.neurons ?? 0) >= Number(env.NDIM_AI_DAILY_NEURONS || DAILY_NEURONS)) {
    return refusal(`The research assistant has used today's free allowance. ${RESETS}`, 429);
  }
  let body: any;
  try {
    body = await request.json();
  } catch {
    return refusal("The request body is not JSON.", 400);
  }
  const inputs = {
    messages: body.messages,
    ...(body.tools ? { tools: body.tools } : {}),
    temperature: typeof body.temperature === "number" ? body.temperature : 0.3,
    max_tokens: Math.min(Number(body.max_tokens) || MAX_TOKENS, MAX_TOKENS),
    stream: body.stream === true,
  };
  let out: any;
  try {
    out = await env.AI.run(env.NDIM_AI_MODEL as any, inputs as any);
  } catch (error) {
    console.error("Workers AI failed", error);
    return refusal("The research assistant's model is not answering right now. Try again in a minute.", 502);
  }
  if (!(out instanceof ReadableStream)) {
    ctx.waitUntil(record(env, Number(out?.usage?.neurons) || 0));
    return Response.json(out);
  }
  // Each streamed chunk carries the running usage; the last Neurons figure is the reply's total.
  let neurons = 0;
  let tail = "";
  const decoder = new TextDecoder();
  const counted = new TransformStream<Uint8Array, Uint8Array>({
    transform(chunk, controller) {
      const text = tail + decoder.decode(chunk, { stream: true });
      for (const match of text.matchAll(/"neurons":\s*([\d.]+)/g)) neurons = Math.max(neurons, Number(match[1]));
      tail = text.slice(-64); // a figure split across chunks is read on the next one
      controller.enqueue(chunk);
    },
    flush() {
      ctx.waitUntil(record(env, neurons));
    },
  });
  return new Response(out.pipeThrough(counted), { headers: { "Content-Type": "text/event-stream", "Cache-Control": "no-store" } });
}

/** Whisper on Workers AI for interview recordings, answered in OpenAI's verbose_json shape. Audio is never stored. */
async function transcription(request: Request, env: AiEnv, ctx: ExecutionContext): Promise<Response> {
  const unavailable = "Online transcription is unavailable right now. Try again in a minute, or transcribe on your own computer.";
  let used: { neurons: number } | null;
  let audio: { seconds: number } | null;
  try {
    used = await env.DB.prepare("SELECT neurons FROM ai_usage WHERE day = ?").bind(today()).first<{ neurons: number }>();
    audio = await env.DB.prepare("SELECT seconds FROM ai_audio_usage WHERE day = ?").bind(today()).first<{ seconds: number }>();
  } catch (error) {
    console.error("reading today's AI usage failed; refusing (the cap must hold)", error);
    return refusal(unavailable, 503);
  }
  if ((used?.neurons ?? 0) >= Number(env.NDIM_AI_DAILY_NEURONS || DAILY_NEURONS)
      || (audio?.seconds ?? 0) >= 60 * Number(env.NDIM_AI_DAILY_AUDIO_MINUTES || DAILY_AUDIO_MINUTES)) {
    return refusal(`Online transcription has used today's free allowance. ${RESETS}`, 429);
  }
  let file: FormDataEntryValue | null;
  let language = "";
  try {
    const form = await request.formData();
    file = form.get("file");
    language = String(form.get("language") || "");
  } catch {
    return refusal("The request is not a multipart form with a file.", 400);
  }
  if (!file || typeof file === "string") return refusal("No audio file was sent.", 400);
  const maxBytes = Number(env.NDIM_AI_MAX_AUDIO_MB || MAX_AUDIO_MB) * 1024 * 1024;
  if (file.size > maxBytes) return refusal(`Recordings over ${maxBytes / 1024 / 1024} MB cannot be transcribed online.`, 413);
  const model = env.NDIM_AI_WHISPER_MODEL || WHISPER;
  let out: Ai_Cf_Openai_Whisper_Large_V3_Turbo_Output;
  try {
    out = await env.AI.run(model as typeof WHISPER, {
      audio: toBase64(new Uint8Array(await file.arrayBuffer())),
      task: "transcribe",
      ...(/^[a-z]{2}$/.test(language) ? { language } : {}), // Whisper has no Kinyarwanda: the engine sends no code for it
      vad_filter: true,
      condition_on_previous_text: false, // fewer invented loops over silence
    });
  } catch (error) {
    console.error("Workers AI transcription failed", error);
    return refusal("The speech-to-text model could not transcribe this recording (format or length). Try MP3 or WAV.", 502);
  }
  const seconds = Number(out.transcription_info?.duration) || 0;
  ctx.waitUntil(Promise.all([
    record(env, (seconds / 60) * NEURONS_PER_AUDIO_MINUTE),
    env.DB.prepare(
      "INSERT INTO ai_audio_usage (day, requests, seconds) VALUES (?, 1, ?) " +
      "ON CONFLICT(day) DO UPDATE SET requests = requests + 1, seconds = seconds + excluded.seconds",
    ).bind(today(), seconds).run(),
  ]));
  return Response.json({
    text: out.text || "",
    language: out.transcription_info?.language ?? null,
    language_probability: out.transcription_info?.language_probability ?? null,
    duration: out.transcription_info?.duration ?? null,
    segments: (out.segments || []).map((s) => ({ start: s.start, end: s.end, text: s.text, avg_logprob: s.avg_logprob, no_speech_prob: s.no_speech_prob })),
    model,
  }, { headers: { "Cache-Control": "no-store" } });
}
