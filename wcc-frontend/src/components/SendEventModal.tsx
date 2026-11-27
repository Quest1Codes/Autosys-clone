import React, { useEffect, useState } from 'react';
import type { EventType } from '../types';
import { useExecutionMode } from '../contexts/ExecutionModeContext';
import { apiErrorMessage } from '../api/client';
import { getHistoryCoverage, isSimulationBlocked } from '../api/history';

const EVENT_DESCRIPTIONS: Record<EventType, string> = {
  STARTJOB:       'Start the job if its conditions are satisfied.',
  FORCE_STARTJOB: 'Force start the job, bypassing all conditions and dependencies.',
  KILLJOB:        'Terminate the running job immediately.',
  JOB_ON_HOLD:    'Place the job on hold — it will not start until released.',
  JOB_OFF_HOLD:   'Release the job from hold, returning it to INACTIVE.',
  JOB_ON_ICE:     'Freeze the job for the current cycle — it will not run.',
  JOB_OFF_ICE:    'Release the job from ice.',
  CHANGE_STATUS:  'Manually force the job to a specific status.',
};

const DESTRUCTIVE: EventType[] = ['KILLJOB', 'FORCE_STARTJOB'];
// Events that make a job run, and so produce simulated run history in dry-run mode.
const RUN_STARTING: EventType[] = ['STARTJOB', 'FORCE_STARTJOB'];

const ALL_EVENTS: EventType[] = [
  'STARTJOB', 'FORCE_STARTJOB', 'KILLJOB',
  'JOB_ON_HOLD', 'JOB_OFF_HOLD', 'JOB_ON_ICE', 'JOB_OFF_ICE',
];

interface Props {
  jobNames: string[];
  initialEvent?: EventType;
  onClose: () => void;
  onSubmit: (event: EventType) => Promise<void>;
}

const HOLD_ICE: EventType[] = ['JOB_ON_HOLD', 'JOB_OFF_HOLD', 'JOB_ON_ICE', 'JOB_OFF_ICE'];
const MAX_NAMES_SHOWN = 5;

const SendEventModal: React.FC<Props> = ({ jobNames, initialEvent = 'STARTJOB', onClose, onSubmit }) => {
  const { dryRun, dryRunOnly } = useExecutionMode();
  const events = dryRunOnly ? ALL_EVENTS.filter(ev => !HOLD_ICE.includes(ev)) : ALL_EVENTS;
  const [selectedEvent, setSelectedEvent] = useState<EventType>(initialEvent);
  const [confirmed, setConfirmed] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Fetched fresh on open (not taken from the page) so a stale page cannot
  // offer an action the server is about to refuse.
  const [runsBlocked, setRunsBlocked] = useState(false);
  useEffect(() => {
    let live = true;
    getHistoryCoverage()
      .then(c => { if (live) setRunsBlocked(isSimulationBlocked(dryRun, c)); })
      .catch(() => {});
    return () => { live = false; };
  }, [dryRun]);

  const isDestructive = DESTRUCTIVE.includes(selectedEvent);
  const many = jobNames.length > 1;
  // Defence in depth: the page already keeps Start / Force Start away from a
  // multi-job selection, but this dialog is the last place to say no.
  const needsOneJob = many && RUN_STARTING.includes(selectedEvent);
  const blocked = (runsBlocked && RUN_STARTING.includes(selectedEvent)) || needsOneJob;
  const needsConfirm = isDestructive && !confirmed;
  const canSubmit = !needsConfirm && !blocked;

  const handleSubmit = async () => {
    setLoading(true);
    setError(null);
    try {
      await onSubmit(selectedEvent);
      onClose();
    } catch (e: unknown) {
      setError(apiErrorMessage(e));
    } finally {
      setLoading(false);
    }
  };

  const handleEventChange = (e: React.ChangeEvent<HTMLSelectElement>) => {
    setSelectedEvent(e.target.value as EventType);
    setConfirmed(false);
    setError(null);
  };

  return (
    <div className="modal-overlay" onClick={onClose}>
      <div className="modal-box" onClick={e => e.stopPropagation()}>
        <div className="modal-header">
          <span>Send Event — {many ? `${jobNames.length} jobs` : jobNames[0]}</span>
          <button className="modal-close" onClick={onClose}>✕</button>
        </div>
        <div className="modal-body">
          {many && (
            <div className="modal-note" style={{ fontFamily: 'monospace' }}>
              {jobNames.slice(0, MAX_NAMES_SHOWN).join(', ')}
              {jobNames.length > MAX_NAMES_SHOWN && ` and ${jobNames.length - MAX_NAMES_SHOWN} more`}
            </div>
          )}
          <div className="modal-field">
            <label>Event Type</label>
            <select className="wcc-select" style={{ height: 26, fontSize: 12 }}
              value={selectedEvent} onChange={handleEventChange}>
              {events.map(ev => (
                <option key={ev} value={ev} disabled={RUN_STARTING.includes(ev) && (runsBlocked || many)}>
                  {ev}{RUN_STARTING.includes(ev) && (runsBlocked || many) ? ' (unavailable)' : ''}
                </option>
              ))}
            </select>
          </div>

          <div className="modal-note">
            {EVENT_DESCRIPTIONS[selectedEvent]}
            {many && ` Sent to each of the ${jobNames.length} selected jobs.`}
          </div>

          {needsOneJob && (
            <div className="modal-warning">
              Start and Force Start work on one job at a time: sent to a set of jobs, a job
              whose upstream has not succeeded is silently skipped. To run a group in
              dependency order, start its BOX.
            </div>
          )}

          {runsBlocked && RUN_STARTING.includes(selectedEvent) && (
            <div className="modal-warning">
              Real run history has been imported for this estate, so simulated runs are
              disabled to avoid mixing generated data with it. Clear the estate and
              re-import the JIL if you need simulated data instead.
            </div>
          )}

          {isDestructive && (
            <label className="modal-confirm">
              <input type="checkbox" checked={confirmed} onChange={e => setConfirmed(e.target.checked)} />
              <span>I understand this is a destructive operation and confirm I want to proceed.</span>
            </label>
          )}

          {error && (
            <div style={{ background: '#FFE8E8', border: '1px solid #CC0000', borderRadius: 2, padding: '6px 10px', color: '#CC0000', fontSize: 11 }}>
              Error: {error}
            </div>
          )}
        </div>
        <div className="modal-footer">
          {needsConfirm && <span className="modal-hint">Tick the box above to enable Send Event</span>}
          <button className="wcc-btn wcc-btn-secondary" onClick={onClose}>Cancel</button>
          <button
            className={`wcc-btn ${isDestructive ? 'wcc-btn-danger' : 'wcc-btn-primary'}`}
            onClick={handleSubmit}
            disabled={!canSubmit || loading}
            title={needsConfirm ? 'Confirm the checkbox above first' : blocked ? 'Unavailable for this selection' : undefined}
          >
            {loading ? 'Sending…' : 'Send Event'}
          </button>
        </div>
      </div>
    </div>
  );
};

export default SendEventModal;
