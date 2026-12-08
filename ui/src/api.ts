// Typed client for the agent runtime's /api endpoints. Every call carries the Entra access token.
import { authHeaders } from './auth'

export interface AgentSkill {
  id: string
  name: string
  description: string
  examples?: string[]
  tags?: string[]
}

export interface AgentCard {
  name: string
  description: string
  version: string
  supportedInterfaces: { url: string; protocolBinding: string; protocolVersion?: string }[]
  capabilities: { streaming?: boolean; pushNotifications?: boolean }
  defaultInputModes: string[]
  defaultOutputModes: string[]
  skills: AgentSkill[]
}

export interface AgentInfo {
  slug: string
  card: AgentCard
}

/** Identity claims the runtime validated from the token (never the token itself). */
export interface Me {
  oid: string
  name: string
  username: string
  roles: string[]
  scopes: string[]
  authenticated: boolean
  expires_at?: number | null
}

export interface Health {
  status: string
  llm_provider: string
  ehr_db: boolean
  state_store?: string
}

/** A saved conversation (from the orchestrator's LangGraph checkpoints). */
export interface SavedConversation {
  conversation_id: string
  turns: { role: 'user' | 'assistant'; text: string }[]
  interrupted: { question: string; target: string; next: string[] } | null
}

/** OpenAI-style chat message as sent to / returned by the LLM endpoint. */
export interface LlmMessage {
  role: string
  content?: string | null
  tool_calls?: { id: string; function: { name: string; arguments: string } }[]
  tool_call_id?: string
  [key: string]: unknown
}

/** One full LLM round trip (orchestrator or agent), including every prompt sent. */
export interface LlmCallEvent {
  type: 'llm_call'
  agent: string
  step: string
  via?: string
  duration_ms: number
  request: { deployment: string; api_version: string; reasoning_effort?: string | null; endpoint: string; messages: LlmMessage[]; tools: unknown[] }
  response?: { id: string; model: string; finish_reason: string; message: LlmMessage }
  usage?: {
    prompt_tokens?: number
    completion_tokens?: number
    total_tokens?: number
    completion_tokens_details?: { reasoning_tokens?: number }
    [key: string]: unknown
  } | null
  error?: string
}

/** Events streamed from /api/chat (server-sent events). */
export type ChatEvent =
  | { type: 'plan'; agents: string[]; reason: string }
  | {
      type: 'a2a_request'; agent: string; agent_name: string; method: string; payload: unknown; auth?: string
      as_user?: { name: string; roles: string[] } | null
      url?: string
      question?: string
      context_sent?: string | null
      file_sent?: string | null
    }
  | (Me & { type: 'agent_auth'; agent: string; task_id: string; policy: string; validated: string })
  | { type: 'a2a_event'; agent: string; kind: string; state?: string; text?: string; payload: unknown }
  | {
      type: 'agent_result'; agent: string; agent_name: string; state: string; text: string; data?: unknown
      task_id?: string; duration_ms?: number
    }
  | LlmCallEvent
  | { type: 'auth'; user: Me; detail: string }
  | { type: 'shield'; checked: boolean; attack: boolean; detail: string }
  | { type: 'conversation'; conversation_id: string }
  | { type: 'durability'; resumed: boolean; store: string; detail: string; turns?: number }
  | { type: 'checkpoint'; agent: string; step: number; source?: string; next: string[]; store: string }
  | { type: 'answer'; text: string }
  | { type: 'error'; message: string; agent?: string }
  | { type: 'done' }

async function getJson<T>(url: string): Promise<T> {
  const res = await fetch(url, { headers: await authHeaders() })
  if (!res.ok) throw new Error(`${url}: ${res.status} ${await res.text()}`)
  return res.json() as Promise<T>
}

export const api = {
  /** Signed-in user, or null when not signed in (401). */
  async me(): Promise<Me | null> {
    const res = await fetch('/api/me', { headers: await authHeaders() })
    if (res.status === 401) return null
    if (!res.ok) throw new Error(`/api/me: ${res.status}`)
    return res.json() as Promise<Me>
  },
  health: async (): Promise<Health> => (await fetch('/api/health')).json(),
  agents: () => getJson<AgentInfo[]>('/api/agents'),

  conversation: (id: string) => getJson<SavedConversation>(`/api/conversations/${encodeURIComponent(id)}`),

  async uploadProtocol(file: File): Promise<{ doc_id: string; filename: string; pages: number }> {
    const body = new FormData()
    body.append('file', file)
    const res = await fetch('/api/protocols', { method: 'POST', body, headers: await authHeaders() })
    if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail ?? res.statusText)
    return res.json()
  },

  /** POST a chat message and invoke onEvent for every SSE event until the stream ends. */
  async chat(
    req: { message: string; target: string; protocol_doc_id?: string; conversation_id?: string },
    onEvent: (e: ChatEvent) => void,
    signal?: AbortSignal,
  ): Promise<void> {
    const res = await fetch('/api/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...(await authHeaders()) },
      body: JSON.stringify(req),
      signal,
    })
    if (!res.ok || !res.body) throw new Error(`Chat failed: ${res.status} ${await res.text()}`)
    const reader = res.body.pipeThrough(new TextDecoderStream()).getReader()
    let buffer = ''
    for (;;) {
      const { value, done } = await reader.read()
      if (done) break
      buffer += value
      let idx
      while ((idx = buffer.indexOf('\n\n')) >= 0) {
        const chunk = buffer.slice(0, idx)
        buffer = buffer.slice(idx + 2)
        for (const line of chunk.split('\n')) {
          if (line.startsWith('data: ')) onEvent(JSON.parse(line.slice(6)) as ChatEvent)
        }
      }
    }
  },
}

export const AGENT_STYLES: Record<string, { label: string; color: string; dot: string; icon: string }> = {
  orchestrator: { label: 'Orchestrator', color: 'text-slate-700 bg-slate-100 border-slate-300', dot: 'bg-slate-500', icon: '🧭' },
  ehr: { label: 'EHR & Claims', color: 'text-sky-800 bg-sky-50 border-sky-200', dot: 'bg-sky-500', icon: '🩺' },
  trials: { label: 'Clinical Trials', color: 'text-violet-800 bg-violet-50 border-violet-200', dot: 'bg-violet-500', icon: '🧪' },
  pophealth: { label: 'Census & CDC', color: 'text-emerald-800 bg-emerald-50 border-emerald-200', dot: 'bg-emerald-500', icon: '📊' },
}
