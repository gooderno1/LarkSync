// @vitest-environment jsdom
import { act, renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { useWebSocketLog } from "./useWebSocketLog";

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("reconnects only for the active subscription and stops on unmount", () => {
  vi.useFakeTimers();
  const sockets: Socket[] = [];
  class Socket {
    onclose: (() => void) | null = null;
    constructor(readonly url: string) { sockets.push(this); }
    close() { setTimeout(() => this.onclose?.(), 0); }
  }
  vi.stubGlobal("WebSocket", Socket);
  const hook = renderHook(({ id }) => useWebSocketLog(id), { initialProps: { id: "A" } });
  hook.rerender({ id: "B" });
  act(() => vi.advanceTimersByTime(6000));
  expect(sockets.map(socket => new URL(socket.url).searchParams.get("account_id"))).toEqual(["A", "B"]);
  act(() => { sockets[1].close(); vi.advanceTimersByTime(6000); });
  expect(sockets).toHaveLength(3);
  hook.unmount();
  act(() => vi.advanceTimersByTime(6000));
  expect(sockets).toHaveLength(3);
});
