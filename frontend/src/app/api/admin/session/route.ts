import { NextRequest, NextResponse } from "next/server";
import {
  ADMIN_SESSION_COOKIE,
  signAdminSessionCookie,
  verifyAdminSessionCookie,
  verifyAdminToken,
} from "@/lib/adminAuth";

export const dynamic = "force-dynamic";

export async function GET(request: NextRequest) {
  const session = verifyAdminSessionCookie(request.cookies.get(ADMIN_SESSION_COOKIE)?.value);
  return NextResponse.json({
    authenticated: Boolean(session),
    email: session?.email || null,
  });
}

export async function POST(request: NextRequest) {
  const body = await request.json().catch(() => null);
  const token = String(body?.token || "");
  const email = String(body?.email || "admin").trim().toLowerCase() || "admin";

  if (!verifyAdminToken(token)) {
    return NextResponse.json(
      { error: "관리자 토큰이 올바르지 않습니다." },
      { status: 401 }
    );
  }

  const cookieValue = signAdminSessionCookie(email);
  const response = NextResponse.json({ authenticated: true, email });
  response.cookies.set(ADMIN_SESSION_COOKIE, cookieValue, {
    httpOnly: true,
    sameSite: "lax",
    secure: process.env.NODE_ENV === "production",
    path: "/",
    maxAge: 60 * 60 * 24 * 7,
  });
  return response;
}

export async function DELETE() {
  const response = NextResponse.json({ authenticated: false });
  response.cookies.set(ADMIN_SESSION_COOKIE, "", {
    httpOnly: true,
    sameSite: "lax",
    secure: process.env.NODE_ENV === "production",
    path: "/",
    maxAge: 0,
  });
  return response;
}
