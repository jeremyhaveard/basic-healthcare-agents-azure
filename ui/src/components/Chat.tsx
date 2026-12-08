import { useEffect, useRef, useState } from 'react'
import Markdown, { defaultUrlTransform } from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { AGENT_STYLES, api } from '../api'

/** Defence in depth for model output (the server already sanitizes it): no images, no raw HTML,
 *  and links only to the public data sources the agents use. Blocks markdown-image / link exfiltration. */
const SAFE_LINK_HOSTS = new Set(['clinicaltrials.gov', 'www.clinicaltrials.gov', 'data.cdc.gov', 'www.cdc.gov',
  'cdc.gov', 'api.census.gov', 'www.census.gov', 'censusreporter.org', 'synthea.mitre.org'])

function safeUrl(url: string): string {
  try {
    const u = new URL(defaultUrlTransform(url))
    return u.protocol === 'https:' && SAFE_LINK_HOSTS.has(u.hostname) ? u.toString() : ''
  } catch {
    return ''
  }
}

export interface ChatMessage {
  id: number
  role: 'user' | 'assistant'
  text: string
  target?: string
  status?: string[] // live progress lines while running
  pending?: boolean
  error?: string
  restored?: boolean // loaded from the saved conversation
  resume?: { question: string; target: string; next: string[] } // a run that was interrupted
}

interface Props {
  messages: ChatMessage[]
  busy: boolean
  draft: string
  onDraft: (s: string) => void
  onSend: (text: string, protocolDocId?: string) => void
  onStop: () => void
  onResume: (r: { question: string; target: string }) => void
}

export function Chat({ messages, busy, draft, onDraft, onSend, onStop, onResume }: Props) {
  const [protocol, setProtocol] = useState<{ doc_id: string; filename: string; pages: number } | null>(null)
  const [uploading, setUploading] = useState(false)
  const [uploadError, setUploadError] = useState<string | null>(null)
  const scrollRef = useRef<HTMLDivElement>(null)
  const fileRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    // Scroll only the message list, never the page.
    const list = scrollRef.current
    if (list) list.scrollTo({ top: list.scrollHeight, behavior: 'smooth' })
  }, [messages])

  async function upload(file: File) {
    setUploading(true)
    setUploadError(null)
    try {
      setProtocol(await api.uploadProtocol(file))
      if (!draft) onDraft('Summarize the uploaded protocol: objectives, design, endpoints and eligibility criteria.')
    } catch (e) {
      setUploadError(e instanceof Error ? e.message : String(e))
    } finally {
      setUploading(false)
      if (fileRef.current) fileRef.current.value = ''
    }
  }

  function submit(e: React.FormEvent) {
    e.preventDefault()
    const text = draft.trim()
    if (!text || busy) return
    onSend(text, protocol?.doc_id)
  }

  return (
    <main className="flex h-full min-w-0 flex-col">
      <div ref={scrollRef} className="flex-1 overflow-y-auto px-6 py-4">
        {messages.length === 0 && (
          <div className="mx-auto mt-16 max-w-lg text-center text-slate-500">
            <p className="text-lg font-medium text-slate-700">Ask the healthcare agents</p>
            <p className="mt-2 text-sm">
              The orchestrator discovers three specialist agents through their A2A Agent Cards and calls them
              over JSON-RPC. Pick a scenario on the left or type a question.
            </p>
          </div>
        )}
        {messages.some((m) => m.restored) && (
          <p className="mx-auto mb-3 max-w-4xl text-center text-[11px] text-slate-400">
            💾 Restored from your saved conversation (LangGraph checkpoints)
          </p>
        )}
        <ul className="mx-auto flex max-w-4xl flex-col gap-4">
          {messages.map((m) => (
            <li key={m.id} className={m.role === 'user' ? 'self-end max-w-[80%]' : 'w-full'}>
              {m.role === 'user' ? (
                <div className="rounded-2xl rounded-br-sm bg-indigo-600 px-4 py-2 text-sm text-white">
                  {m.target && m.target !== 'auto' && (
                    <span className="mb-1 block text-[11px] opacity-80">→ {AGENT_STYLES[m.target]?.label}</span>
                  )}
                  {m.text}
                </div>
              ) : (
                <div className="rounded-2xl rounded-bl-sm border border-slate-200 bg-white px-5 py-4 shadow-sm">
                  {m.pending && (
                    <div className="mb-2 flex flex-col gap-1 text-xs text-slate-500" aria-live="polite">
                      {(m.status ?? ['Thinking…']).slice(-6).map((s, i) => (
                        <span key={i} className="flex items-center gap-2">
                          <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-indigo-400" />{s}
                        </span>
                      ))}
                    </div>
                  )}
                  {m.resume && (
                    <div className="flex items-center gap-3 text-sm text-slate-700">
                      <span>⏯️ This question was interrupted before it finished (stopped before: {m.resume.next.join(', ')}).</span>
                      <button type="button" disabled={busy} onClick={() => onResume(m.resume!)}
                        className="rounded-md bg-indigo-600 px-3 py-1 text-xs font-medium text-white hover:bg-indigo-700 disabled:opacity-40">
                        Resume
                      </button>
                    </div>
                  )}
                  {m.error && <p className="text-sm text-red-700">⚠️ {m.error}</p>}
                  {m.text && (
                    <div className="prose prose-sm max-w-none prose-table:text-xs prose-th:bg-slate-50 prose-td:py-1 prose-a:text-indigo-600">
                      <Markdown remarkPlugins={[remarkGfm]} skipHtml disallowedElements={['img']}
                        urlTransform={safeUrl}
                        components={{ a: (props) => props.href
                          ? <a {...props} target="_blank" rel="noreferrer noopener" />
                          : <span>{props.children}</span> }}>
                        {m.text}
                      </Markdown>
                    </div>
                  )}
                </div>
              )}
            </li>
          ))}
        </ul>
      </div>

      <form onSubmit={submit} className="border-t border-slate-200 bg-white px-6 py-3">
        <div className="mx-auto max-w-4xl">
          {(protocol || uploadError) && (
            <div className="mb-2 flex items-center gap-2 text-xs">
              {protocol && (
                <span className="rounded-full bg-violet-50 px-2 py-1 text-violet-800">
                  📄 {protocol.filename} ({protocol.pages} pages) attached for the trial agent
                  <button type="button" className="ml-2 underline" onClick={() => setProtocol(null)}>remove</button>
                </span>
              )}
              {uploadError && <span className="text-red-700">Upload failed: {uploadError}</span>}
            </div>
          )}
          <div className="flex items-end gap-2">
            <input ref={fileRef} type="file" accept="application/pdf" className="hidden"
              onChange={(e) => e.target.files?.[0] && upload(e.target.files[0])} />
            <button type="button" onClick={() => fileRef.current?.click()} disabled={uploading}
              className="rounded-lg border border-slate-300 px-3 py-2 text-sm hover:bg-slate-50 disabled:opacity-50"
              title="Upload a trial protocol PDF">
              {uploading ? 'Uploading…' : '📎 Protocol'}
            </button>
            <label htmlFor="chat-input" className="sr-only">Message</label>
            <textarea id="chat-input" rows={2} value={draft} onChange={(e) => onDraft(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter' && !e.shiftKey) submit(e) }}
              placeholder="Ask about a patient, trials, or a county…"
              className="flex-1 resize-none rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-indigo-400 focus:outline-none focus:ring-1 focus:ring-indigo-300" />
            {busy ? (
              <button type="button" onClick={onStop}
                className="rounded-lg bg-slate-200 px-4 py-2 text-sm font-medium hover:bg-slate-300">Stop</button>
            ) : (
              <button type="submit" disabled={!draft.trim()}
                className="rounded-lg bg-indigo-600 px-4 py-2 text-sm font-medium text-white hover:bg-indigo-700 disabled:opacity-40">
                Send
              </button>
            )}
          </div>
        </div>
      </form>
    </main>
  )
}
