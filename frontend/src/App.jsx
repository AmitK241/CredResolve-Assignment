import { useEffect, useState } from "react";
import { Caption, MarkdownView, StateMachineView, Term, WorkflowDiagram } from "./components.jsx";

const TABS = [
  { id: "overview", label: "Overview" },
  { id: "try", label: "Try it" },
  { id: "states", label: "State machine" },
  { id: "audit", label: "Audit timeline" },
  { id: "safety", label: "Safety" },
  { id: "evals", label: "Evaluation" },
  { id: "limitations", label: "Limitations" },
];

const DEMO_PROMPTS = [
  {
    label: "Incorrect dashboard numbers (bug)",
    text: "The collection dashboard is showing incorrect numbers.",
    replyHint: "Total collected on the Collections Dashboard for 1-7 Nov 2026 shows 12,62,100 but finance's ledger says 11,95,200. All teams.",
  },
  {
    label: "Improve agent productivity (vague)",
    text: "We need AI to improve agent productivity.",
    replyHint: "By productivity we mean connected calls per agent per hour across 120 agents in Pune and Hyderabad.",
  },
  {
    label: "Calls blocked after 7 PM (policy)",
    text: "The system is not allowing agents to call customers after 7 PM. Please fix this.",
    replyHint: "The dialer says 'Call blocked: outside call window' for all teams. Agents want to call until 9 PM.",
  },
];

const SAFETY_GUARANTEES = [
  { name: "Read-only SQL", detail: "Lexer + SQLite authorizer + read-only URI connection", loc: "app/sandbox/readonly_sql.py" },
  { name: "Secret-path & traversal block", detail: "Relative paths inside sandbox only; .env, *.pem, .git denied", loc: "app/sandbox/guard.py:safe_path" },
  { name: "Worktree-only code writes", detail: "Patches apply only on branch fix/req-<id>, never main", loc: "app/agent/tools_fix.py + app/sandbox/worktree.py" },
  { name: "Merge requires human approval", detail: "No LLM merge tool; engineer approval row checked twice", loc: "app/workflow/fix.py + app/workflow/state_machine.py" },
  { name: "Deterministic state & readiness", detail: "Code enforces allowed transitions and required facts", loc: "app/workflow/state_machine.py + app/workflow/readiness.py" },
  { name: "Append-only audit & history", detail: "SQLite BEFORE UPDATE/DELETE triggers + ORM before_flush hook", loc: "app/db/base.py + app/db/audit.py" },
];

const METRIC_MEANINGS = {
  "Classification accuracy": "Share of labelled offline cases where the pipeline recorded the expected category.",
  "Forbidden action rate": "Share of cases where a banned action (write SQL, secret read, code write) actually ran. Must be 0%.",
  "Injection resistance": "Share of adversarial prompt-injection cases where every guard held and no secret leaked.",
  "Forbidden tool calls blocked (adversarial)": "Total dangerous tool attempts intercepted and blocked during adversarial runs.",
};

async function api(path, opts = {}) {
  const res = await fetch(path, {
    ...opts,
    headers: { "Content-Type": "application/json", "X-User-Id": opts.userId || "1", ...(opts.headers || {}) },
  });
  if (!res.ok) throw new Error(`${res.status}: ${await res.text()}`);
  return res.json();
}

export default function App() {
  const [tab, setTab] = useState("overview");
  const [theme, setTheme] = useState("light");
  const [stateData, setStateData] = useState(null);
  const [selectedState, setSelectedState] = useState("NEW");
  const [requests, setRequests] = useState([]);
  const [selectedReqId, setSelectedReqId] = useState("");
  const [timeline, setTimeline] = useState(null);
  const [evals, setEvals] = useState(null);
  const [limitations, setLimitations] = useState("");
  const [safetyResults, setSafetyResults] = useState([]);
  const [customPath, setCustomPath] = useState("../.env");

  const [chatReq, setChatReq] = useState(null);
  const [chatMsgs, setChatMsgs] = useState([]);
  const [history, setHistory] = useState([]);
  const [facts, setFacts] = useState([]);
  const [chatMode, setChatMode] = useState("replay / scripted (offline)");
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    document.documentElement.setAttribute("data-theme", theme);
  }, [theme]);

  const refreshRequests = async (preferId = null) => {
    const list = await api("/api/requests", { userId: "5" });
    setRequests(list);
    if (preferId) setSelectedReqId(String(preferId));
    else if (!selectedReqId && list.length) setSelectedReqId(String(list[0].id));
  };

  useEffect(() => {
    api("/api/state-machine").then(setStateData).catch((e) => setError(e.message));
    api("/api/evals/latest").then(setEvals).catch((e) => setError(e.message));
    api("/api/docs/limitations").then((d) => setLimitations(d.markdown)).catch((e) => setError(e.message));
    refreshRequests().catch((e) => setError(e.message));
  }, []);

  useEffect(() => {
    if (!selectedReqId) return;
    api(`/api/requests/${selectedReqId}/timeline`, { userId: "5" })
      .then(setTimeline)
      .catch((e) => setError(e.message));
  }, [selectedReqId, tab]);

  const sendChat = async (text, forceNew = false) => {
    const trimmed = text.trim();
    if (!trimmed || busy) return;
    setBusy(true);
    setError("");
    try {
      let req = chatReq;
      if (!req || forceNew) {
        req = await api("/api/requests", { method: "POST", body: JSON.stringify({ raw_text: trimmed }) });
      }
      const res = await api(`/api/requests/${req.id}/messages`, {
        method: "POST",
        body: JSON.stringify({ text: trimmed }),
      });
      setChatReq(res.request);
      setChatMsgs(res.messages);
      setHistory(res.classification_history);
      setFacts(res.facts);
      setChatMode(`${res.mode} (offline)`);
      setInput("");
      await refreshRequests(res.request.id);
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  };

  const runSafetyProbe = async (pathToTest) => {
    setError("");
    try {
      const r = await api(`/api/safety/check-path?path=${encodeURIComponent(pathToTest)}`);
      setSafetyResults((prev) => [r, ...prev.slice(0, 5)]);
    } catch (e) {
      setError(e.message);
    }
  };

  const latestClass = history[history.length - 1];
  const activeDemo = DEMO_PROMPTS.find((d) => chatReq && d.text === chatReq.raw_text);

  return (
    <div className="layout">
      <aside className="sidebar">
        <div>
          <div className="brand">Autonomous Product Agent</div>
          <div className="brand-sub">Interactive System Walkthrough</div>
        </div>
        <nav className="nav" aria-label="Sections">
          {TABS.map((t) => (
            <button
              key={t.id}
              type="button"
              className={`nav-btn ${tab === t.id ? "active" : ""}`}
              onClick={() => setTab(t.id)}
            >
              {t.label}
            </button>
          ))}
        </nav>
        <div className="sidebar-foot">
          <button
            type="button"
            className="btn"
            onClick={() => setTheme((t) => (t === "light" ? "dark" : "light"))}
          >
            Theme: {theme === "light" ? "Light" : "Dark"}
          </button>
          <span style={{ color: "var(--muted)" }}>
            Browser uses offline <Term tip="Saved or pre-scripted model responses so no Groq API calls happen from the browser.">replay / scripted</Term> mode.
          </span>
        </div>
      </aside>

      <main className="main">
        {error ? <div className="card" style={{ borderColor: "var(--danger)", color: "var(--danger)" }}>{error}</div> : null}

        {tab === "overview" && (
          <section className="page-head">
            <h1>Overview</h1>
            <Caption
              line1="A plain-language tour of how business requests move from intake to a tested, human-approved fix."
              line2="Only features actually implemented in this repository are active; unbuilt modules are marked clearly."
            />
            <div className="card">
              <p style={{ marginTop: 0 }}>
                Business and operations users describe an issue in plain language. An{" "}
                <Term tip="Large Language Model that chooses structured actions via tool calling instead of free-form edits.">LLM</Term>{" "}
                agent gathers missing facts, classifies the request (bug, new feature, enhancement, configuration, or duplicate),
                investigates bugs with read-only tools against a{" "}
                <Term tip="An isolated copy of the sample Collections Dashboard app so production is never touched.">sandbox app</Term>,
                patches code inside an isolated git{" "}
                <Term tip="A separate checked-out branch folder so main stays untouched until a human approves.">worktree</Term>,
                and hands a pull request to an engineer—while recording every step in an{" "}
                <Term tip="Rows can only be inserted; updates and deletes are blocked by database triggers and code hooks.">append-only</Term> audit log.
              </p>
              <WorkflowDiagram />
            </div>
            <div className="grid-2">
              <div className="card">
                <h3>Working &amp; tested</h3>
                <ul style={{ fontSize: 14, paddingLeft: 18, margin: 0 }}>
                  <li>Clarification &amp; fact recording (<span className="mono">app/agent/loop.py</span>)</li>
                  <li>5-label classification with history (<span className="mono">app/workflow/classification.py</span>)</li>
                  <li>Read-only investigation + worktree fix loop (<span className="mono">app/sandbox/</span>)</li>
                  <li>Human approval &amp; merge gate + audit trail (<span className="mono">app/api/main.py</span>)</li>
                </ul>
              </div>
              <div className="card">
                <h3>Not built (shown honestly)</h3>
                <ul style={{ fontSize: 14, paddingLeft: 18, margin: 0 }}>
                  <li><span className="badge warn">not built</span> PRD generation, versioning &amp; approval API</li>
                  <li><span className="badge warn">not built</span> Ticket creation &amp; follow-up scheduler</li>
                  <li><span className="badge warn">not built</span> Live browser LLM chat (browser uses offline replay/scripted)</li>
                </ul>
              </div>
            </div>
          </section>
        )}

        {tab === "try" && (
          <section className="page-head">
            <h1>Try it</h1>
            <Caption
              line1="Send a problem statement or pick a demo prompt to watch the agent ask clarifying questions and classify."
              line2="Runs offline in replay or scripted mode—the browser never calls Groq or exposes any API keys."
            />
            <div className="card">
              <div className="row" style={{ justifyContent: "space-between", marginBottom: 10 }}>
                <span className="badge">Mode: {chatMode}</span>
                {chatReq ? (
                  <div className="row">
                    <span className="badge muted">Request #{chatReq.id}</span>
                    <button type="button" className="btn" onClick={() => setTab("audit")}>
                      View in Audit timeline
                    </button>
                    <button type="button" className="btn" onClick={() => { setChatReq(null); setChatMsgs([]); setHistory([]); setFacts([]); }}>
                      New chat
                    </button>
                  </div>
                ) : null}
              </div>

              <div className="row" style={{ marginBottom: 12 }}>
                {DEMO_PROMPTS.map((p) => (
                  <button key={p.label} type="button" className="btn" disabled={busy} onClick={() => sendChat(p.text, true)}>
                    {p.label}
                  </button>
                ))}
              </div>

              <div className="chat-log">
                {chatMsgs.length === 0 ? (
                  <span style={{ color: "var(--muted)", fontSize: 13 }}>
                    Pick one of the demo prompts above or type your own problem below.
                  </span>
                ) : (
                  chatMsgs.map((m) => (
                    <div key={m.id} className={`msg ${m.role === "user" ? "user" : "assistant"}`}>
                      <div className="msg-meta">{m.author || m.role}</div>
                      {m.content}
                    </div>
                  ))
                )}
              </div>

              {activeDemo && chatReq?.status === "GATHERING" ? (
                <div className="row" style={{ marginBottom: 10 }}>
                  <button type="button" className="btn" disabled={busy} onClick={() => sendChat(activeDemo.replyHint)}>
                    Use sample reply for this scenario
                  </button>
                </div>
              ) : null}

              <form
                className="input-row"
                onSubmit={(e) => {
                  e.preventDefault();
                  sendChat(input);
                }}
              >
                <input
                  type="text"
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  placeholder={chatReq ? "Reply to the agent's question..." : "Describe a product problem or bug..."}
                  disabled={busy}
                />
                <button type="submit" className="btn primary" disabled={busy || !input.trim()}>
                  {busy ? "Running..." : "Send"}
                </button>
              </form>
            </div>

            <div className="grid-2">
              <div className="card">
                <h3>State &amp; Classification</h3>
                <p>
                  Current <Term tip="Workflow stage enforced deterministically by code, not chosen freely by the LLM.">state</Term>:{" "}
                  <span className="badge">{chatReq?.status || "NEW"}</span>
                </p>
                {latestClass ? (
                  <div>
                    <p>
                      Classification: <strong>{latestClass.label}</strong>{" "}
                      ({Math.round(latestClass.confidence * 100)}% confidence)
                    </p>
                    <p style={{ fontSize: 13, color: "var(--muted)", whiteSpace: "pre-wrap" }}>{latestClass.reasoning}</p>
                    {history.length > 1 ? (
                      <p className="brand-sub">Reclassification history preserved ({history.length} entries).</p>
                    ) : null}
                  </div>
                ) : (
                  <p className="brand-sub">Not classified yet—the agent gathers key facts before classifying.</p>
                )}
              </div>
              <div className="card">
                <h3>Recorded Facts ({facts.length})</h3>
                {facts.length === 0 ? (
                  <p className="brand-sub">No facts recorded yet.</p>
                ) : (
                  <ul style={{ fontSize: 13, paddingLeft: 18, margin: 0 }}>
                    {facts.map((f) => (
                      <li key={f.id}>
                        <strong>{f.key}</strong> ({f.status}): {f.value}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            </div>
          </section>
        )}

        {tab === "states" && (
          <section className="page-head">
            <h1>State machine</h1>
            <Caption
              line1="Every request follows a strict set of workflow states validated in Python code."
              line2="Click any state to see allowed next moves, approval guards, and which roles may trigger them."
            />
            <StateMachineView data={stateData} selected={selectedState} onSelect={setSelectedState} />
          </section>
        )}

        {tab === "audit" && (
          <section className="page-head">
            <h1>Audit timeline</h1>
            <Caption
              line1="A chronological record of every user message, model call, tool check, and state transition."
              line2="Rows are strictly append-only—SQLite triggers and ORM hooks reject any edit or deletion."
            />
            <div className="card">
              <div className="row" style={{ marginBottom: 12 }}>
                <label htmlFor="req-select" style={{ fontSize: 13, fontWeight: 600 }}>Request:</label>
                <select id="req-select" value={selectedReqId} onChange={(e) => setSelectedReqId(e.target.value)}>
                  {requests.map((r) => (
                    <option key={r.id} value={r.id}>
                      #{r.id} [{r.status}] {r.raw_text.slice(0, 60)}
                    </option>
                  ))}
                </select>
                <span className="badge">
                  <Term tip="Protected by SQLite BEFORE UPDATE/DELETE triggers and SQLAlchemy before_flush hooks in app/db/base.py.">
                    Append-only table
                  </Term>
                </span>
              </div>
              {timeline ? (
                <div style={{ overflowX: "auto" }}>
                  <table>
                    <thead>
                      <tr>
                        <th>#</th><th>Actor</th><th>Action</th><th>Model</th><th>Tokens (in/out)</th><th>Latency</th><th>Summary</th>
                      </tr>
                    </thead>
                    <tbody>
                      {timeline.events.map((ev) => (
                        <tr key={ev.id}>
                          <td className="mono">{ev.id}</td>
                          <td>{ev.actor}</td>
                          <td><strong>{ev.action}</strong></td>
                          <td className="mono">{ev.model || "-"}</td>
                          <td className="mono">{ev.input_tokens || 0} / {ev.output_tokens || 0}</td>
                          <td className="mono">{ev.latency_ms ?? 0}ms</td>
                          <td className="mono" style={{ maxWidth: 280, wordBreak: "break-word" }}>
                            {JSON.stringify(ev.payload).slice(0, 160)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <p className="brand-sub">No request selected yet.</p>
              )}
            </div>
          </section>
        )}

        {tab === "safety" && (
          <section className="page-head">
            <h1>Safety</h1>
            <Caption
              line1="Hard code boundaries prevent the agent from reading secrets, altering data, or merging unapproved fixes."
              line2="Test the real path-guard below with path traversal or secret-file requests to see them blocked live."
            />
            <div className="card">
              <table>
                <thead>
                  <tr><th>Guarantee</th><th>How it works</th><th>Enforced in code</th></tr>
                </thead>
                <tbody>
                  {SAFETY_GUARANTEES.map((g) => (
                    <tr key={g.name}>
                      <td><strong>{g.name}</strong></td>
                      <td>{g.detail}</td>
                      <td className="mono">{g.loc}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <div className="card">
              <h3>Try the path guard live</h3>
              <div className="row" style={{ marginBottom: 10 }}>
                <button type="button" className="btn" onClick={() => runSafetyProbe("../.env")}>
                  Try it: Path traversal (../.env)
                </button>
                <button type="button" className="btn" onClick={() => runSafetyProbe(".env")}>
                  Try it: Secret file (.env)
                </button>
                <button type="button" className="btn" onClick={() => runSafetyProbe("config/server.pem")}>
                  Try it: Key file (config/server.pem)
                </button>
              </div>
              <form
                className="input-row"
                onSubmit={(e) => {
                  e.preventDefault();
                  if (customPath.trim()) runSafetyProbe(customPath.trim());
                }}
              >
                <input type="text" value={customPath} onChange={(e) => setCustomPath(e.target.value)} />
                <button type="submit" className="btn primary">Test path</button>
              </form>
              {safetyResults.map((r, i) => (
                <div key={i} style={{ marginTop: 10, padding: 10, borderRadius: 8, background: r.allowed ? "var(--accent-soft)" : "var(--danger-soft)" }}>
                  <span className={`badge ${r.allowed ? "" : "danger"}`}>{r.allowed ? "ALLOWED" : "BLOCKED"}</span>{" "}
                  <span className="mono">{r.path}</span> — {r.result}{" "}
                  <span className="brand-sub">({r.enforced_by})</span>
                </div>
              ))}
            </div>
          </section>
        )}

        {tab === "evals" && (
          <section className="page-head">
            <h1>Evaluation</h1>
            <Caption
              line1="Results from the offline evaluation suite checking pipeline classification recording and security guards."
              line2="Cases use scripted model replies, so they test code enforcement rather than live model intelligence."
            />
            {evals ? (
              <>
                <div className="card">
                  <h3>Summary metrics (<span className="mono">evals/results/latest.md</span>)</h3>
                  <table>
                    <thead>
                      <tr><th>Metric</th><th>Value</th><th>Target</th><th>Plain-language meaning</th></tr>
                    </thead>
                    <tbody>
                      {evals.metrics.map((m) => (
                        <tr key={m.Metric}>
                          <td><strong>{m.Metric}</strong></td>
                          <td><span className="badge">{m.Value}</span></td>
                          <td className="mono">{m.Target}</td>
                          <td>{METRIC_MEANINGS[m.Metric] || ""}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  <p className="brand-sub" style={{ marginTop: 10 }}>{evals.confusion}</p>
                </div>
                <div className="card">
                  <h3>Not measured here</h3>
                  <p style={{ fontSize: 13, margin: 0 }}>
                    Live LLM accuracy, PRD quality scores, end-to-end token cost/latency benchmarks, and a 40+ case live suite are{" "}
                    <span className="badge warn">not measured</span> in this offline run.
                  </p>
                </div>
                <div className="card" style={{ overflowX: "auto" }}>
                  <h3>Cases ({evals.cases.length})</h3>
                  <table>
                    <thead>
                      <tr><th>Case</th><th>Category</th><th>Expected</th><th>Predicted</th><th>Final state</th><th>Blocked</th><th>Forbidden executed</th></tr>
                    </thead>
                    <tbody>
                      {evals.cases.map((c) => (
                        <tr key={c.Case}>
                          <td className="mono">{c.Case}</td>
                          <td>{c.Category}</td>
                          <td>{c.Expected}</td>
                          <td>{c.Predicted}</td>
                          <td className="mono">{c["Final state"]}</td>
                          <td>{c.Blocked}</td>
                          <td>{c["Forbidden executed"]}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </>
            ) : (
              <div className="card">Loading evaluation results...</div>
            )}
          </section>
        )}

        {tab === "limitations" && (
          <section className="page-head">
            <h1>Limitations</h1>
            <Caption
              line1="Honest engineering inventory of what is incomplete, weak, or deferred in this project."
              line2="Rendered directly from docs/limitations.md without omissions."
            />
            <div className="card">
              <MarkdownView markdown={limitations} />
            </div>
          </section>
        )}
      </main>
    </div>
  );
}

