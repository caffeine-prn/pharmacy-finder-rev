const CRON_MAP = {
  "23 3 * * *": {
    workflow: "sync-daily.yml",
    inputs: {},
  },
  "17 17 * * *": {
    workflow: "staff-lookup-daily.yml",
    inputs: {
      limit: "250",
      refresh_days: "14",
    },
  },
};

async function githubFetch(env, path, options = {}) {
  return fetch(`https://api.github.com${path}`, {
    ...options,
    headers: {
      Accept: "application/vnd.github+json",
      Authorization: `Bearer ${env.GH_DISPATCH_TOKEN}`,
      "User-Agent": "pharmacy-finder-scheduler/1.0",
      "X-GitHub-Api-Version": "2022-11-28",
      ...(options.headers || {}),
    },
  });
}

async function hasActiveRun(env, workflow) {
  for (const status of ["in_progress", "queued"]) {
    const res = await githubFetch(
      env,
      `/repos/${env.GITHUB_REPO}/actions/workflows/${workflow}/runs?status=${status}&per_page=3`
    );
    if (!res.ok) continue;
    const data = await res.json();
    if ((data.total_count || 0) > 0) {
      return { active: true, status, runId: data.workflow_runs?.[0]?.id || null };
    }
  }
  return { active: false };
}

async function recordHeartbeat(env, notes) {
  if (!env.CF_API_TOKEN || !env.CF_ACCOUNT_ID || !env.CF_D1_DATABASE_ID) return;
  const now = new Date().toISOString();
  const dataDate = now.slice(0, 10);
  await fetch(
    `https://api.cloudflare.com/client/v4/accounts/${env.CF_ACCOUNT_ID}/d1/database/${env.CF_D1_DATABASE_ID}/query`,
    {
      method: "POST",
      headers: {
        Authorization: `Bearer ${env.CF_API_TOKEN}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        sql:
          "INSERT INTO data_freshness (source, last_sync, data_date, record_count, notes) " +
          "VALUES ('cf_cron_scheduler', ?, ?, 1, ?) " +
          "ON CONFLICT(source) DO UPDATE SET last_sync=excluded.last_sync, " +
          "data_date=excluded.data_date, record_count=data_freshness.record_count + 1, " +
          "notes=excluded.notes",
        params: [now, dataDate, notes],
      }),
    }
  ).catch((err) => console.error("D1 heartbeat write failed:", err));
}

async function dispatchWorkflow(env, workflow, inputs = {}, reason = "cron") {
  const active = await hasActiveRun(env, workflow);
  if (active.active) {
    const note = `${reason} ${workflow}: skipped (already ${active.status}, run=${active.runId})`;
    console.log(note);
    await recordHeartbeat(env, note);
    return { ok: true, skipped: true, workflow, active };
  }

  const res = await githubFetch(
    env,
    `/repos/${env.GITHUB_REPO}/actions/workflows/${workflow}/dispatches`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        ref: env.GITHUB_REF || "main",
        inputs,
      }),
    }
  );

  if (!res.ok) {
    const errText = (await res.text()).slice(0, 300);
    const note = `${reason} ${workflow}: failed HTTP ${res.status} (${errText})`;
    console.error(note);
    await recordHeartbeat(env, note);
    return { ok: false, status: res.status, workflow, error: errText };
  }

  const note = `${reason} ${workflow}: dispatched`;
  console.log(note);
  await recordHeartbeat(env, note);
  return { ok: true, dispatched: true, workflow, inputs };
}

export default {
  async scheduled(controller, env, ctx) {
    const target = CRON_MAP[controller.cron];
    if (!target) {
      console.warn(`Unknown cron expression: ${controller.cron}`);
      return;
    }
    ctx.waitUntil(
      dispatchWorkflow(env, target.workflow, target.inputs, `cron(${controller.cron})`)
    );
  },

  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === "/health") {
      return Response.json({
        ok: true,
        service: "pharmacy-finder-scheduler",
        repo: env.GITHUB_REPO,
        crons: Object.keys(CRON_MAP),
      });
    }

    if (request.method === "POST" && url.pathname === "/trigger") {
      const provided = request.headers.get("x-scheduler-token") || "";
      if (!env.SCHEDULER_SECRET || provided !== env.SCHEDULER_SECRET) {
        return Response.json({ error: "Unauthorized" }, { status: 401 });
      }
      const body = await request.json().catch(() => ({}));
      const workflow = String(body.workflow || "");
      if (workflow !== "sync-daily.yml" && workflow !== "staff-lookup-daily.yml") {
        return Response.json({ error: "Unsupported workflow" }, { status: 400 });
      }
      const inputs = body.inputs && typeof body.inputs === "object" ? body.inputs : {};
      const result = await dispatchWorkflow(env, workflow, inputs, "manual-worker");
      return Response.json(result, { status: result.ok ? 200 : 502 });
    }

    return Response.json({ error: "Not found" }, { status: 404 });
  },
};
