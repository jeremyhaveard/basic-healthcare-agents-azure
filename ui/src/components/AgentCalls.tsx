import { useState } from 'react'
import { AGENT_STYLES, type ChatEvent, type LlmCallEvent } from '../api'
import type { TraceEntry } from './TracePanel'

type Req = Extract<ChatEvent, { type: 'a2a_request' }>
type Auth = Extract<ChatEvent, { type: 'agent_auth' }>
type Result = Extract<ChatEvent, { type: 'agent_result' }>

interface AgentCall {
  id: number
  agent: string
  request: Req
  auth?: Auth
  result?: Result
  tools: string[]
  decisions: string[]
  state: string[] // checkpoint / resume lines from the agent's LangGraph run
  progress: string[]
  llm: LlmCallEvent[]
  error?: string
}

interface Orchestration {
  plan?: Extract<ChatEvent, { type: 'plan' }>
  user?: Extract<ChatEvent, { type: 'auth' }>
  shield?: Extract<ChatEvent, { type: 'shield' }>
  durability?: Extract<ChatEvent, { type: 'durability' }>
  checkpoints: number
  llm: LlmCallEvent[]
  answered: boolean
}

const DECISION = /^(🔒|🔎|🛡️|🧱|🧹)/
const STATE = /^(💾|⏯️)/

/** Folds the raw event stream into one record per A2A call (an agent can be called more than once). */
function group(entries: TraceEntry[]): { orch: Orchestration; calls: AgentCall[] } {
  const orch: Orchestration = { llm: [], answered: false, checkpoints: 0 }
  const calls: AgentCall[] = []
  const open: Record<string, AgentCall> = {}
  for (const { id, event: e } of entries) {
    if (e.type === 'plan') orch.plan = e
    else if (e.type === 'auth') orch.user = e
    else if (e.type === 'shield') orch.shield = e
    else if (e.type === 'answer') orch.answered = true
    else if (e.type === 'durability') orch.durability = e
    else if (e.type === 'checkpoint') orch.checkpoints++
    else if (e.type === 'a2a_request') {
      const call: AgentCall = { id, agent: e.agent, request: e, tools: [], decisions: [], state: [], progress: [], llm: [] }
      calls.push(call)
      open[e.agent] = call
    } else if (e.type === 'llm_call') {
      if (e.agent === 'orchestrator') orch.llm.push(e)
      else open[e.agent]?.llm.push(e)
    } else if ('agent' in e && e.agent && open[e.agent]) {
      const call = open[e.agent]
      if (e.type === 'agent_auth') call.auth = e
      else if (e.type === 'agent_result') call.result = e
      else if (e.type === 'error') call.error = e.message
      else if (e.type === 'a2a_event' && e.text) {
        const tool = e.text.match(/^Calling tool `([^`]+)`.*?( via MCP server \S+)?$/)
        if (tool) call.tools.push(tool[1] + (tool[2] ? ` →${tool[2].replace(' via MCP server', ' MCP')}` : ''))
        else if (DECISION.test(e.text)) call.decisions.push(e.text)
        else if (STATE.test(e.text)) call.state.push(e.text)
        else call.progress.push(e.text)
      }
    }
  }
  return { orch, calls }
}

function tokens(llm: LlmCallEvent[]): string {
  if (!llm.length) return 'none (deterministic tools only)'
  const sum = (k: 'prompt_tokens' | 'completion_tokens') => llm.reduce((n, c) => n + (c.usage?.[k] ?? 0), 0)
  const ms = llm.reduce((n, c) => n + c.duration_ms, 0)
  return `${llm.length} call${llm.length > 1 ? 's' : ''} · ${sum('prompt_tokens').toLocaleString()} tokens in → ` +
    `${sum('completion_tokens').toLocaleString()} out · ${(ms / 1000).toFixed(1)}s`
}

function Row({ label, hint, children }: { label: string; hint?: string; children: React.ReactNode }) {
  return (
    <>
      <dt className="text-slate-500" title={hint}>{label}{hint && <span className="ml-0.5 cursor-help text-slate-400">ⓘ</span>}</dt>
      <dd className="min-w-0 break-words text-slate-800">{children}</dd>
    </>
  )
}

function stateStyle(state?: string): string {
  if (!state) return 'bg-amber-100 text-amber-800'
  if (state === 'completed') return 'bg-emerald-100 text-emerald-800'
  if (state === 'failed' || state === 'rejected') return 'bg-red-100 text-red-800'
  return 'bg-slate-100 text-slate-700'
}

function CallCard({ call, n }: { call: AgentCall; n: number }) {
  const [showQ, setShowQ] = useState(false)
  const style = AGENT_STYLES[call.agent] ?? AGENT_STYLES.orchestrator
  const { request: r, auth, result } = call
  const state = result?.state ?? (call.error ? 'failed' : undefined)
  const q = r.question ?? ''
  return (
    <li className="rounded-lg border border-slate-200 bg-white shadow-sm">
      <div className="flex items-center gap-2 border-b border-slate-100 px-3 py-2">
        <span className="text-[10px] text-slate-400">#{n}</span>
        <span className={`rounded border px-1.5 py-px text-[10px] ${style.color}`}>{style.icon} {style.label}</span>
        <span className="truncate font-medium">{r.agent_name}</span>
        <span className={`ml-auto rounded-full px-2 py-px text-[10px] ${stateStyle(state)}`}>{state ?? 'running…'}</span>
        {result?.duration_ms !== undefined && <span className="tabular-nums text-[10px] text-slate-400">{(result.duration_ms / 1000).toFixed(1)}s</span>}
      </div>
      <dl className="grid grid-cols-[96px_1fr] gap-x-2 gap-y-1 px-3 py-2 text-[11px]">
        <Row label="Called as" hint="The signed-in user this call runs on behalf of (from the validated Entra token).">
          {r.as_user ? <>{r.as_user.name} <span className="text-slate-500">({r.as_user.roles.join(', ') || 'no role'})</span></> : '—'}
        </Row>
        <Row label="Endpoint" hint="The agent's JSON-RPC URL, taken from its Agent Card.">
          <span className="font-mono text-[10px]">POST {r.url ?? r.agent}</span>
          <div className="text-slate-500">JSON-RPC {r.method} · streamed (SSE)</div>
        </Row>
        <Row label="Credential" hint="How the caller proved identity to the agent.">
          {r.auth ?? '—'}
        </Row>
        <Row label="Agent check" hint="The agent validates the token itself; it does not trust the orchestrator.">
          {auth && !auth.authenticated ? <span className="text-amber-700">⚠ local development identity ({auth.name}): {auth.validated}</span>
            : auth ? <span className="text-emerald-700">✓ token valid for {auth.name} · checked {auth.validated}</span>
            : state ? <span className="text-red-700">✗ not validated</span> : 'pending…'}
        </Row>
        <Row label="Access policy" hint="What this role may see from this agent. Enforced in code (for EHR data: by the EHR MCP server), never by the LLM.">
          {auth?.policy ?? '—'}
        </Row>
        <Row label="Question" hint="The text part of the A2A message the orchestrator sent.">
          <span className={showQ ? '' : 'line-clamp-2'}>{q}</span>
          {q.length > 120 && (
            <button className="text-[10px] text-indigo-600 underline" onClick={() => setShowQ(!showQ)}>{showQ ? 'less' : 'more'}</button>
          )}
        </Row>
        <Row label="Context sent" hint="Structured context passed as an A2A data part (e.g. the patient found by the EHR agent).">
          {r.context_sent ?? <span className="text-slate-400">none</span>}
          {r.file_sent && <div>📎 {r.file_sent}</div>}
        </Row>
        <Row label="Tools used" hint="Tool calls the agent made (chosen by its LLM, or by rules in mock mode).">
          {call.tools.length ? call.tools.map((t, i) => (
            <code key={i} className="mr-1 inline-block rounded bg-slate-100 px-1 text-[10px]">{t}</code>
          )) : <span className="text-slate-400">none yet</span>}
        </Row>
        <Row label="State" hint="The agent's LangGraph run is checkpointed to its own store, per user and conversation.">
          {call.state.length ? <ul className="space-y-0.5">{call.state.map((d, i) => <li key={i}>{d}</li>)}</ul> : '—'}
        </Row>
        <Row label="Access decisions" hint="Where the access policy changed what the agent could return.">
          {call.decisions.length
            ? <ul className="space-y-0.5">{call.decisions.map((d, i) => <li key={i}>{d}</li>)}</ul>
            : <span className="text-slate-400">{state ? 'none: everything requested was allowed' : '—'}</span>}
        </Row>
        <Row label="LLM usage" hint="This agent's own model calls (open them in the Timeline tab for full prompts).">{tokens(call.llm)}</Row>
        <Row label="A2A task" hint="Task id the agent created; status updates and the artifact belong to it.">
          <span className="font-mono text-[10px]">{auth?.task_id || result?.task_id || '—'}</span>
        </Row>
        <Row label="Returned" hint="The artifact: a markdown text part, plus an optional structured data part.">
          {call.error ? <span className="text-red-700">{call.error}</span>
            : result ? <>markdown answer ({result.text.length.toLocaleString()} chars){result.data ? ' + structured data part' : ''}</>
              : '—'}
        </Row>
      </dl>
    </li>
  )
}

export function AgentCalls({ entries }: { entries: TraceEntry[] }) {
  const { orch, calls } = group(entries)
  if (!entries.length) return <p className="p-4 text-center text-xs text-slate-400">Send a message to see each agent call.</p>
  return (
    <div className="space-y-3 p-3 text-xs">
      <section className="rounded-lg border border-slate-200 bg-slate-50 px-3 py-2">
        <div className="font-medium">🧭 Orchestrator</div>
        <dl className="mt-1 grid grid-cols-[96px_1fr] gap-x-2 gap-y-1 text-[11px]">
          <Row label="Signed-in user" hint="Validated by the runtime before anything else runs.">
            {orch.user ? <>{orch.user.user.name} <span className="text-slate-500">({orch.user.user.roles.join(', ') || 'no role'})</span></> : '—'}
          </Row>
          <Row label="Prompt Shields" hint="Azure AI Content Safety scans the question for jailbreak attempts before any agent runs.">
            {!orch.shield ? '—' : orch.shield.attack ? <span className="text-red-700">✗ {orch.shield.detail}</span>
              : orch.shield.checked ? <span className="text-emerald-700">✓ {orch.shield.detail}</span>
              : <span className="text-amber-700">⚠ {orch.shield.detail}</span>}
          </Row>
          <Row label="Routing" hint="Which agents the orchestrator chose and why.">
            {orch.plan ? <>{orch.plan.agents.join(' → ')} <span className="text-slate-500">· {orch.plan.reason}</span></> : '—'}
          </Row>
          <Row label="Durable state" hint="LangGraph checkpoints: the conversation survives restarts, and an interrupted run resumes where it stopped.">
            {orch.durability
              ? <>{orch.durability.resumed ? '⏯️ ' : '💾 '}{orch.durability.detail}
                  {orch.checkpoints > 0 && <span className="text-slate-500"> · {orch.checkpoints} checkpoint{orch.checkpoints > 1 ? 's' : ''} saved this run</span>}</>
              : '—'}
          </Row>
          <Row label="LLM usage" hint="The orchestrator's own planning and synthesis calls.">{tokens(orch.llm)}</Row>
          <Row label="Agent calls">{calls.length} over A2A · {orch.answered ? 'final answer synthesized' : 'in progress…'}</Row>
        </dl>
      </section>
      <ol className="space-y-3">
        {calls.map((c, i) => <CallCard key={c.id} call={c} n={i + 1} />)}
      </ol>
    </div>
  )
}
