import { useState } from 'react';
import { fetchJson, parseApiErrorMessage } from '../../api/http';
import { DojoButton } from '../ui';

type Entry = { asset: string; revision: string; key: string; value: string; harness: string; turn: string };
type Knowledge = { knowledge_id: string; kind: string; layers: string[]; sources: string[]; status: string; body: string };
const url = '/api/v1/memory';

export function PersonalMemory() {
  const [knowledge, setKnowledge] = useState<Knowledge[] | null>(null);
  const [rows, setRows] = useState<Entry[]>([]);
  const [status, setStatus] = useState('');
  const [busy, setBusy] = useState(false);

  async function refresh(action?: 'consume' | 'correct' | 'forget', row?: Entry) {
    if (action === 'forget' && !window.confirm('Forget this preference and suppress its earlier versions?')) return;
    const value = action === 'correct' ? window.prompt(`New value for ${row?.key}`, row?.value) : undefined;
    if (value === null) return;
    setBusy(true);
    setRows([]);
    setKnowledge(null);
    setStatus('');
    try {
      if (action) {
        const result = await fetchJson<{operation?: string; consumed?: number; pending?: number}>(action === 'consume' ? url + '/consume' : url, {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify(row ? {action, asset: row.asset, revision: row.revision, operation: crypto.randomUUID(), value} : {}),
        });
        setStatus(result.operation ? 'Receipt ' + result.operation : `Processed ${result.consumed} · Pending ${result.pending ?? 0}`);
      }
      setRows(await fetchJson<Entry[]>(url));
      setKnowledge(await fetchJson<Knowledge[] | null>(url + '/knowledge'));
    } catch (err) {
      setStatus(parseApiErrorMessage(err, 'Could not verify memory state. Refresh before retrying.'));
    } finally {
      setBusy(false);
    }
  }

  return <div>
    <DojoButton disabled={busy} onClick={() => void refresh()}>View preferences</DojoButton>
    <DojoButton disabled={busy} onClick={() => void refresh('consume')}>Process pending</DojoButton>
    <p role="status" style={{overflowWrap:'anywhere'}}>{status}</p>
    {knowledge && <details>
      <summary>Research knowledge ({knowledge.length})</summary>
      {knowledge.map(item => <div key={item.knowledge_id}>
        <strong>{item.kind} · {item.layers.join(' / ')} · {item.status}</strong>
        <p>{item.body}</p>
        <p>Sources · {item.sources.join(', ')}</p>
      </div>)}
    </details>}
    {rows.map(row => <div key={row.revision}>
      <strong>{row.key} · {row.value}</strong>
      <p>{row.harness} · {row.turn} · {row.revision.slice(0, 12)}</p>
      <DojoButton disabled={busy} onClick={() => void refresh('correct', row)}>Correct</DojoButton>
      <DojoButton disabled={busy} onClick={() => void refresh('forget', row)}>Forget</DojoButton>
    </div>)}
  </div>;
}
