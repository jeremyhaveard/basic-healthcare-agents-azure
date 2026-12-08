import { useState } from 'react'
import { AGENT_STYLES, type ChatEvent, type LlmCallEvent } from '../api'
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
      return { agent: e.agent, title: `→ ${e.method}`, detail: `to ${e.agent_name}${e.auth ? ` · ${e.auth}` : ''}` }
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

export function TracePanel({ entries, onClear }: { entries: TraceEntry[]; onClear: () => void }) {
  const [open, setOpen] = useState<number | null>(null)
  const start = entries[0]?.at ?? 0

  return (
    <aside className="flex h-full flex-col border-l border-slate-200 bg-white">
      <div className="flex items-center justify-between border-b border-slate-200 px-4 py-3">
        <div>
          <h2 className="text-sm font-semibold">A2A protocol trace</h2>
          <p className="text-xs text-slate-500">JSON-RPC messages, task events and LLM calls, live</p>
        </div>
        <button onClick={onClear} className="text-xs text-slate-500 underline">Clear</button>
      </div>
      <ol className="flex-1 overflow-y-auto p-3 text-xs" aria-live="polite">
        {entries.length === 0 && <li className="p-4 text-center text-slate-400">Send a message to see agent-to-agent traffic.</li>}
        {entries.map((t) => {
          const d = describe(t.event)
          const style = AGENT_STYLES[d.agent] ?? AGENT_STYLES.orchestrator
          const isLlm = t.event.type === 'llm_call'
          const payload = isLlm ? t.event : t.event.type === 'auth' ? t.event.user : 'payload' in t.event ? t.event.payload : t.event.type === 'agent_result' ? t.event.data : undefined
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
