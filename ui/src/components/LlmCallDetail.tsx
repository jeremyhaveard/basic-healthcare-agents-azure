import { useState } from 'react'
import type { LlmCallEvent, LlmMessage } from '../api'

const ROLE_STYLE: Record<string, string> = {
  system: 'bg-amber-100 text-amber-800',
  user: 'bg-sky-100 text-sky-800',
  assistant: 'bg-emerald-100 text-emerald-800',
  tool: 'bg-violet-100 text-violet-800',
}

function pretty(text: string): string {
  try {
    return JSON.stringify(JSON.parse(text), null, 2)
  } catch {
    return text
  }
}

function Message({ m, label }: { m: LlmMessage; label?: string }) {
  return (
    <div className="rounded border border-slate-200">
      <div className="flex items-center gap-2 border-b border-slate-100 bg-slate-50 px-2 py-1">
        <span className={`rounded px-1.5 py-px text-[10px] font-medium ${ROLE_STYLE[m.role] ?? 'bg-slate-100'}`}>{m.role}</span>
        {m.tool_call_id && <span className="text-[10px] text-slate-500">result of {m.tool_call_id}</span>}
        {label && <span className="ml-auto text-[10px] text-slate-500">{label}</span>}
      </div>
      {m.content && (
        <pre className="max-h-60 overflow-auto whitespace-pre-wrap break-words p-2 text-[10px] text-slate-800">
          {m.role === 'tool' ? pretty(m.content) : m.content}
        </pre>
      )}
      {m.tool_calls?.map((tc) => (
        <div key={tc.id} className="border-t border-slate-100 p-2">
          <div className="text-[10px] font-medium text-slate-700">
            → tool call <code>{tc.function.name}</code> <span className="text-slate-400">({tc.id})</span>
          </div>
          <pre className="mt-1 whitespace-pre-wrap break-words text-[10px] text-slate-600">{pretty(tc.function.arguments)}</pre>
        </div>
      ))}
    </div>
  )
}

function Section({ title, children, defaultOpen = false }: { title: string; children: React.ReactNode; defaultOpen?: boolean }) {
  const [open, setOpen] = useState(defaultOpen)
  return (
    <div>
      <button className="text-[11px] font-semibold text-slate-700" onClick={() => setOpen(!open)} aria-expanded={open}>
        {open ? '▾' : '▸'} {title}
      </button>
      {open && <div className="mt-1 space-y-1.5">{children}</div>}
    </div>
  )
}

/** Full LLM request/response: every message sent (system, user, context, tool results), tools, and the reply. */
export function LlmCallDetail({ e }: { e: LlmCallEvent }) {
  const [raw, setRaw] = useState(false)
  const msgs = e.request.messages
  return (
    <div className="mt-1 space-y-2 rounded border border-slate-200 bg-white p-2">
      <dl className="grid grid-cols-[auto_1fr] gap-x-2 text-[10px] text-slate-600">
        <dt>endpoint</dt><dd className="break-all font-mono">POST {e.request.endpoint}?api-version={e.request.api_version}</dd>
        <dt>model</dt><dd>{e.response?.model ?? e.request.deployment}</dd>
        {e.request.reasoning_effort && <><dt>reasoning</dt><dd>{e.request.reasoning_effort}</dd></>}
        {e.response && <><dt>finish</dt><dd>{e.response.finish_reason}</dd></>}
        {e.via && <><dt>delivered</dt><dd>{e.via}</dd></>}
      </dl>

      <Section title={`Request: ${msgs.length} message${msgs.length === 1 ? '' : 's'}`} defaultOpen>
        {msgs.map((m, i) => <Message key={i} m={m} label={`#${i + 1}`} />)}
      </Section>

      {e.request.tools.length > 0 && (
        <Section title={`Tools offered to the model: ${e.request.tools.length}`}>
          <pre className="max-h-60 overflow-auto rounded bg-slate-900 p-2 text-[10px] text-slate-100">
            {JSON.stringify(e.request.tools, null, 2)}
          </pre>
        </Section>
      )}

      {e.response && (
        <Section title="Response" defaultOpen>
          <Message m={e.response.message} label={e.response.id} />
        </Section>
      )}
      {e.error && <p className="rounded bg-red-50 p-2 text-[10px] text-red-700">{e.error}</p>}

      {e.usage && (
        <Section title="Usage">
          <pre className="rounded bg-slate-50 p-2 text-[10px]">{JSON.stringify(e.usage, null, 2)}</pre>
        </Section>
      )}

      <button className="text-[11px] text-indigo-600 underline" onClick={() => setRaw(!raw)}>
        {raw ? 'hide' : 'show'} raw JSON
      </button>
      {raw && (
        <pre className="max-h-72 overflow-auto rounded bg-slate-900 p-2 text-[10px] text-slate-100">
          {JSON.stringify(e, null, 2)}
        </pre>
      )}
    </div>
  )
}
