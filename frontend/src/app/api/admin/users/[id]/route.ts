import { NextRequest, NextResponse } from "next/server";
import { d1First, d1Run } from "@/lib/d1";
import { requireAdmin, writeAdminAudit } from "@/lib/adminAuth";

const ROLES = new Set(["owner", "reviewer", "viewer"]);
const STATUSES = new Set(["active", "disabled"]);

export async function PATCH(
  request: NextRequest,
  { params }: { params: { id: string } }
) {
  const auth = await requireAdmin(request, "owner");
  if ("response" in auth) return auth.response;

  const body = await request.json().catch(() => null);
  const now = new Date().toISOString();
  const sets: string[] = ["updated_at = ?"];
  const sqlParams: unknown[] = [now];
  const patch: Record<string, string> = { updated_at: now };

  if (ROLES.has(body?.role)) {
    sets.push("role = ?");
    sqlParams.push(body.role);
    patch.role = body.role;
  }
  if (STATUSES.has(body?.status)) {
    sets.push("status = ?");
    sqlParams.push(body.status);
    patch.status = body.status;
  }
  if ("display_name" in (body || {})) {
    const displayName = String(body?.display_name || "").trim().slice(0, 80);
    sets.push("display_name = ?");
    sqlParams.push(displayName);
    patch.display_name = displayName;
  }

  try {
    sqlParams.push(params.id);
    await d1Run(`UPDATE admin_users SET ${sets.join(", ")} WHERE id = ?`, sqlParams);
    const data = await d1First(
      `SELECT id, user_id, email, role, status, display_name, last_seen_at, created_at, updated_at
       FROM admin_users WHERE id = ?`,
      [params.id]
    );
    await writeAdminAudit(auth.context, "admin_user_update", "admin_user", params.id, patch);
    return NextResponse.json({ user: data });
  } catch (error) {
    return NextResponse.json(
      { error: error instanceof Error ? error.message : "Database update failed" },
      { status: 500 }
    );
  }
}
