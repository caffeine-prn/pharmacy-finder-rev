// frontend/src/app/pharmacy/[id]/page.tsx
import { notFound } from "next/navigation";
import type { Metadata } from "next";
import { d1Query } from "@/lib/d1";
import {
  applyStaffOverrideToPharmacy,
  findNearbyPharmaciesFromCatalog,
  findSigunguFallbackFromCatalog,
  getPharmacyById,
  getStaffOverride,
} from "@/lib/r2Data";
import { PharmacyDetail } from "@/components/pharmacy/PharmacyDetail";
import type { NearbyPharmacy, PharmacyBadgeAssertion } from "@/lib/types";

export const dynamic = "force-dynamic";

interface PageProps {
  params: { id: string };
}

export async function generateMetadata({ params }: PageProps): Promise<Metadata> {
  const data = await getPharmacyById(params.id);

  if (!data) return { title: "약국을 찾을 수 없습니다" };

  return {
    title: `${data.name} - 전국 약국 찾기`,
    description: `${data.name} | ${data.address || ""} | ${data.sido || ""} ${data.sigungu || ""}`,
    openGraph: {
      title: `${data.name} - 전국 약국 찾기`,
      description: `${data.name} 약국 상세 정보 — 주소, 전화번호, 영업시간, 인력정보`,
    },
  };
}

export default async function PharmacyDetailPage({ params }: PageProps) {
  const [basePharmacy, staffOverride, badgeAssertions] = await Promise.all([
    getPharmacyById(params.id),
    getStaffOverride(params.id),
    d1Query<PharmacyBadgeAssertion>(
      `SELECT * FROM pharmacy_badge_assertions
       WHERE pharmacy_id = ? AND assertion_status = 'published'
       ORDER BY confirmed_at DESC`,
      [params.id]
    ).catch(() => [] as PharmacyBadgeAssertion[]),
  ]);

  if (!basePharmacy) {
    notFound();
  }

  const pharmacy = applyStaffOverrideToPharmacy(basePharmacy, staffOverride);

  let nearby: NearbyPharmacy[] = [];
  if (pharmacy.longitude && pharmacy.latitude) {
    nearby = await findNearbyPharmaciesFromCatalog(
      pharmacy.longitude,
      pharmacy.latitude,
      1000,
      pharmacy.id,
      10
    );
  }

  if (nearby.length === 0 && pharmacy.sigungu) {
    nearby = await findSigunguFallbackFromCatalog(pharmacy.sigungu, pharmacy.id, 5);
  }

  return (
    <PharmacyDetail
      pharmacy={pharmacy}
      nearby={nearby}
      badgeAssertions={badgeAssertions}
    />
  );
}
