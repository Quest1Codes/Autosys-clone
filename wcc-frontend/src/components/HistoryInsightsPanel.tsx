import React, { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import type { HistoryInsights } from '../api/assessment';

interface Props {
  insights: HistoryInsights | null;
  // Opens the import dialog; shown when there is nothing to report yet.
  onImport?: () => void;
}

type Tab = 'dormant' | 'failing' | 'long' | 'frequent' | 'mismatch' | 'alarms';

const STORAGE_KEY = 'wcc.historyInsights.open';

// localStorage can be missing or throw (private windows, blocked site data);
// the panel just starts expanded in that case.
const readOpen = (): boolean => {
  try { return localStorage.getItem(STORAGE_KEY) !== 'false'; } catch { return true; }
};
const writeOpen = (v: boolean): void => {
  try { localStorage.setItem(STORAGE_KEY, String(v)); } catch { /* not persisted */ }
};

const day = (s?: string | null): string => (s ? s.slice(0, 10) : '—');

const Stat: React.FC<{ n: React.ReactNode; label: string; color?: string; title?: string; onClick?: () => void; active?: boolean }> =
  ({ n, label, color = '#003D7C', title, onClick, active }) => (
    <div
      onClick={onClick} title={title}
      style={{
        minWidth: 96, padding: '4px 10px', border: `1px solid ${active ? color : '#D8E2F0'}`,
        borderRadius: 3, background: active ? '#EEF4FF' : '#FFF', cursor: onClick ? 'pointer' : 'default',
      }}
    >
      <div style={{ fontSize: 16, fontWeight: 700, color }}>{n}</div>
      <div style={{ fontSize: 10, color: '#666' }}>{label}</div>
    </div>
  );

const HistoryInsightsPanel: React.FC<Props> = ({ insights, onImport }) => {
  const navigate = useNavigate();
  const [open, setOpen] = useState<boolean>(readOpen);
  // null until the reader picks one; then the first tab that has something.
  const [picked, setPicked] = useState<Tab | null>(null);
  const setTab = (t: Tab) => setPicked(t);

  const toggle = () => { const v = !open; setOpen(v); writeOpen(v); };

  const job = (name: string) => (
    <a href={`/jobs/${encodeURIComponent(name)}`} style={{ color: '#0055A5' }}
      onClick={e => { e.preventDefault(); navigate(`/jobs/${encodeURIComponent(name)}`); }}>
      {name}
    </a>
  );

  const header = (
    <div onClick={toggle} style={{
      display: 'flex', alignItems: 'center', gap: 8, padding: '5px 14px', cursor: 'pointer',
      background: '#F4F7FC', borderBottom: '1px solid #D8E2F0', fontSize: 11, color: '#003D7C', fontWeight: 600,
    }}>
      <span>{open ? '▾' : '▸'}</span>
      <span>History insights</span>
      {insights?.available && (
        <span style={{ fontWeight: 400, color: '#666' }}>
          · {day(insights.window_start)} .. {day(insights.window_end)} ({insights.window_days} day(s))
        </span>
      )}
    </div>
  );

  // Not available: say why, and what to do. Never leave the panel blank.
  if (!insights || !insights.available) {
    return (
      <div>
        {header}
        {open && (
          <div style={{ padding: '8px 14px', fontSize: 11, color: '#666', borderBottom: '1px solid #E4E4E4' }}>
            {insights?.reason || 'History insights are not available yet.'}
            {onImport && (
              <> <button className="toolbar-btn" style={{ marginLeft: 8 }} onClick={onImport}>📊 Import History</button></>
            )}
          </div>
        )}
      </div>
    );
  }

  const d = insights.dormancy;
  const counts = d.counts ?? {};
  const al = insights.alarms ?? {};
  const alarmsOn = !!al.available;
  const tabs: { id: Tab; label: string; n: number }[] = [
    { id: 'dormant', label: 'Dormant', n: d.likely_dormant_count ?? 0 },
    { id: 'failing', label: 'Always failing', n: insights.always_failing_count },
    { id: 'long', label: 'Longest running', n: insights.long_running.length },
    { id: 'frequent', label: 'Most frequent', n: insights.most_frequent.length },
    { id: 'mismatch', label: 'Schedule vs reality', n: insights.schedule_mismatch_count },
    { id: 'alarms', label: 'Alarms', n: alarmsOn ? (al.total ?? 0) : 0 },
  ];
  const tab: Tab = picked ?? (tabs.find(t => t.n > 0)?.id ?? 'dormant');
  const th: React.CSSProperties = { textAlign: 'left', padding: '2px 8px', fontWeight: 600, color: '#555' };
  const td: React.CSSProperties = { padding: '2px 8px' };
  const none = <div style={{ color: '#888', padding: '4px 0' }}>Nothing to report.</div>;

  return (
    <div>
      {header}
      {open && (
        <div style={{ padding: '8px 14px', borderBottom: '1px solid #E4E4E4', fontSize: 11 }}>
          {insights.evidence?.headline && (
            <div style={{ color: '#444', marginBottom: 8 }}>{insights.evidence.headline}</div>
          )}

          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginBottom: 8 }}>
            <Stat n={d.likely_dormant_count ?? 0} label="likely dormant" color="#B8860B"
              active={tab === 'dormant'} onClick={() => setTab('dormant')}
              title="No runs in the window, judged against each job's own schedule" />
            <Stat n={`${d.effort_if_confirmed_h ?? 0} h`} label="effort if confirmed" color="#B8860B"
              title="Raw hours of the likely-dormant jobs. The report's effort is NOT reduced by this." />
            <Stat n={(counts.inconclusive ?? 0) + (counts.cannot_judge ?? 0)} label="can't be judged" color="#888"
              title="Schedule longer than the window, or no schedule of its own" />
            <Stat n={insights.always_failing_count} label="always failing" color="#CC0000"
              active={tab === 'failing'} onClick={() => setTab('failing')} />
            <Stat n={insights.schedule_mismatch_count} label="schedule mismatches" color="#B8860B"
              active={tab === 'mismatch'} onClick={() => setTab('mismatch')} />
            <Stat n={alarmsOn ? (al.open ?? 0) : '—'} label={alarmsOn ? `open of ${al.total} alarms` : 'alarms not imported'}
              color={alarmsOn && (al.open ?? 0) > 0 ? '#CC0000' : '#888'}
              active={tab === 'alarms'} onClick={() => setTab('alarms')} />
          </div>

          <div style={{ display: 'flex', gap: 4, borderBottom: '1px solid #D8E2F0', marginBottom: 6 }}>
            {tabs.map(t => (
              <button key={t.id} onClick={() => setTab(t.id)} style={{
                border: 'none', background: tab === t.id ? '#003D7C' : 'transparent',
                color: tab === t.id ? '#FFF' : '#003D7C', padding: '2px 8px', fontSize: 11,
                cursor: 'pointer', borderRadius: '3px 3px 0 0',
              }}>{t.label} ({t.n})</button>
            ))}
          </div>

          <div style={{ maxHeight: 190, overflow: 'auto' }}>
            {tab === 'dormant' && ((d.likely_dormant ?? []).length === 0 ? none : (
              <>
                <table className="wcc-table" style={{ fontSize: 11 }}>
                  <thead><tr><th style={th}>Job</th><th style={th}>Type</th><th style={th}>Effort (h)</th>
                    <th style={th}>Confidence</th><th style={th}>Why</th></tr></thead>
                  <tbody>{(d.likely_dormant ?? []).map(j => (
                    <tr key={j.job_name}><td style={td}>{job(j.job_name)}{j.flagged_by_name ? ' ⚑' : ''}</td>
                      <td style={td}>{j.job_type}</td><td style={td}>{j.effort_h}</td>
                      <td style={td}>{j.confidence}</td><td style={td}>{j.reason}</td></tr>
                  ))}</tbody>
                </table>
                {d.note && <div style={{ color: '#888', marginTop: 4 }}>{d.note} ⚑ = the name or description also suggests retirement.</div>}
              </>
            ))}
            {tab === 'failing' && (insights.always_failing.length === 0 ? none : (
              <table className="wcc-table" style={{ fontSize: 11 }}>
                <thead><tr><th style={th}>Job</th><th style={th}>Runs</th><th style={th}>Failed</th>
                  <th style={th}>Risk</th><th style={th}>Box</th></tr></thead>
                <tbody>{insights.always_failing.map(j => (
                  <tr key={j.job_name}><td style={td}>{job(j.job_name)}</td><td style={td}>{j.runs}</td>
                    <td style={td}>{j.failures}</td><td style={td}>{j.risk}</td><td style={td}>{j.box_name || '—'}</td></tr>
                ))}</tbody>
              </table>
            ))}
            {tab === 'long' && (insights.long_running.length === 0 ? none : (
              <table className="wcc-table" style={{ fontSize: 11 }}>
                <thead><tr><th style={th}>Job</th><th style={th}>Runs</th><th style={th}>Avg (min)</th><th style={th}>Max (min)</th></tr></thead>
                <tbody>{insights.long_running.map(j => (
                  <tr key={j.job_name}><td style={td}>{job(j.job_name)}</td><td style={td}>{j.runs}</td>
                    <td style={td}>{j.avg_minutes}</td><td style={td}>{j.max_minutes}</td></tr>
                ))}</tbody>
              </table>
            ))}
            {tab === 'frequent' && (insights.most_frequent.length === 0 ? none : (
              <table className="wcc-table" style={{ fontSize: 11 }}>
                <thead><tr><th style={th}>Job</th><th style={th}>Runs</th><th style={th}>Per day</th></tr></thead>
                <tbody>{insights.most_frequent.map(j => (
                  <tr key={j.job_name}><td style={td}>{job(j.job_name)}</td><td style={td}>{j.runs}</td>
                    <td style={td}>{j.runs_per_day}</td></tr>
                ))}</tbody>
              </table>
            ))}
            {tab === 'mismatch' && (insights.schedule_mismatches.length === 0 ? none : (
              <table className="wcc-table" style={{ fontSize: 11 }}>
                <thead><tr><th style={th}>Job</th><th style={th}>Finding</th><th style={th}>Detail</th></tr></thead>
                <tbody>{insights.schedule_mismatches.map(j => (
                  <tr key={j.job_name}><td style={td}>{job(j.job_name)}</td>
                    <td style={td}>{j.kind.replace(/_/g, ' ')}</td><td style={td}>{j.detail}</td></tr>
                ))}</tbody>
              </table>
            ))}
            {tab === 'alarms' && (!alarmsOn ? (
              <div style={{ color: '#888', padding: '4px 0' }}>
                {al.reason || 'No alarm history imported.'}
                {onImport && <> <button className="toolbar-btn" style={{ marginLeft: 8 }} onClick={onImport}>📊 Import History</button></>}
              </div>
            ) : (
              <div style={{ display: 'flex', gap: 24, flexWrap: 'wrap' }}>
                <div>
                  <div style={{ fontWeight: 600, marginBottom: 2 }}>By type ({day(al.first_alarm)} .. {day(al.last_alarm)})</div>
                  <table className="wcc-table" style={{ fontSize: 11 }}>
                    <tbody>{(al.by_type ?? []).map(t => (
                      <tr key={t.alarm_type}><td style={td}>{t.alarm_type}</td><td style={td}>{t.count}</td>
                        <td style={td}>{t.jobs != null ? `${t.jobs} job(s)` : ''}</td></tr>
                    ))}</tbody>
                  </table>
                </div>
                {(al.configured_vs_fired ?? []).length > 0 && (
                  <div>
                    <div style={{ fontWeight: 600, marginBottom: 2 }}
                      title="Alerts set in the JIL against alerts that fired in the window. An alert that never fired is untested by this history, not proven safe.">
                      Alerts set vs fired
                    </div>
                    <table className="wcc-table" style={{ fontSize: 11 }}>
                      <thead><tr><th style={th}>Alert</th><th style={th}>Set on</th><th style={th}>Fired on</th>
                        <th style={th}>Never fired</th><th style={th}>Alarms</th></tr></thead>
                      <tbody>{(al.configured_vs_fired ?? []).map(c => (
                        <tr key={c.alarm_type}>
                          <td style={td} title={`JIL attribute: ${c.jil_attribute}`}>
                            {c.alarm_type}{c.autosys_name !== c.alarm_type ? ` (${c.autosys_name})` : ''}
                          </td>
                          <td style={td}>{c.configured_jobs}</td>
                          <td style={td}>{c.fired_jobs}</td>
                          <td style={td}>{c.never_fired_jobs}</td>
                          <td style={td}>{c.fired_count}{c.fired_without_config_jobs > 0
                            ? ` (+${c.fired_without_config_jobs} job(s) with it off)` : ''}</td>
                        </tr>
                      ))}</tbody>
                    </table>
                  </div>
                )}
                <div>
                  <div style={{ fontWeight: 600, marginBottom: 2 }}>Noisiest jobs</div>
                  <table className="wcc-table" style={{ fontSize: 11 }}>
                    <thead><tr><th style={th}>Job</th><th style={th}>Alarms</th><th style={th}>Open</th></tr></thead>
                    <tbody>{(al.noisiest_jobs ?? []).map(j => (
                      <tr key={j.job_name}><td style={td}>{job(j.job_name)}</td><td style={td}>{j.alarms}</td><td style={td}>{j.open}</td></tr>
                    ))}</tbody>
                  </table>
                </div>
                <div>
                  <div style={{ fontWeight: 600, marginBottom: 2 }}>Oldest still open</div>
                  <table className="wcc-table" style={{ fontSize: 11 }}>
                    <thead><tr><th style={th}>Job</th><th style={th}>Type</th><th style={th}>Raised</th></tr></thead>
                    <tbody>{(al.oldest_open ?? []).slice(0, 10).map((o, i) => (
                      <tr key={`${o.job_name}-${i}`}><td style={td}>{job(o.job_name)}</td><td style={td}>{o.alarm_type}</td>
                        <td style={td}>{day(o.raised_at)}</td></tr>
                    ))}</tbody>
                  </table>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
};

export default HistoryInsightsPanel;
