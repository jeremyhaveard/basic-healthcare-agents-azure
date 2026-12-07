import { useState } from 'react'
import { AGENT_STYLES, type AgentInfo } from '../api'

interface Props {
  agents: AgentInfo[]
  target: string
  onTarget: (t: string) => void
  onExample: (text: string) => void
  error?: string
}

const SCENARIOS = [
  'Summarize patient Ashton Crist, find clinical trials she might qualify for, and compare diabetes prevalence in her county to the state',
  'What did Lani Schaefer’s care cost over the last 5 years, and what claims were filed?',
  'Find recruiting type 2 diabetes trials in Massachusetts',
  'What social needs (uninsured, food insecurity, transportation) are most common in Hampden County, MA?',
]

export function AgentPanel({ agents, target, onTarget, onExample, error }: Props) {
  const [openCard, setOpenCard] = useState<string | null>(null)

  return (
    <aside className="flex h-full flex-col gap-5 overflow-y-auto border-r border-slate-200 bg-white p-4">
      <section>
        <h2 className="mb-2 text-xs font-semibold uppercase tracking-wide text-slate-500">Send to</h2>
        <div className="flex flex-col gap-1" role="radiogroup" aria-label="Message target">
          <TargetButton active={target === 'auto'} onClick={() => onTarget('auto')} icon="🧭"
            label="Auto (orchestrator)" hint="Routes to one or more agents over A2A" />
          {agents.map((a) => (
            <TargetButton key={a.slug} active={target === a.slug} onClick={() => onTarget(a.slug)}
              icon={AGENT_STYLES[a.slug]?.icon ?? '🤖'} label={a.card.name} hint="Direct A2A call" />
          ))}
        </div>
      </section>

      <section>
        <h2 className="mb-2 text-xs font-semibold uppercase tracking-wide text-slate-500">
          Agent directory <span className="font-normal normal-case">(from Agent Cards)</span>
        </h2>
        {error && <p className="rounded bg-red-50 p-2 text-sm text-red-700">{error}</p>}
        <ul className="flex flex-col gap-2">
          {agents.map((a) => {
            const style = AGENT_STYLES[a.slug]
            const open = openCard === a.slug
            return (
              <li key={a.slug} className={`rounded-lg border p-3 text-sm ${style?.color}`}>
                <div className="font-medium">{style?.icon} {a.card.name}</div>
                <p className="mt-1 text-xs opacity-80">{a.card.description}</p>
                <ul className="mt-2 flex flex-wrap gap-1">
                  {a.card.skills.map((s) => (
                    <li key={s.id} title={s.description}
                      className="rounded-full border border-current/20 bg-white/70 px-2 py-0.5 text-[11px]">
                      {s.name}
                    </li>
                  ))}
                </ul>
                <button className="mt-2 text-xs underline" onClick={() => setOpenCard(open ? null : a.slug)}
                  aria-expanded={open}>
                  {open ? 'Hide' : 'View'} Agent Card JSON
                </button>
                {open && (
                  <pre className="mt-2 max-h-64 overflow-auto rounded bg-slate-900 p-2 text-[10px] text-slate-100">
                    {JSON.stringify(a.card, null, 2)}
                  </pre>
                )}
              </li>
            )
          })}
        </ul>
      </section>

      <section>
        <h2 className="mb-2 text-xs font-semibold uppercase tracking-wide text-slate-500">Try a scenario</h2>
        <ul className="flex flex-col gap-1">
          {SCENARIOS.map((s) => (
            <li key={s}>
              <button onClick={() => onExample(s)}
                className="w-full rounded-md border border-slate-200 px-2 py-1.5 text-left text-xs text-slate-700 hover:bg-slate-50">
                {s}
              </button>
            </li>
          ))}
        </ul>
      </section>
    </aside>
  )
}

function TargetButton(p: { active: boolean; onClick: () => void; icon: string; label: string; hint: string }) {
  return (
    <button role="radio" aria-checked={p.active} onClick={p.onClick}
      className={`flex items-start gap-2 rounded-md border px-2 py-1.5 text-left text-sm ${
        p.active ? 'border-indigo-400 bg-indigo-50 ring-1 ring-indigo-300' : 'border-transparent hover:bg-slate-50'}`}>
      <span aria-hidden>{p.icon}</span>
      <span>
        <span className="block font-medium">{p.label}</span>
        <span className="block text-xs text-slate-500">{p.hint}</span>
      </span>
    </button>
  )
}
