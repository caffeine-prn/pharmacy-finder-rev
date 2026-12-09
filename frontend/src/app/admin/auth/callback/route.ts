import { NextRequest, NextResponse } from "next/server";

export async function GET(request: NextRequest) {
  const next = request.nextUrl.searchParams.get("next") || "/admin/badges";
  return NextResponse.redirect(
    new URL(`/admin/login?next=${encodeURIComponent(next)}`, request.nextUrl.origin)
  );
}
