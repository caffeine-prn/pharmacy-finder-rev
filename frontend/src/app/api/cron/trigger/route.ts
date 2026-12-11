import { timingSafeEqual } from "crypto";
import { NextRequest, NextResponse } from "next/server";
import { d1Run } from "@/lib/d1";

export const dynamic = "force-dynamic";

const GITHUB_REPO = "caffeine-prn/pharmacy-finder-rev";
const GITHUB_REF = "main";

const JOB_CONFIG: Record<string, { workflow: string; defaultInputs: Record<string, string> }> = {
  daily: {
    workflow: "sync-daily.yml",
    defaultInputs: {},
  },
  staff: {
    workflow: "staff-lookup-daily.yml",
    defaultInputs: {
      limit: "2000",
      refresh_days: "14",
    },
  },
};

function safeEqual(a: string, b: string): boolean {
  const ab = Buffer.from(a);
  const bb = Buffer.from(b);
  if (ab.length !== bb.length) return false;
  return timingSafeEqual(ab, bb);
}

async function githubFetch(token: string, path: string, init: RequestInit = {}) {
  return fetch(`https://api.github.com${path}`, {
    ...init,
    headers: {
      Accept: "application/vnd.github+json",
      Authorization: `Bearer ${token}`,
      "User-Agent": "pharmacy-finder-vercel-cron/1.0",
      "X-GitHub-Api-Version": "2022-11-28",
      ...(init.headers || {}),
    },
    cache: "no-store",
  });
}

async function hasActiveRun(token: string, workflow: string) {
  for (const status of ["in_progress", "queued"]) {
    const res = await githubFetch(
      token,
      `/repos/${GITHUB_REPO}/actions/workflows/${workflow}/runs?status=${status}&per_page=3`
    );
    if (!res.ok) continue;
    const data = (await res.json()) as { total_count?: number; workflow_runs?: Array<{ id?: number }> };
    if ((data.total_count || 0) > 0) {
      return { active: true, status, runId: data.workflow_runs?.[0]?.id ?? null };
    }
  }
  return { active: false as const };
}

async function recordHeartbeat(notes: string) {
  const now = new Date().toISOString();
  const dataDate = now.slice(0, 10);
  await d1Run(
    `INSERT INTO data_freshness (source, last_sync, data_date, record_count, notes)
     VALUES ('cron_scheduler', ?, ?, 1, ?)
     ON CONFLICT(source) DO UPDATE SET
       last_sync = excluded.last_sync,
       data_date = excluded.data_date,
       record_count = data_freshness.record_count + 1,
       notes = excluded.notes`,
    [now, dataDate, notes]
  ).catch((err) => console.error("Failed to record cron_scheduler heartbeat:", err));
}

export async function GET(request: NextRequest) {
  const cronSecret = (process.env.CRON_SECRET || "").trim();
  const authHeader = (request.headers.get("authorization") || "").trim();
  const provided = authHeader.toLowerCase().startsWith("bearer ")
    ? authHeader.slice(7).trim()
    : "";

  if (!cronSecret || !provided || !safeEqual(cronSecret, provided)) {
    return NextResponse.json({ error: "Unauthorized" }, { status: 401 });
  }

  const ghToken = (process.env.GH_DISPATCH_TOKEN || "").trim();
  if (!ghToken) {
    return NextResponse.json({ error: "GH_DISPATCH_TOKEN is not configured" }, { status: 500 });
  }

  const jobKey = (request.nextUrl.searchParams.get("job") || "").trim();
  const job = JOB_CONFIG[jobKey];
  if (!job) {
    return NextResponse.json({ error: "Invalid job parameter (expected daily or staff)" }, { status: 400 });
  }

  const inputs = { ...job.defaultInputs };
  if (jobKey === "staff") {
    const customLimit = request.nextUrl.searchParams.get("limit");
    if (customLimit && /^\d+$/.test(customLimit)) {
      inputs.limit = customLimit;
    }
  }

  const active = await hasActiveRun(ghToken, job.workflow);
  if (active.active) {
    const note = `vercel-cron ${job.workflow}: skipped (already ${active.status}, run=${active.runId})`;
    await recordHeartbeat(note);
    return NextResponse.json({ ok: true, skipped: true, workflow: job.workflow, active });
  }

  const dispatchRes = await githubFetch(
    ghToken,
    `/repos/${GITHUB_REPO}/actions/workflows/${job.workflow}/dispatches`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        ref: GITHUB_REF,
        inputs,
      }),
    }
  );

  if (!dispatchRes.ok) {
    const errText = (await dispatchRes.text()).slice(0, 300);
    const note = `vercel-cron ${job.workflow}: failed HTTP ${dispatchRes.status}`;
    await recordHeartbeat(note);
    return NextResponse.json(
      { ok: false, workflow: job.workflow, status: dispatchRes.status, error: errText },
      { status: 502 }
    );
  }

  const note = `vercel-cron ${job.workflow}: dispatched`;
  await recordHeartbeat(note);
  return NextResponse.json({ ok: true, dispatched: true, workflow: job.workflow, inputs });
}
