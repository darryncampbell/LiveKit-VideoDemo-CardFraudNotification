// Imported first by main.ts, so the environment is loaded before agent.ts reads it at import time.
// Local development reads agent-node/.env.local; LiveKit Cloud injects LIVEKIT_* and the secrets instead.
import dotenv from 'dotenv';
import { fileURLToPath } from 'node:url';

dotenv.config({ path: fileURLToPath(new URL('../.env.local', import.meta.url)), quiet: true });
