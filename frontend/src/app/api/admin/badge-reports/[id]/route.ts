import { NextRequest, NextResponse } from "next/server";
import { d1First, d1Run } from "@/lib/d1";
import { sanitizeText } from "@/lib/badges";
import { requireAdmin, writeAdminAudit } from "@/lib/adminAuth";

const STATUSES = new Set([
  "pending",
  "reviewing",
  "approved",
  "rejected",
  "needs_more_evidence",
]);

export async function PATCH(
  request: NextRequest,
  { params }: { params: { id: string } }
) {
  const auth = await requireAdmin(request, "reviewer");
  if ("response" in auth) return auth.response;

  const body = await request.json().catch(() => null);
  const status = String(body?.report_status || "");
  if (!STATUSES.has(status)) {
    return NextResponse.json({ error: "지원하지 않는 검토 상태입니다." }, { status: 400 });
  }

  try {
    const now = new Date().toISOString();
    const adminNote = sanitizeText(body?.admin_note, 1000) || null;
    await d1Run(
      `UPDATE pharmacy_badge_reports
       SET report_status = ?, admin_note = ?, reviewed_by = ?, reviewed_at = ?, updated_at = ?
       WHERE id = ?`,
      [status, adminNote, auth.context.email, now, now, params.id]
    );
    const data = await d1First("SELECT * FROM pharmacy_badge_reports WHERE id = ?", [params.id]);
    await writeAdminAudit(auth.context, "badge_report_status_update", "pharmacy_badge_report", params.id, {
      status,
    });
    return NextResponse.json({ report: data });
  } catch (error) {
    return NextResponse.json(
      { error: error instanceof Error ? error.message : "Database update failed" },
      { status: 500 }
    );
  }
}
