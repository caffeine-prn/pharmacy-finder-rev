// frontend/src/app/pharmacy/[id]/page.tsx
import { notFound } from "next/navigation";
import type { Metadata } from "next";
import { d1First, d1Query, findNearbyPharmacies, normalizePharmacyRow } from "@/lib/d1";
import { PharmacyDetail } from "@/components/pharmacy/PharmacyDetail";
import type { Pharmacy, NearbyPharmacy, PharmacyBadgeAssertion } from "@/lib/types";

export const dynamic = "force-dynamic";

interface PageProps {
  params: { id: string };
}

export async function generateMetadata({ params }: PageProps): Promise<Metadata> {
  const data = await d1First<{
    name: string;
    address: string | null;
    sido: string | null;
    sigungu: string | null;
  }>("SELECT name, address, sido, sigungu FROM pharmacies WHERE id = ?", [params.id]);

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
  const rawPharmacy = await d1First<Record<string, unknown>>(
    "SELECT * FROM pharmacies WHERE id = ?",
    [params.id]
  );

  if (!rawPharmacy) {
    notFound();
  }

  const pharmacy = normalizePharmacyRow(rawPharmacy) as Pharmacy;

  let nearby: NearbyPharmacy[] = [];
  if (pharmacy.longitude && pharmacy.latitude) {
    nearby = await findNearbyPharmacies(
      pharmacy.longitude,
      pharmacy.latitude,
      1000,
      pharmacy.id,
      10
    );
  }

  if (nearby.length === 0 && pharmacy.sigungu) {
    const sigunguData = await d1Query<{
      id: string;
      name: string;
      longitude: number | null;
      latitude: number | null;
    }>(
      `SELECT id, name, longitude, latitude
       FROM pharmacies
       WHERE sigungu = ?
         AND business_status = '영업/정상'
         AND mois_closed_date IS NULL
         AND id != ?
       LIMIT 5`,
      [pharmacy.sigungu, pharmacy.id]
    );

    nearby = sigunguData.map((p) => ({
      id: p.id,
      name: p.name,
      longitude: p.longitude ?? 0,
      latitude: p.latitude ?? 0,
      distance_m: 0,
    }));
  }

  const badgeAssertions = await d1Query<PharmacyBadgeAssertion>(
    `SELECT * FROM pharmacy_badge_assertions
     WHERE pharmacy_id = ? AND assertion_status = 'published'
     ORDER BY confirmed_at DESC`,
    [pharmacy.id]
  );

  return (
    <PharmacyDetail
      pharmacy={pharmacy}
      nearby={nearby}
      badgeAssertions={badgeAssertions}
    />
  );
}
