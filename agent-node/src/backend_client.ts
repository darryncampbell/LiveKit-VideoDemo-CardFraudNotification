/**
 * Thin client for the banking backend's agent API.
 *
 * The agent can only ask. Every rule (authentication, unfreeze preconditions,
 * call limits, idempotency) is enforced by the backend.
 */
import { isIP } from 'node:net';

/** The backend said no (403/409). `reason` is safe to tell the LLM. */
export class BackendRefused extends Error {
  readonly statusCode: number;
  readonly reason: string;

  constructor(statusCode: number, reason: string) {
    super(`${statusCode}: ${reason}`);
    this.name = 'BackendRefused';
    this.statusCode = statusCode;
    this.reason = reason;
  }
}

export class InvalidBackendURL extends Error {
  override name = 'InvalidBackendURL';
}

/** The backend URL didn't reach the banking backend: a stopped tunnel, a changed tunnel URL, or the backend is down. */
export class BackendUnreachable extends Error {
  override name = 'BackendUnreachable';
}

/** A glitch worth one retry: a dropped connection, or ngrok reporting an incomplete response. */
class Transient extends Error {
  override name = 'Transient';
}

/**
 * The agent sends X-Agent-Key to this URL, so it must be one we trust.
 *
 * - https only (http://localhost is allowed outside LiveKit Cloud, for local development)
 * - if BACKEND_URL_ALLOWED_HOSTS is set, the host must match one of its entries
 *   (an entry like "ngrok.app" also matches "abc.ngrok.app")
 */
export function validateBackendUrl(
  url: string,
  { runningInCloud, allowedHosts = '' }: { runningInCloud: boolean; allowedHosts?: string },
): string {
  if (!url) {
    throw new InvalidBackendURL(
      'no banking_backend_url in job metadata and BANKING_BACKEND_URL is not set',
    );
  }
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    throw new InvalidBackendURL('backend URL has no host');
  }
  const host = parsed.hostname.toLowerCase().replace(/^\[|\]$/g, '');
  if (!host) throw new InvalidBackendURL('backend URL has no host');
  if (parsed.username || parsed.password) {
    throw new InvalidBackendURL('backend URL must not contain credentials');
  }

  const isLocal = host === 'localhost' || isLoopback(host);
  if (parsed.protocol === 'http:' && isLocal && !runningInCloud) {
    // allowed: local development
  } else if (parsed.protocol !== 'https:') {
    throw new InvalidBackendURL('backend URL must use https');
  }

  const allowed = allowedHosts
    .split(',')
    .map((h) => h.trim().toLowerCase().replace(/^\.+/, ''))
    .filter(Boolean);
  if (allowed.length && !isLocal && !allowed.some((h) => host === h || host.endsWith('.' + h))) {
    throw new InvalidBackendURL('backend host is not in BACKEND_URL_ALLOWED_HOSTS');
  }
  return url.replace(/\/+$/, '');
}

function isLoopback(host: string): boolean {
  const kind = isIP(host);
  if (kind === 4) return host.startsWith('127.');
  if (kind === 6) return host === '::1';
  return false;
}

// ERR_NGROK_3004: the backend returned an invalid or incomplete HTTP response (typically a dropped keep-alive
// connection between ngrok and the backend). Unlike ERR_NGROK_3200 (tunnel offline), it usually clears at once.
const TRANSIENT_NGROK_ERRORS = new Set(['ERR_NGROK_3004']);

// Python's client: 10 s to connect, 30 s per read. fetch has one deadline, so it covers the longest
// request: a 20 s long poll on an app request, plus headroom.
const REQUEST_TIMEOUT_MS = 40_000;

type Json = Record<string, any>;
type Fetch = typeof fetch;

export type AppRequestStatus = 'pending' | 'approved' | string;

export class BackendClient {
  readonly baseUrl: string;
  readonly #agentKey: string;
  readonly #fetch: Fetch;

  constructor(baseUrl: string, options: { agentKey?: string; fetch?: Fetch } = {}) {
    this.baseUrl = baseUrl.replace(/\/+$/, '');
    this.#agentKey = options.agentKey ?? process.env.AGENT_API_KEY ?? '';
    this.#fetch = options.fetch ?? fetch;
  }

  /** Nothing to release (fetch pools connections globally); kept so callers read the same as the Python agent. */
  async aclose(): Promise<void> {}

  /**
   * One request to the backend. A transient tunnel or connection glitch is retried once, half a second later.
   *
   * ngrok occasionally reports ERR_NGROK_3004 (an incomplete response from the backend) on a request that would
   * succeed a moment later. Retrying is safe because the agent API is idempotent (a repeated request returns the
   * same result); pass retry: false for the one call that isn't.
   */
  async #request(
    method: string,
    path: string,
    { retry = true, json, params }: { retry?: boolean; json?: unknown; params?: Record<string, string | number> } = {},
  ): Promise<Json> {
    try {
      return await this.#requestOnce(method, path, json, params);
    } catch (e) {
      if (!(e instanceof Transient)) throw e;
      if (!retry) throw new BackendUnreachable('the backend connection failed');
    }
    await new Promise((r) => setTimeout(r, 500));
    try {
      return await this.#requestOnce(method, path, json, params);
    } catch (e) {
      if (e instanceof Transient) throw new BackendUnreachable(e.message);
      throw e;
    }
  }

  async #requestOnce(
    method: string,
    path: string,
    json: unknown,
    params: Record<string, string | number> | undefined,
  ): Promise<Json> {
    const url = new URL(this.baseUrl + path);
    for (const [k, v] of Object.entries(params ?? {})) url.searchParams.set(k, String(v));
    const headers: Record<string, string> = { 'X-Agent-Key': this.#agentKey };
    if (json !== undefined) headers['Content-Type'] = 'application/json';

    let r: Response;
    try {
      r = await this.#fetch(url, {
        method,
        headers,
        ...(json !== undefined ? { body: JSON.stringify(json) } : {}),
        signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
      });
    } catch (e) {
      const name = (e as Error)?.name;
      if (name === 'TimeoutError' || name === 'AbortError') {
        throw new BackendUnreachable(`can't connect (${name})`);
      }
      // fetch reports refused, reset and dropped connections as a TypeError ("fetch failed").
      const cause = ((e as { cause?: { code?: string } })?.cause?.code ?? name) || 'error';
      throw new Transient(`connection failed (${cause})`);
    }

    const code = r.headers.get('ngrok-error-code');
    if (code) {
      if (TRANSIENT_NGROK_ERRORS.has(code)) {
        throw new Transient(`ngrok ${code}: the backend gave an incomplete response`);
      }
      // ngrok answers for an offline tunnel itself, e.g. ERR_NGROK_3200 "endpoint is offline".
      throw new BackendUnreachable(`ngrok ${code}: the tunnel is offline or its URL has changed`);
    }
    if (r.status === 403 || r.status === 409) {
      let reason = 'refused';
      try {
        reason = ((await r.json()) as Json).reason ?? 'refused';
      } catch {
        // not JSON: keep the generic reason
      }
      throw new BackendRefused(r.status, reason);
    }
    if (!r.ok) {
      throw new Error(`backend ${method} ${path} failed: HTTP ${r.status}`);
    }
    return (await r.json()) as Json;
  }

  // -- calls
  startCallAttempt(alertId: string, roomName: string): Promise<Json> {
    // Not retried: if the first request reached the backend, a repeat would be refused as call_already_in_progress.
    return this.#request('POST', `/agent/alerts/${alertId}/call-attempts`, {
      json: { room_name: roomName },
      retry: false,
    });
  }

  recordOutcome(attemptId: string, outcome: string): Promise<Json> {
    return this.#request('POST', `/agent/call-attempts/${attemptId}/outcome`, { json: { outcome } });
  }

  // -- conversation
  getAlert(alertId: string): Promise<Json> {
    return this.#request('GET', `/agent/alerts/${alertId}`);
  }

  sendAuthRequest(alertId: string): Promise<Json> {
    return this.#request('POST', `/agent/alerts/${alertId}/auth-requests`);
  }

  async getAppRequest(requestId: string, wait = 0): Promise<AppRequestStatus> {
    const body = await this.#request('GET', `/agent/app-requests/${requestId}`, { params: { wait } });
    return body.status;
  }

  recordAnswer(alertId: string, transactionId: string, recognised: boolean, via: string): Promise<Json> {
    return this.#request('POST', `/agent/alerts/${alertId}/transactions/${transactionId}/answer`, {
      json: { recognised, via },
    });
  }

  requestUnfreeze(alertId: string): Promise<Json> {
    return this.#request('POST', `/agent/alerts/${alertId}/unfreeze-requests`);
  }

  resolveFraud(alertId: string): Promise<Json> {
    return this.#request('POST', `/agent/alerts/${alertId}/resolve-fraud`);
  }

  optOut(alertId: string): Promise<Json> {
    return this.#request('POST', `/agent/alerts/${alertId}/opt-out`);
  }

  recordTransfer(alertId: string, summary: string): Promise<Json> {
    return this.#request('POST', `/agent/alerts/${alertId}/transfer`, { json: { summary } });
  }

  async postEvent(alertId: string, type: string, data: Json = {}): Promise<void> {
    try {
      await this.#request('POST', `/agent/alerts/${alertId}/events`, { json: { type, data } });
    } catch {
      // audit events are best effort; never break the call for them
    }
  }

  // -- test mode (simulations)
  setupTestScenario(name: string): Promise<Json> {
    return this.#request('POST', `/test/scenarios/${name}/setup`);
  }

  testAlertState(alertId: string): Promise<Json> {
    return this.#request('GET', `/test/alerts/${alertId}/state`);
  }

  /** Test helper: change a backend setting (used by the conversation tests). */
  async patchSettings(settings: Json): Promise<void> {
    const r = await this.#fetch(`${this.baseUrl}/api/settings`, {
      method: 'PATCH',
      headers: { 'X-Agent-Key': this.#agentKey, 'Content-Type': 'application/json' },
      body: JSON.stringify(settings),
    });
    if (!r.ok) throw new Error(`PATCH /api/settings failed: HTTP ${r.status}`);
  }
}
