import { NextRequest, NextResponse } from "next/server";
import { createHash, randomUUID } from "crypto";
import { d1First, d1Run } from "@/lib/d1";
import { isCommunityBadgeType, isEvidenceType, sanitizeText } from "@/lib/badges";

function hashIp(value: string | null) {
  if (!value) return null;
  const salt = process.env.REPORT_IP_HASH_SALT || process.env.ADMIN_BADGE_TOKEN || "";
  return createHash("sha256").update(`${salt}:${value}`).digest("hex");
}

export async function POST(
  request: NextRequest,
  { params }: { params: { id: string } }
) {
  const body = await request.json().catch(() => null);

  const badgeType = body?.badge_type;
  const evidenceType = body?.evidence_type || "other";
  const description = sanitizeText(body?.description, 2000);
  const reporterContact = sanitizeText(body?.reporter_contact, 200);

  if (!isCommunityBadgeType(badgeType)) {
    return NextResponse.json({ error: "지원하지 않는 제보 유형입니다." }, { status: 400 });
  }
  if (!isEvidenceType(evidenceType)) {
    return NextResponse.json({ error: "지원하지 않는 근거 유형입니다." }, { status: 400 });
  }
  if (description.length < 5) {
    return NextResponse.json({ error: "제보 내용은 5자 이상 입력해 주세요." }, { status: 400 });
  }

  try {
    const pharmacy = await d1First<{ id: string }>(
      "SELECT id FROM pharmacies WHERE id = ?",
      [params.id]
    );
    if (!pharmacy) {
      return NextResponse.json({ error: "약국을 찾을 수 없습니다." }, { status: 404 });
    }

    const id = randomUUID();
    const now = new Date().toISOString();
    const forwardedFor = request.headers.get("x-forwarded-for")?.split(",")[0]?.trim() || null;

    await d1Run(
      `INSERT INTO pharmacy_badge_reports
         (id, pharmacy_id, badge_type, report_status, evidence_type, description,
          reporter_contact, reporter_ip_hash, user_agent, created_at, updated_at)
       VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?)`,
      [
        id,
        params.id,
        badgeType,
        evidenceType,
        description,
        reporterContact || null,
        hashIp(forwardedFor),
        sanitizeText(request.headers.get("user-agent"), 500) || null,
        now,
        now,
      ]
    );

    return NextResponse.json(
      { ok: true, report: { id, report_status: "pending", created_at: now } },
      { status: 201 }
    );
  } catch (error) {
    return NextResponse.json(
      { error: error instanceof Error ? error.message : "제보 저장에 실패했습니다." },
      { status: 500 }
    );
  }
}
