import { useState } from 'react'
import { AGENT_STYLES, type ChatEvent, type LlmCallEvent, type Me } from '../api'
import { AgentCalls } from './AgentCalls'
import { LlmCallDetail } from './LlmCallDetail'

export interface TraceEntry {
  id: number
  at: number
  event: ChatEvent
}

function describe(e: ChatEvent): { agent: string; title: string; detail?: string } {
  switch (e.type) {
    case 'plan':
      return { agent: 'orchestrator', title: `Plan → ${e.agents.join(', ')}`, detail: e.reason }
    case 'a2a_request':
      return {
        agent: e.agent,
        title: `→ ${e.method}`,
        detail: [
          `to ${e.agent_name}`,
          e.as_user && `as ${e.as_user.name} (${e.as_user.roles.join(', ') || 'no role'})`,
          e.auth,
        ].filter(Boolean).join(' · '),
      }
    case 'a2a_event':
      return {
        agent: e.agent,
        title: `← ${e.kind}${e.state ? `: ${e.state}` : ''}`,
        detail: e.text || undefined,
      }
    case 'agent_result':
      return { agent: e.agent, title: `✓ result (${e.state})`, detail: e.data ? 'includes structured data part' : undefined }
    case 'auth':
      return {
        agent: 'orchestrator',
        title: `🔐 Identity: ${e.user.name}`,
        detail: `roles: ${e.user.roles.join(', ') || 'none'} · ${e.detail}`,
      }
    case 'shield':
      return { agent: 'orchestrator', title: e.attack ? '🛡️ Prompt Shields: blocked' : '🛡️ Prompt Shields', detail: e.detail }
    case 'durability':
      return { agent: 'orchestrator', title: e.resumed ? '⏯️ Resumed from checkpoint' : '💾 Conversation state loaded', detail: e.detail }
    case 'checkpoint':
      return { agent: 'orchestrator', title: `💾 Checkpoint · step ${e.step}`, detail: `${e.next.length ? `next: ${e.next.join(', ')}` : 'run complete'} · ${e.store}` }
    case 'conversation':
      return { agent: 'orchestrator', title: 'Conversation', detail: e.conversation_id }
    case 'agent_auth':
      return { agent: e.agent, title: `🔐 Agent validated token: ${e.name}`, detail: e.policy }
    case 'llm_call':
      return { agent: e.agent, title: `◆ LLM call · ${e.step}`, detail: llmSummary(e) }
    case 'answer':
      return { agent: 'orchestrator', title: 'Final answer synthesized' }
    case 'error':
      return { agent: e.agent ?? 'orchestrator', title: 'Error', detail: e.message }
    default:
      return { agent: 'orchestrator', title: e.type }
  }
}

function llmSummary(e: LlmCallEvent): string {
  const u = e.usage
  const tokens = u ? `${u.prompt_tokens ?? '?'} in → ${u.completion_tokens ?? '?'} out` +
    (u.completion_tokens_details?.reasoning_tokens ? ` (${u.completion_tokens_details.reasoning_tokens} reasoning)` : '') : ''
  const calls = e.response?.message.tool_calls
  const outcome = e.error ? 'failed' : calls?.length ? `asks for ${calls.map((c) => c.function.name).join(', ')}` : 'final text'
  return [`${e.request.messages.length} msgs`, tokens, `${(e.duration_ms / 1000).toFixed(1)}s`, outcome]
    .filter(Boolean).join(' · ')
}

/** Who the agents are called as: the claims the runtime validated from the Entra access token. */
function CallingAs({ me }: { me: Me }) {
  const [open, setOpen] = useState(false)
  const expires = me.expires_at ? Math.round((me.expires_at * 1000 - Date.now()) / 60000) : null
  return (
    <div className="border-b border-slate-200 bg-slate-50 px-4 py-2 text-xs">
      <div className="flex items-center gap-2">
        <span className="text-slate-500">Calling agents as</span>
        <span className="font-medium text-slate-800">{me.name}</span>
        {me.roles.length ? me.roles.map((r) => (
          <span key={r} className="rounded-full bg-indigo-100 px-2 py-px text-[10px] text-indigo-800">{r}</span>
        )) : <span className="rounded-full bg-red-100 px-2 py-px text-[10px] text-red-800">no role</span>}
        <button className="ml-auto text-[11px] text-indigo-600 underline" onClick={() => setOpen(!open)} aria-expanded={open}>
          {open ? 'hide' : 'claims'}
        </button>
      </div>
      <p className="mt-0.5 text-[11px] text-slate-500">
        {me.authenticated
          ? 'Entra access token, validated by the runtime and forwarded as a Bearer token on every A2A call; each agent validates it again.'
          : 'Local development identity: no sign-in configured, no token sent.'}
      </p>
      {open && (
        <dl className="mt-1.5 grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 text-[11px] text-slate-600">
          <dt>username</dt><dd className="break-all">{me.username || '—'}</dd>
          <dt>object id (oid)</dt><dd className="break-all font-mono">{me.oid}</dd>
          <dt>roles</dt><dd>{me.roles.join(', ') || 'none'}</dd>
          <dt>scopes (scp)</dt><dd>{me.scopes.join(' ') || '—'}</dd>
          {expires !== null && <><dt>token expires</dt><dd>in {expires} min</dd></>}
        </dl>
      )}
    </div>
  )
}

export function TracePanel({ entries, me, onClear }: { entries: TraceEntry[]; me?: Me | null; onClear: () => void }) {
  const [open, setOpen] = useState<number | null>(null)
  const [view, setView] = useState<'calls' | 'timeline'>('calls')
  const start = entries[0]?.at ?? 0

  return (
    <aside className="flex h-full flex-col border-l border-slate-200 bg-white">
      <div className="flex items-center justify-between border-b border-slate-200 px-4 py-3">
        <div>
          <h2 className="text-sm font-semibold">A2A protocol trace</h2>
          <p className="text-xs text-slate-500">Who called which agent, how it was authorized, what it did</p>
        </div>
        <button onClick={onClear} className="text-xs text-slate-500 underline">Clear</button>
      </div>
      {me && <CallingAs me={me} />}
      <div className="flex gap-1 border-b border-slate-200 px-3 pt-2 text-xs" role="tablist">
        {([['calls', 'Agent calls'], ['timeline', 'Timeline']] as const).map(([k, label]) => (
          <button key={k} role="tab" aria-selected={view === k} onClick={() => setView(k)}
            className={`rounded-t-md border-b-2 px-3 py-1.5 ${view === k ? 'border-indigo-600 font-medium text-indigo-700' : 'border-transparent text-slate-500 hover:text-slate-700'}`}>
            {label}
          </button>
        ))}
      </div>
      {view === 'calls' && <div className="flex-1 overflow-y-auto" aria-live="polite"><AgentCalls entries={entries} /></div>}
      <ol className={`flex-1 overflow-y-auto p-3 text-xs ${view === 'timeline' ? '' : 'hidden'}`} aria-live="polite">
        {entries.length === 0 && <li className="p-4 text-center text-slate-400">Send a message to see agent-to-agent traffic.</li>}
        {entries.map((t) => {
          const d = describe(t.event)
          const style = AGENT_STYLES[d.agent] ?? AGENT_STYLES.orchestrator
          const isLlm = t.event.type === 'llm_call'
          const payload = isLlm ? t.event : t.event.type === 'auth' ? t.event.user : t.event.type === 'agent_auth' ? t.event : 'payload' in t.event ? t.event.payload : t.event.type === 'agent_result' ? t.event.data : undefined
          return (
            <li key={t.id} className="relative border-l-2 border-slate-200 pb-3 pl-4">
              <span className={`absolute -left-[5px] top-1 h-2 w-2 rounded-full ${style.dot}`} />
              <div className="flex items-baseline gap-2">
                <span className={`rounded border px-1.5 py-px text-[10px] ${style.color}`}>{style.label}</span>
                <span className="font-medium">{d.title}</span>
                <span className="ml-auto tabular-nums text-slate-400">+{((t.at - start) / 1000).toFixed(1)}s</span>
              </div>
              {d.detail && <p className="mt-0.5 break-words text-slate-600">{d.detail}</p>}
              {payload !== undefined && payload !== null && (
                <>
                  <button className="mt-0.5 text-[11px] text-indigo-600 underline"
                    onClick={() => setOpen(open === t.id ? null : t.id)} aria-expanded={open === t.id}>
                    {open === t.id ? 'hide' : 'show'} {isLlm ? 'prompts & response' : 'payload'}
                  </button>
                  {open === t.id && t.event.type === 'llm_call' && <LlmCallDetail e={t.event} />}
                  {open === t.id && !isLlm && (
                    <pre className="mt-1 max-h-72 overflow-auto rounded bg-slate-900 p-2 text-[10px] text-slate-100">
                      {JSON.stringify(payload, null, 2)}
                    </pre>
                  )}
                </>
              )}
            </li>
          )
        })}
      </ol>
    </aside>
  )
}
