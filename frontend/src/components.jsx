export function Term({ children, tip }) {
  return (
    <span className="term" tabIndex={0} title={tip} data-tip={tip}>
      {children}
    </span>
  );
}

export function Caption({ line1, line2 }) {
  return (
    <div className="caption" role="note">
      <span>{line1}</span>
      <span>{line2}</span>
    </div>
  );
}

export function WorkflowDiagram() {
  const box = (x, y, w, h, title, sub, muted = false) => (
    <g key={title}>
      <rect
        x={x}
        y={y}
        width={w}
        height={h}
        rx="8"
        fill={muted ? "var(--surface-2)" : "var(--surface)"}
        stroke={muted ? "var(--border)" : "var(--accent)"}
        strokeWidth="1.5"
        strokeDasharray={muted ? "4 3" : undefined}
      />
      <text x={x + w / 2} y={y + 22} textAnchor="middle" fill="var(--text)" fontSize="12" fontWeight="600">
        {title}
      </text>
      <text x={x + w / 2} y={y + 39} textAnchor="middle" fill="var(--muted)" fontSize="10.5">
        {sub}
      </text>
    </g>
  );

  return (
    <div className="svg-wrap">
      <svg viewBox="0 0 820 180" width="100%" style={{ minWidth: 640, display: "block" }}>
        <defs>
          <marker id="arr" markerWidth="8" markerHeight="6" refX="7" refY="3" orient="auto">
            <polygon points="0 0, 8 3, 0 6" fill="var(--accent)" />
          </marker>
        </defs>
        {box(10, 20, 130, 54, "1. User Request", "API / CLI + Role")}
        {box(170, 20, 145, 54, "2. Agent Loop", "Ask & gather facts")}
        {box(345, 20, 140, 54, "3. Classifier", "5 labels + history")}
        {box(515, 20, 145, 54, "4. Sandbox Tools", "Read-only / Worktree")}
        {box(690, 20, 120, 54, "5. Human Gate", "Approve & merge")}

        {box(170, 108, 175, 54, "Append-Only Audit", "Every call & transition")}
        {box(375, 108, 185, 54, "State Machine + Guards", "Deterministic rules")}
        {box(590, 108, 220, 54, "PRD / Tickets / Scheduler", "Not built (schema + guard only)", true)}

        {[
          [140, 47, 170, 47],
          [315, 47, 345, 47],
          [485, 47, 515, 47],
          [660, 47, 690, 47],
          [242, 74, 242, 108],
          [415, 74, 440, 108],
        ].map(([x1, y1, x2, y2], idx) => (
          <line key={idx} x1={x1} y1={y1} x2={x2} y2={y2} stroke="var(--accent)" strokeWidth="1.5" markerEnd="url(#arr)" />
        ))}
      </svg>
    </div>
  );
}

const NOT_BUILT_STATES = new Set(["PRD_DRAFTING", "AWAITING_APPROVAL", "APPROVED", "TICKETS_CREATED"]);

export function StateMachineView({ data, selected, onSelect }) {
  if (!data) return <p className="muted">Loading state machine...</p>;
  const outgoing = data.transitions.filter((t) => t.from === selected);
  const incoming = data.transitions.filter((t) => t.to === selected);
  const nextSet = new Set(outgoing.map((t) => t.to));

  return (
    <div className="grid-2">
      <div className="card">
        <h3>States ({data.states.length})</h3>
        <div className="state-grid">
          {data.states.map((st) => {
            const cls = st === selected ? "state-node selected" : nextSet.has(st) ? "state-node next" : "state-node";
            return (
              <button key={st} className={cls} onClick={() => onSelect(st)} type="button">
                {st}
              </button>
            );
          })}
        </div>
        <p className="brand-sub" style={{ marginTop: 10 }}>
          Highlighted outline = allowed next states from <strong>{selected}</strong>.
        </p>
      </div>

      <div className="card">
        <div className="row" style={{ justifyContent: "space-between" }}>
          <h3>{selected}</h3>
          {NOT_BUILT_STATES.has(selected) ? <span className="badge warn">Workflow handler not built</span> : null}
          {data.terminal_states.includes(selected) ? <span className="badge muted">Terminal</span> : null}
        </div>
        <p style={{ fontSize: 13, color: "var(--muted)" }}>
          Incoming from: {incoming.length ? incoming.map((t) => t.from).join(", ") : "initial state"}
        </p>
        <h4>Allowed next transitions ({outgoing.length})</h4>
        {outgoing.length === 0 ? (
          <p className="brand-sub">No outgoing transitions.</p>
        ) : (
          <table>
            <thead>
              <tr><th>To</th><th>Who may trigger / Guard</th></tr>
            </thead>
            <tbody>
              {outgoing.map((t) => (
                <tr key={t.to}>
                  <td>
                    <button className="btn" type="button" onClick={() => onSelect(t.to)}>{t.to}</button>
                  </td>
                  <td>
                    {t.guard ? <span className="badge warn">{t.guard}</span> : "Agent (readiness check) or Admin override"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        <h4 style={{ marginTop: 14 }}>Role permissions</h4>
        <ul style={{ fontSize: 13, paddingLeft: 18, margin: 0 }}>
          {Object.entries(data.role_rules || {}).map(([role, desc]) => (
            <li key={role}><strong>{role}:</strong> {desc}</li>
          ))}
        </ul>
      </div>
    </div>
  );
}

export function MarkdownView({ markdown }) {
  if (!markdown) return null;
  const blocks = [];
  let list = [];
  const flushList = (key) => {
    if (list.length) {
      blocks.push(<ul key={`ul-${key}`}>{list.map((item, idx) => <li key={idx}>{item}</li>)}</ul>);
      list = [];
    }
  };
  markdown.split(/\r?\n/).forEach((line, idx) => {
    const t = line.trim();
    if (!t) return flushList(idx);
    if (t.startsWith("## ")) { flushList(idx); blocks.push(<h2 key={idx}>{t.slice(3)}</h2>); }
    else if (t.startsWith("# ")) { flushList(idx); blocks.push(<h1 key={idx}>{t.slice(2)}</h1>); }
    else if (t.startsWith("- ")) { list.push(t.slice(2)); }
    else if (/^\d+\.\s/.test(t)) { list.push(t.replace(/^\d+\.\s/, "")); }
    else { flushList(idx); blocks.push(<p key={idx}>{t}</p>); }
  });
  flushList("end");
  return <div className="md">{blocks}</div>;
}

