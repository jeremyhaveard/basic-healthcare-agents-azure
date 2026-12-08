import { useEffect, useRef, useState } from 'react'
import { AGENT_STYLES, api, type AgentInfo, type ChatEvent, type Health, type Me } from './api'
import { initAuth, login, logout } from './auth'
import { AgentPanel } from './components/AgentPanel'
import { Chat, type ChatMessage } from './components/Chat'
import { TracePanel, type TraceEntry } from './components/TracePanel'

let nextId = 1

/** The conversation id is remembered per signed-in user, so a reload (or a restart of the backend, which
 *  scales to zero) picks the conversation up again from the orchestrator's LangGraph checkpoints. */
const conversationKey = (oid: string) => `conversation:${oid}`
function storedConversation(oid: string): string {
  let id = localStorage.getItem(conversationKey(oid))
  if (!id) {
    id = crypto.randomUUID()
    localStorage.setItem(conversationKey(oid), id)
  }
  return id
}

export default function App() {
  // undefined = still checking, null = signed out
  const [me, setMe] = useState<Me | null | undefined>(undefined)
  const [health, setHealth] = useState<Health | null>(null)
  const [agents, setAgents] = useState<AgentInfo[]>([])
  const [agentError, setAgentError] = useState<string>()
  const [target, setTarget] = useState('auto')
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [trace, setTrace] = useState<TraceEntry[]>([])
  const [draft, setDraft] = useState('')
  const [busy, setBusy] = useState(false)
  const [conversationId, setConversationId] = useState<string>()
  const abortRef = useRef<AbortController | null>(null)

  useEffect(() => {
    api.health().then(setHealth).catch(() => setHealth(null))
    initAuth()
      .then(({ enabled, account }) => (enabled && !account ? null : api.me()))
      .then((user) => {
        setMe(user)
        if (user) {
          api.agents().then(setAgents).catch((e) => setAgentError(`Could not load agents: ${e.message}`))
          const id = storedConversation(user.oid)
          setConversationId(id)
          api.conversation(id).then((saved) => {
            const restored: ChatMessage[] = saved.turns.map((t) => ({ id: nextId++, role: t.role, text: t.text, restored: true }))
            if (saved.interrupted) {
              restored.push({ id: nextId++, role: 'user', text: saved.interrupted.question, target: saved.interrupted.target, restored: true })
              restored.push({ id: nextId++, role: 'assistant', text: '', restored: true, resume: saved.interrupted })
            }
            setMessages(restored)
          }).catch((e) => console.warn('could not restore conversation', e))
        }
      })
      .catch((e) => {
        console.error('sign-in failed', e)
        setMe(null)
      })
  }, [])

  function patchAssistant(id: number, fn: (m: ChatMessage) => ChatMessage) {
    setMessages((ms) => ms.map((m) => (m.id === id ? fn(m) : m)))
  }

  function newChat() {
    if (!me) return
    const id = crypto.randomUUID()
    localStorage.setItem(conversationKey(me.oid), id)
    setConversationId(id)
    setMessages([])
    setTrace([])
  }

  async function send(text: string, protocolDocId?: string, targetOverride?: string) {
    const target_ = targetOverride ?? target
    setMessages((ms) => ms.filter((m) => !m.resume)) // a resumed or new question replaces the resume prompt
    const userMsg: ChatMessage = { id: nextId++, role: 'user', text, target: target_ }
    const reply: ChatMessage = { id: nextId++, role: 'assistant', text: '', pending: true, status: ['Discovering agents…'] }
    setMessages((ms) => [...ms, userMsg, reply])
    setTrace([])
    setDraft('')
    setBusy(true)
    const ctrl = new AbortController()
    abortRef.current = ctrl

    const onEvent = (e: ChatEvent) => {
      setTrace((t) => [...t, { id: nextId++, at: Date.now(), event: e }])
      const label = (slug: string) => `${AGENT_STYLES[slug]?.icon ?? ''} ${AGENT_STYLES[slug]?.label ?? slug}`
      switch (e.type) {
        case 'plan':
          patchAssistant(reply.id, (m) => ({ ...m, status: [...(m.status ?? []), `Routing to ${e.agents.map(label).join(', ')}`] }))
          break
        case 'a2a_event':
          if (e.text && e.kind === 'status_update')
            patchAssistant(reply.id, (m) => ({ ...m, status: [...(m.status ?? []), `${label(e.agent)}: ${e.text}`] }))
          break
        case 'agent_result':
          patchAssistant(reply.id, (m) => ({ ...m, status: [...(m.status ?? []), `${label(e.agent)} finished (${e.state})`] }))
          break
        case 'answer':
          patchAssistant(reply.id, (m) => ({ ...m, text: e.text }))
          break
        case 'error':
          patchAssistant(reply.id, (m) => ({ ...m, error: e.message }))
          break
      }
    }

    try {
      await api.chat({ message: text, target: target_, protocol_doc_id: protocolDocId, conversation_id: conversationId }, onEvent, ctrl.signal)
    } catch (err) {
      if (!ctrl.signal.aborted) patchAssistant(reply.id, (m) => ({ ...m, error: String(err) }))
    } finally {
      patchAssistant(reply.id, (m) => ({ ...m, pending: false, text: m.text || (ctrl.signal.aborted ? '_Stopped._' : m.text) }))
      setBusy(false)
    }
  }

  return (
    <div className="flex h-screen flex-col overflow-hidden">
      <header className="flex items-center gap-4 border-b border-slate-200 bg-white px-5 py-3">
        <div>
          <h1 className="text-base font-semibold">Healthcare A2A Agent Demo</h1>
          <p className="text-xs text-slate-500">Orchestrator + 3 specialist agents on Azure Container Apps</p>
        </div>
        {health && (
          <span className={`rounded-full px-2 py-0.5 text-[11px] ${health.llm_provider === 'mock' ? 'bg-amber-100 text-amber-800' : 'bg-emerald-100 text-emerald-800'}`}
            title={health.llm_provider === 'mock' ? 'No LLM configured: agents use deterministic keyword routing' : 'Agents use Azure OpenAI'}>
            LLM: {health.llm_provider === 'mock' ? 'mock (rules)' : 'Azure OpenAI'}
          </span>
        )}
        <div className="ml-auto flex items-center gap-3 text-sm">
          {me && (
            <button onClick={newChat} disabled={busy}
              title="Start a new conversation. Conversations are saved (LangGraph checkpoints) and come back after a reload."
              className="rounded-md border border-slate-300 px-3 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-40">
              New chat
            </button>
          )}
          {me && <span className="text-slate-600" title={me.username}>👤 {me.name}</span>}
          {me && (
            <span className="rounded-full bg-indigo-50 px-2 py-0.5 text-[11px] text-indigo-700"
              title="Entra ID app role from your access token; it decides what the EHR agent may show you">
              {me.roles.length ? me.roles.join(', ') : 'no role'}
            </span>
          )}
          {me?.authenticated && (
            <button onClick={() => logout()} className="rounded-md border border-slate-300 px-3 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50">
              Log off
            </button>
          )}
          {me === null && (
            <button onClick={() => login()} className="rounded-md bg-indigo-600 px-3 py-1 text-xs font-medium text-white hover:bg-indigo-700">
              Log in
            </button>
          )}
        </div>
      </header>
      <div role="note" className="bg-amber-50 px-5 py-1.5 text-center text-xs text-amber-900">
        Demo only — all patient records are <strong>synthetic</strong> (Synthea). Nothing here is medical advice.
      </div>
      {me === undefined && <div className="flex flex-1 items-center justify-center text-sm text-slate-400">Loading…</div>}
      {me === null && <SignedOut />}
      {me && (
        <div className="grid min-h-0 flex-1 grid-cols-[300px_minmax(0,1fr)_380px] grid-rows-[minmax(0,1fr)] overflow-hidden">
          <AgentPanel agents={agents} target={target} onTarget={setTarget} onExample={setDraft} error={agentError} />
          <Chat messages={messages} busy={busy} draft={draft} onDraft={setDraft} onSend={send} onStop={() => abortRef.current?.abort()}
            onResume={(r) => send(r.question, undefined, r.target)} />
          <TracePanel entries={trace} me={me} onClear={() => setTrace([])} />
        </div>
      )}
    </div>
  )
}

function SignedOut() {
  return (
    <main className="flex flex-1 items-center justify-center bg-slate-50 p-6">
      <div className="w-full max-w-md rounded-xl border border-slate-200 bg-white p-8 text-center shadow-sm">
        <h2 className="text-lg font-semibold">Sign in to continue</h2>
        <p className="mt-2 text-sm text-slate-600">
          This demo uses your organization&apos;s Microsoft Entra ID account. Only users assigned to the app can sign in.
        </p>
        <button onClick={() => login()}
          className="mt-6 inline-flex items-center justify-center gap-2 rounded-md bg-indigo-600 px-4 py-2 text-sm font-medium text-white hover:bg-indigo-700">
          Sign in with Microsoft
        </button>
        <p className="mt-4 text-xs text-slate-500">
          Clinicians see patients on their care-team panel. Researchers see de-identified statistics only.
        </p>
      </div>
    </main>
  )
}
