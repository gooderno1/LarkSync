import { useCallback, useEffect, useState } from "react";
import type { SyncLogEntry } from "../types";

const MAX_ENTRIES = 500;

export function useWebSocketLog(accountId: string, enabled = true) {
  const [entries, setEntries] = useState<SyncLogEntry[]>([]);
  const [status, setStatus] = useState<"connecting" | "connected" | "disconnected">(
    "disconnected"
  );

  useEffect(() => {
    setEntries([]);
    setStatus("disconnected");
    if (!enabled || !accountId) return;

    let socket: WebSocket | undefined;
    let retry: ReturnType<typeof setTimeout> | undefined;
    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${protocol}//${window.location.host}/ws/events?account_id=${encodeURIComponent(accountId)}`;

    function reconnect() {
      setStatus("disconnected");
      retry = setTimeout(connect, 5000);
    }

    function connect() {
      setStatus("connecting");
      try {
        socket = new WebSocket(url);
      } catch {
        reconnect();
        return;
      }
      socket.onopen = () => setStatus("connected");
      socket.onclose = reconnect;
      socket.onmessage = (event) => {
        try {
          const data = JSON.parse(event.data) as SyncLogEntry;
          if (data.account_id && data.account_id !== accountId) return;
          setEntries((prev) => [data, ...prev].slice(0, MAX_ENTRIES));
        } catch {
          // Ignore malformed messages.
        }
      };
    }

    connect();
    return () => {
      clearTimeout(retry);
      if (socket) {
        socket.onopen = null;
        socket.onmessage = null;
        socket.onclose = null;
        socket.close();
      }
    };
  }, [accountId, enabled]);

  const clearEntries = useCallback(() => setEntries([]), []);
  return { entries, status, clearEntries };
}
