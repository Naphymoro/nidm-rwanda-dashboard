-- Interview recordings transcribed by Whisper on Workers AI (src/ai.ts transcription): audio seconds per UTC day, for the
-- daily audio cap, and recordings per visitor per day (a visitor is a hash of IP address and day, as in ai_visitors).
-- No audio, transcript or file name is kept.
CREATE TABLE IF NOT EXISTS ai_audio_usage (
  day TEXT PRIMARY KEY,
  requests INTEGER NOT NULL DEFAULT 0,
  seconds REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS ai_audio_visitors (
  day TEXT NOT NULL,
  visitor TEXT NOT NULL,
  recordings INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (day, visitor)
);
