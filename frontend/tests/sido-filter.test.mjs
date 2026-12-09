import { expect, test } from "bun:test";
import {
  GWANGJU_SIGUNGU,
  MERGED_JEONNAM_GWANGJU_SIDO,
  applySidoFilter,
  matchesSidoFilter,
} from "../src/lib/sido";

test("matchesSidoFilter separates 광주 5 districts and 전남 counties inside 전남광주통합특별시", () => {
  for (const gu of GWANGJU_SIGUNGU) {
    expect(matchesSidoFilter(MERGED_JEONNAM_GWANGJU_SIDO, gu, "광주")).toBe(true);
    expect(matchesSidoFilter(MERGED_JEONNAM_GWANGJU_SIDO, gu, "전남")).toBe(false);
  }

  for (const city of ["여수시", "목포시", "순천시", "나주시", "완도군", "화순군"]) {
    expect(matchesSidoFilter(MERGED_JEONNAM_GWANGJU_SIDO, city, "전남")).toBe(true);
    expect(matchesSidoFilter(MERGED_JEONNAM_GWANGJU_SIDO, city, "광주")).toBe(false);
  }

  expect(matchesSidoFilter("광주", "북구", "광주")).toBe(true);
  expect(matchesSidoFilter("전남", "여수시", "전남")).toBe(true);
  expect(matchesSidoFilter("서울", "강남구", "서울")).toBe(true);
  expect(matchesSidoFilter("서울", "강남구", "광주")).toBe(false);
  expect(matchesSidoFilter("서울", "강남구", "")).toBe(true);
});

test("applySidoFilter builds non-OR queries for 광주, 전남, and regular sidos", () => {
  const createStub = () => {
    const calls = [];
    const stub = {
      calls,
      eq(col, val) {
        calls.push(["eq", col, val]);
        return stub;
      },
      in(col, vals) {
        calls.push(["in", col, vals]);
        return stub;
      },
      not(col, op, val) {
        calls.push(["not", col, op, val]);
        return stub;
      },
    };
    return stub;
  };

  const gj = createStub();
  applySidoFilter(gj, "광주");
  expect(gj.calls).toEqual([
    ["in", "sido", ["광주", MERGED_JEONNAM_GWANGJU_SIDO]],
    ["in", "sigungu", ["동구", "서구", "남구", "북구", "광산구"]],
  ]);

  const jn = createStub();
  applySidoFilter(jn, "전남");
  expect(jn.calls).toEqual([
    ["in", "sido", ["전남", MERGED_JEONNAM_GWANGJU_SIDO]],
    ["not", "sigungu", "in", '("동구","서구","남구","북구","광산구")'],
  ]);

  const seoul = createStub();
  applySidoFilter(seoul, "서울");
  expect(seoul.calls).toEqual([["eq", "sido", "서울"]]);
});
