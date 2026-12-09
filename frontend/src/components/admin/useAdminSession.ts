"use client";

import { useCallback, useEffect, useState } from "react";

export function useAdminSession() {
  const [email, setEmail] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let alive = true;
    fetch("/api/admin/session", { cache: "no-store" })
      .then((res) => (res.ok ? res.json() : { authenticated: false, email: null }))
      .then((data: { authenticated?: boolean; email?: string | null }) => {
        if (!alive) return;
        setEmail(data.authenticated ? data.email || "admin" : null);
        setLoading(false);
      })
      .catch(() => {
        if (!alive) return;
        setEmail(null);
        setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, []);

  const authHeaders = useCallback((): Record<string, string> => ({}), []);

  return {
    session: email ? { email } : null,
    loading,
    email,
    authHeaders,
  };
}
