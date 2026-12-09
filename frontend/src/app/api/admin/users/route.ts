import { NextRequest, NextResponse } from "next/server";
import { randomUUID } from "crypto";
import { d1First, d1Query, d1Run } from "@/lib/d1";
import { requireAdmin, writeAdminAudit } from "@/lib/adminAuth";

export const dynamic = "force-dynamic";

const ROLES = new Set(["owner", "reviewer", "viewer"]);
const STATUSES = new Set(["active", "disabled"]);

function normalizeEmail(value: unknown) {
  return String(value || "").trim().toLowerCase();
}

export async function GET(request: NextRequest) {
  const auth = await requireAdmin(request, "owner");
  if ("response" in auth) return auth.response;

  try {
    const users = await d1Query(
      `SELECT id, user_id, email, role, status, display_name, last_seen_at, created_at, updated_at
       FROM admin_users
       ORDER BY created_at DESC`
    );
    return NextResponse.json({ users });
  } catch (error) {
    return NextResponse.json(
      { error: error instanceof Error ? error.message : "Database query failed" },
      { status: 500 }
    );
  }
}

export async function POST(request: NextRequest) {
  const auth = await requireAdmin(request, "owner");
  if ("response" in auth) return auth.response;

  const body = await request.json().catch(() => null);
  const email = normalizeEmail(body?.email);
  const role = ROLES.has(body?.role) ? body.role : "reviewer";
  const status = STATUSES.has(body?.status) ? body.status : "active";
  const displayName = String(body?.display_name || "").trim().slice(0, 80) || null;

  if (!email || !email.includes("@")) {
    return NextResponse.json({ error: "관리자 이메일을 확인해 주세요." }, { status: 400 });
  }

  try {
    const now = new Date().toISOString();
    const id = randomUUID();
    await d1Run(
      `INSERT INTO admin_users
         (id, email, role, status, display_name, invited_by, created_at, updated_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?)
       ON CONFLICT(email) DO UPDATE SET
         role = excluded.role,
         status = excluded.status,
         display_name = excluded.display_name,
         invited_by = excluded.invited_by,
         updated_at = excluded.updated_at`,
      [id, email, role, status, displayName, auth.context.email, now, now]
    );
    const user = await d1First<{ id: string }>(
      `SELECT id, user_id, email, role, status, display_name, last_seen_at, created_at, updated_at
       FROM admin_users WHERE email = ?`,
      [email]
    );

    await writeAdminAudit(auth.context, "admin_user_upsert", "admin_user", user?.id || id, {
      email,
      role,
      status,
    });

    return NextResponse.json({ user, inviteWarning: null });
  } catch (error) {
    return NextResponse.json(
      { error: error instanceof Error ? error.message : "Database update failed" },
      { status: 500 }
    );
  }
}
