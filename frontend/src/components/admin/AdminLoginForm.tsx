"use client";

import { useRouter, useSearchParams } from "next/navigation";
import { useState } from "react";
import { Key, SignIn } from "@phosphor-icons/react";

export function AdminLoginForm() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const [token, setToken] = useState("");
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState<string | null>(searchParams.get("error"));

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    setLoading(true);
    setMessage(null);
    const next = searchParams.get("next") || "/admin/badges";
    const res = await fetch("/api/admin/session", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token }),
    });
    setLoading(false);
    if (!res.ok) {
      const payload = await res.json().catch(() => null);
      setMessage(payload?.error || "로그인에 실패했습니다.");
      return;
    }
    router.push(next.startsWith("/") ? next : "/admin/badges");
    router.refresh();
  }

  return (
    <div className="flex-1 overflow-y-auto bg-zinc-50 px-4 py-10">
      <div className="mx-auto max-w-md rounded-xl border border-zinc-200 bg-white p-6 shadow-sm">
        <div className="mb-6">
          <div className="mb-3 inline-flex h-10 w-10 items-center justify-center rounded-lg bg-emerald-50 text-emerald-700">
            <SignIn size={20} />
          </div>
          <h1 className="text-2xl font-bold text-zinc-900">관리자 로그인</h1>
          <p className="mt-2 text-sm leading-6 text-zinc-500">
            설정된 관리자 토큰으로 로그인하면 7일간 안전하게 세션이 유지됩니다.
          </p>
        </div>
        <form onSubmit={submit} className="space-y-4">
          <label className="block text-sm font-medium text-zinc-700">
            관리자 토큰
            <div className="mt-1 flex h-11 items-center gap-2 rounded-lg border border-zinc-200 px-3 focus-within:border-emerald-400">
              <Key size={17} className="text-zinc-400" />
              <input
                type="password"
                required
                value={token}
                onChange={(event) => setToken(event.target.value)}
                placeholder="관리자 토큰 입력"
                className="min-w-0 flex-1 bg-transparent text-sm outline-none"
              />
            </div>
          </label>
          <button
            type="submit"
            disabled={loading}
            className="flex h-11 w-full items-center justify-center rounded-lg bg-zinc-900 text-sm font-semibold text-white transition hover:bg-zinc-700 disabled:opacity-50"
          >
            {loading ? "확인 중" : "로그인"}
          </button>
        </form>
        {message && (
          <p className="mt-4 rounded-lg bg-zinc-50 px-3 py-2 text-sm text-zinc-600">
            {message}
          </p>
        )}
      </div>
    </div>
  );
}
