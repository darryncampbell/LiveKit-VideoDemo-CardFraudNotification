/**
 * Worker entry point for the Node.js fraud alert agent.
 *
 * Run locally:   pnpm dev      (lk agent dev)
 */
import './env.ts';
import { ServerOptions, cli, defineAgent } from '@livekit/agents';
import { fileURLToPath } from 'node:url';
import { AGENT_NAME, entrypoint, onSimulationEnd } from './agent.ts';

export default defineAgent({
  entry: entrypoint,
  onSimulationEnd,
});

cli.runApp(
  new ServerOptions({
    agent: fileURLToPath(import.meta.url),
    agentName: AGENT_NAME,
  }),
);
