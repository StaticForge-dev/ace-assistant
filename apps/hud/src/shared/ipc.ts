/** IPC channel names shared by main and preload — the ONLY channels the renderer can reach. */
export const IPC = {
  voiceOffer: "ace:voice-offer",
  voiceWake: "ace:voice-wake",
  voiceSleep: "ace:voice-sleep",
  voicePrivate: "ace:voice-private",
  overlayInteractive: "ace:overlay-interactive",
  approvalDecide: "ace:approval-decide",
  openApp: "ace:open-app",
  brainGraph: "ace:brain-graph",
  windowAction: "ace:window-action",
  windowMove: "ace:window-move",
  sideOccupied: "ace:side-occupied",
  windowState: "ace:window-state",
  windowClosed: "ace:window-closed",
  voiceStatus: "ace:voice-status",
  browserView: "ace:browser-view",
  event: "ace:event",
  ready: "ace:ready",
} as const;

export type View = "os" | "side" | "overlay";

export const VIEWS: readonly View[] = ["os", "side", "overlay"];
