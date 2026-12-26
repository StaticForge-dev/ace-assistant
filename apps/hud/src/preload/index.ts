/**
 * The whole bridge between renderer and main (PLAN §11): a handful of validated calls, no Node, no raw
 * ipcRenderer, no tokens. Anything the renderer should not be able to do is simply not here.
 */
import { contextBridge, ipcRenderer, type IpcRendererEvent } from "electron";
import { IPC, VIEWS, type View } from "../shared/ipc";
import type { AceApi, AceEvent } from "./api";

const requested = new URLSearchParams(window.location.search).get("view");
const view: View = VIEWS.includes(requested as View)
  ? (requested as View)
  : "os";

const api: AceApi = {
  view,
  voice: Object.freeze({
    offer: (offer: { sdp: string; type: "offer" }) =>
      ipcRenderer.invoke(IPC.voiceOffer, {
        sdp: String(offer?.sdp ?? ""),
        type: offer?.type,
      }),
    wake: () => ipcRenderer.invoke(IPC.voiceWake) as Promise<void>,
    sleep: () => ipcRenderer.invoke(IPC.voiceSleep) as Promise<void>,
    setPrivate: (on: boolean) =>
      ipcRenderer.invoke(IPC.voicePrivate, on === true) as Promise<boolean>,
  }),
  decideApproval: (id: string, decision: "approved" | "denied") =>
    ipcRenderer.invoke(IPC.approvalDecide, String(id), decision) as Promise<
      string | null
    >,
  openApp: (app: string) =>
    ipcRenderer.invoke(IPC.openApp, String(app)) as Promise<string | null>,
  brainGraph: () => ipcRenderer.invoke(IPC.brainGraph) as Promise<boolean>,
  windowAction: (
    windowId: string,
    actionId: string,
    values?: Record<string, string | number | boolean>,
  ) =>
    ipcRenderer.invoke(
      IPC.windowAction,
      String(windowId),
      String(actionId),
      values, // main checks the shape itself (main/formValues.ts)
    ) as Promise<string | null>,
  setSideOccupied: (on: boolean) =>
    ipcRenderer.send(IPC.sideOccupied, on === true),
  moveWindow: (windowId: string, edge: "left" | "right" | null) =>
    ipcRenderer.invoke(
      IPC.windowMove,
      String(windowId),
      edge === "left" || edge === "right" ? edge : null,
    ) as Promise<string | null>,
  showBrowser: (request: {
    id: string;
    url: string;
    fragment?: string;
    rect: { x: number; y: number; w: number; h: number } | null;
  }) =>
    ipcRenderer.invoke(IPC.browserView, {
      id: String(request?.id ?? ""),
      url: String(request?.url ?? ""),
      fragment:
        request?.fragment === undefined ? undefined : String(request.fragment),
      rect: request?.rect ?? null,
    }) as Promise<string | null>,
  closeBrowser: (id: string) =>
    ipcRenderer.invoke(IPC.browserView, {
      id: String(id),
      close: true,
    }) as Promise<string | null>,
  // passed as given: main checks the types itself and drops anything that is not a known state + 0..1 level
  reportVoice: (state: string, level: number, muted: boolean) =>
    ipcRenderer.send(IPC.voiceStatus, state, level, muted),
  windowClosed: (id: string) => ipcRenderer.send(IPC.windowClosed, String(id)),
  minimize: () => ipcRenderer.send(IPC.windowState, "minimize"),
  restore: () => ipcRenderer.send(IPC.windowState, "restore"),
  setOverlayInteractive: (on: boolean) =>
    ipcRenderer.send(IPC.overlayInteractive, on === true),
  onEvent: (listener: (event: AceEvent) => void) => {
    const handler = (_event: IpcRendererEvent, payload: AceEvent) =>
      listener(payload);
    ipcRenderer.on(IPC.event, handler);
    ipcRenderer.send(IPC.ready); // main now delivers what arrived while this page was loading
    return () => ipcRenderer.removeListener(IPC.event, handler);
  },
};

contextBridge.exposeInMainWorld("ace", Object.freeze(api));
