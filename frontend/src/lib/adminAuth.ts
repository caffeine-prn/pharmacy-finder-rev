import { createHmac, randomUUID, timingSafeEqual } from "crypto";
import { NextRequest, NextResponse } from "next/server";
import { d1Run } from "@/lib/d1";

export type AdminRole = "owner" | "reviewer" | "viewer";

export interface AdminUser {
  id: string;
  user_id: string | null;
  email: string;
  role: AdminRole;
  status: "active" | "disabled";
}

export interface AdminContext {
  method: "cookie" | "token";
  admin: AdminUser | null;
  email: string;
}

export const ADMIN_SESSION_COOKIE = "pf_admin_session";
const SESSION_TTL_SECONDS = 60 * 60 * 24 * 7;

const ROLE_RANK: Record<AdminRole, number> = {
  viewer: 1,
  reviewer: 2,
  owner: 3,
};

function safeEqual(a: string, b: string): boolean {
  const ab = Buffer.from(a);
  const bb = Buffer.from(b);
  if (ab.length !== bb.length) return false;
  return timingSafeEqual(ab, bb);
}

export function getAdminSecret(): string {
  return (process.env.ADMIN_BADGE_TOKEN || "").trim();
}

export function verifyAdminToken(provided: string | null | undefined): boolean {
  const secret = getAdminSecret();
  const candidate = (provided || "").trim();
  if (!secret || !candidate) return false;
  return safeEqual(secret, candidate);
}

export function signAdminSessionCookie(email = "admin"): string {
  const secret = getAdminSecret();
  const exp = Math.floor(Date.now() / 1000) + SESSION_TTL_SECONDS;
  const payload = Buffer.from(JSON.stringify({ email, exp }), "utf-8").toString("base64url");
  const sig = createHmac("sha256", secret).update(payload).digest("base64url");
  return `${payload}.${sig}`;
}

export function verifyAdminSessionCookie(raw: string | undefined | null): { email: string } | null {
  const secret = getAdminSecret();
  if (!secret || !raw || !raw.includes(".")) return null;
  const [payload, sig] = raw.split(".", 2);
  const expected = createHmac("sha256", secret).update(payload).digest("base64url");
  if (!safeEqual(sig, expected)) return null;
  try {
    const parsed = JSON.parse(Buffer.from(payload, "base64url").toString("utf-8")) as {
      email?: string;
      exp?: number;
    };
    if (!parsed.exp || parsed.exp < Math.floor(Date.now() / 1000)) return null;
    return { email: parsed.email || "admin" };
  } catch {
    return null;
  }
}

export function hasAdminRole(context: AdminContext, minimum: AdminRole) {
  if (context.method === "token" || context.method === "cookie") return true;
  if (!context.admin) return false;
  return ROLE_RANK[context.admin.role] >= ROLE_RANK[minimum];
}

export async function requireAdmin(
  request: NextRequest,
  _minimumRole: AdminRole = "viewer"
): Promise<{ context: AdminContext } | { response: NextResponse }> {
  const cookieVal = request.cookies.get(ADMIN_SESSION_COOKIE)?.value;
  const session = verifyAdminSessionCookie(cookieVal);
  if (session) {
    return {
      context: {
        method: "cookie",
        admin: null,
        email: session.email,
      },
    };
  }

  const headerToken =
    request.headers.get("x-admin-token") ||
    request.nextUrl.searchParams.get("token") ||
    (request.headers.get("authorization") || "").replace(/^bearer\s+/i, "").trim();

  if (verifyAdminToken(headerToken)) {
    return {
      context: {
        method: "token",
        admin: null,
        email: "token-admin",
      },
    };
  }

  return {
    response: NextResponse.json(
      { error: "관리자 로그인이 필요합니다." },
      { status: 401 }
    ),
  };
}

export async function writeAdminAudit(
  context: AdminContext,
  action: string,
  targetType: string,
  targetId: string | null,
  metadata: Record<string, unknown> = {}
) {
  await d1Run(
    `INSERT INTO admin_audit_log
       (id, admin_user_id, admin_email, action, target_type, target_id, metadata, created_at)
     VALUES (?, ?, ?, ?, ?, ?, ?, ?)`,
    [
      randomUUID(),
      context.admin?.id || null,
      context.email,
      action,
      targetType,
      targetId,
      JSON.stringify(metadata),
      new Date().toISOString(),
    ]
  );
}
