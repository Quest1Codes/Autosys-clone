import { api } from './client';

export interface JobRisk {
  risk: string;          // "HIGH" | "MEDIUM" | "LOW" | "NONE" | "NO_DATA"
  risk_source: string;   // "observed" | "observed_insufficient" | "simulated" | "none"
  risk_drivers: string;
}

// What the report says about one job's history. Blank/zero when no real run
// history is imported (the server sends the same fields either way).
export interface JobHistory {
  run_count: number;
  observed_cadence: string;
  avg_run_minutes: number | null;
  // "active" | "likely_dormant" | "inconclusive" | "cannot_judge" | ""
  dormancy_state: string;
  dormancy_reason: string;
  dormancy_confidence: string;
  always_failing: boolean;
  alarm_count: number;
  active_alarms: number;
  // "listed" | "none_listed" | "not_imported" | "" (not computed)
  alarm_history: string;
}

export interface HistoryInsights {
  available: boolean;
  reason: string;
  window_start: string | null;
  window_end: string | null;
  window_days: number;
  evidence: { headline?: string; [k: string]: unknown };
  dormancy: {
    counts?: Record<string, number>;
    likely_dormant?: { job_name: string; job_type: string; effort_h: number; confidence: string; reason: string; flagged_by_name: boolean }[];
    likely_dormant_count?: number;
    effort_if_confirmed_h?: number;
    effort_if_confirmed_pct?: number;
    note?: string;
  };
  always_failing: { job_name: string; runs: number; failures: number; risk: string; box_name: string | null }[];
  always_failing_count: number;
  long_running: { job_name: string; runs: number; avg_minutes: number; max_minutes: number }[];
  most_frequent: { job_name: string; runs: number; runs_per_day: number }[];
  schedule_mismatches: { job_name: string; kind: string; runs: number; expected_runs: number; detail: string }[];
  schedule_mismatch_count: number;
  alarms: {
    available?: boolean;
    reason?: string;
    total?: number;
    open?: number;
    jobs_with_alarms?: number;
    first_alarm?: string | null;
    last_alarm?: string | null;
    by_type?: { alarm_type: string; autosys_name?: string; count: number; jobs?: number }[];
    // Per alarm type: alerts set in the JIL against alerts that fired in the
    // window. An alert that never fired is untested by this history.
    configured_vs_fired?: {
      alarm_type: string; autosys_name: string; jil_attribute: string;
      configured_jobs: number; fired_jobs: number; never_fired_jobs: number;
      fired_without_config_jobs: number; fired_count: number;
    }[];
    noisiest_jobs?: { job_name: string; alarms: number; open: number }[];
    oldest_open?: { job_name: string; alarm_type: string; raised_at: string }[];
  };
}

export interface AssessmentSnapshot {
  riskMap: Record<string, JobRisk>;
  history: Record<string, JobHistory>;
  insights: HistoryInsights | null;
}

// simulate=false deliberately -- this is read on every Job Monitor load, and
// the simulation (when it runs) is on an isolated scratch DB, never the
// live one (see analysis/simulated_risk.py), so it can't itself be the
// source of unwanted live data; it's skipped here purely so opening this
// page doesn't kick off a background simulation thread nobody asked for,
// on top of whatever already-imported/live evidence exists. One request
// carries the risk column and the history insights, so the page never
// pays for the report twice.
export const getAssessmentSnapshot = async (): Promise<AssessmentSnapshot> => {
  const res = await api.get('/assessment/report', { params: { simulate: false } });
  const riskMap: Record<string, JobRisk> = {};
  const history: Record<string, JobHistory> = {};
  for (const j of res.data.jobs ?? []) {
    riskMap[j.job_name] = { risk: j.risk, risk_source: j.risk_source, risk_drivers: j.risk_drivers };
    history[j.job_name] = {
      run_count: j.run_count ?? 0, observed_cadence: j.observed_cadence ?? '',
      avg_run_minutes: j.avg_run_minutes ?? null,
      dormancy_state: j.dormancy_state ?? '', dormancy_reason: j.dormancy_reason ?? '',
      dormancy_confidence: j.dormancy_confidence ?? '', always_failing: !!j.always_failing,
      alarm_count: j.alarm_count ?? 0, active_alarms: j.active_alarms ?? 0,
      alarm_history: j.alarm_history ?? '',
    };
  }
  return { riskMap, history, insights: res.data.history_insights ?? null };
};

// The report simulates risk for jobs with no run history in the background, so
// the first call after a JIL import can be slow; allow for it.
export const downloadAssessmentJson = async (): Promise<string> => {
  const res = await api.get('/assessment/report', { timeout: 120_000 });
  const stamp = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19);
  const name = `complexity-assessment-${stamp}.json`;
  const blob = new Blob([JSON.stringify(res.data, null, 2)], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
  return name;
};
