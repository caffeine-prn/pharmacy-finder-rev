import { NextRequest, NextResponse } from "next/server";
import { randomUUID } from "crypto";
import { d1First, d1Run } from "@/lib/d1";
import { requireAdmin, writeAdminAudit } from "@/lib/adminAuth";
import {
  isCommunityBadgeType,
  publicBadgeLabel,
  sanitizeText,
} from "@/lib/badges";

export async function POST(request: NextRequest) {
  const auth = await requireAdmin(request, "reviewer");
  if ("response" in auth) return auth.response;

  const body = await request.json().catch(() => null);
  const pharmacyId = sanitizeText(body?.pharmacy_id, 80);
  const badgeType = body?.badge_type;
  if (!pharmacyId || !isCommunityBadgeType(badgeType)) {
    return NextResponse.json({ error: "약국과 배지 유형을 확인해 주세요." }, { status: 400 });
  }

  try {
    const now = new Date().toISOString();
    const id = randomUUID();
    const assertionStatus = body?.assertion_status === "hidden" ? "hidden" : "published";
    const confidence = sanitizeText(body?.confidence, 40) || "admin_reviewed";
    const label = sanitizeText(body?.label, 80) || publicBadgeLabel(badgeType);
    const publicNote =
      sanitizeText(body?.public_note, 500) ||
      "공식 HIRA 인력정보와 별개로, 현장 제보가 관리자 검토를 거쳐 표시된 항목입니다.";
    const evidenceSummary = sanitizeText(body?.evidence_summary, 1000) || null;
    const reportCount = Number.isFinite(Number(body?.report_count)) ? Number(body?.report_count) : 1;

    await d1Run(
      `INSERT INTO pharmacy_badge_assertions
         (id, pharmacy_id, badge_type, assertion_status, confidence, label, public_note,
          evidence_summary, report_count, confirmed_at, created_at, updated_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
       ON CONFLICT(pharmacy_id, badge_type) DO UPDATE SET
         assertion_status = excluded.assertion_status,
         confidence = excluded.confidence,
         label = excluded.label,
         public_note = excluded.public_note,
         evidence_summary = excluded.evidence_summary,
         report_count = excluded.report_count,
         confirmed_at = excluded.confirmed_at,
         updated_at = excluded.updated_at`,
      [
        id,
        pharmacyId,
        badgeType,
        assertionStatus,
        confidence,
        label,
        publicNote,
        evidenceSummary,
        reportCount,
        now,
        now,
        now,
      ]
    );

    const data = await d1First<{ id?: string }>(
      "SELECT * FROM pharmacy_badge_assertions WHERE pharmacy_id = ? AND badge_type = ?",
      [pharmacyId, badgeType]
    );

    await writeAdminAudit(
      auth.context,
      "badge_assertion_publish",
      "pharmacy_badge_assertion",
      data?.id || `${pharmacyId}:${badgeType}`,
      {
        pharmacy_id: pharmacyId,
        badge_type: badgeType,
        assertion_status: assertionStatus,
      }
    );
    return NextResponse.json({ assertion: data });
  } catch (error) {
    return NextResponse.json(
      { error: error instanceof Error ? error.message : "Database update failed" },
      { status: 500 }
    );
  }
}
