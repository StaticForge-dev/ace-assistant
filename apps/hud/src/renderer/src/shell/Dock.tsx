/**
 * Dock (PLAN §11): the standard apps that exist today. Each button asks the desktop, which answers with a real
 * window (or a toast if something fails). Without a desktop connection the buttons say why they are off.
 */
import { useEffect, useState } from "react";
import {
  APPS,
  dockSide,
  type AppId,
  type DockSide,
} from "../../../shared/apps";
import { useHud } from "../state/hud";
import { useWindowStore } from "../windows/store";

const WAIT_MS = 15_000;

function Icon({ app }: { app: AppId }) {
  const common = {
    width: 22,
    height: 22,
    viewBox: "0 0 24 24",
    fill: "none",
    stroke: "currentColor",
    strokeWidth: 1.6,
    strokeLinecap: "round" as const,
    strokeLinejoin: "round" as const,
    "aria-hidden": true,
  };
  switch (app) {
    case "setup":
      return (
        <svg {...common}>
          <path d="M4 7h10M18 7h2M4 17h2M10 17h10" />
          <circle cx="16" cy="7" r="2" />
          <circle cx="8" cy="17" r="2" />
        </svg>
      );
    case "calendar":
      return (
        <svg {...common}>
          <rect x="3.5" y="5" width="17" height="15" rx="2" />
          <path d="M3.5 9.5h17M8 3v4M16 3v4" />
          <circle cx="12" cy="14.5" r="1.2" fill="currentColor" stroke="none" />
        </svg>
      );
    case "mail":
      return (
        <svg {...common}>
          <rect x="3" y="5.5" width="18" height="13" rx="2" />
          <path d="M3.5 7l8.5 6 8.5-6" />
        </svg>
      );
    case "revenue":
      return (
        <svg {...common}>
          <path d="M4 19h16M7 16v-4M12 16V8M17 16v-6" />
        </svg>
      );
    case "crm":
      return (
        <svg {...common}>
          <circle cx="9" cy="8" r="3" />
          <path d="M3.5 19a5.5 5.5 0 0 1 11 0" />
          <path d="M16 11h5M18.5 8.5v5" />
        </svg>
      );
    case "videos":
      return (
        <svg {...common}>
          <path d="M4 18l5-6 4 3 7-8" />
          <path d="M15 7h5v5" />
        </svg>
      );
    case "content":
      return (
        <svg {...common}>
          <rect x="3" y="5" width="18" height="14" rx="2" />
          <path d="M10 9.5v5l4.5-2.5z" />
        </svg>
      );
    case "trading":
      return (
        <svg {...common}>
          <path d="M6 4v16M6 8h-2v6h2M12 6v12M12 9h-2v5h2M18 5v14M18 7h-2v8h2" />
        </svg>
      );
    case "connectors":
      return (
        <svg {...common}>
          <path d="M9 7V3M15 7V3M7 7h10v4a5 5 0 0 1-10 0V7zM12 16v5" />
        </svg>
      );
    case "shop":
      return (
        <svg {...common}>
          <path d="M4 8h16l-1.5 11a2 2 0 0 1-2 1.7H7.5a2 2 0 0 1-2-1.7L4 8z" />
          <path d="M9 8V6.5a3 3 0 0 1 6 0V8" />
        </svg>
      );
    case "news":
      return (
        <svg {...common}>
          <rect x="3" y="5" width="14" height="14" rx="2" />
          <path d="M17 9h4v8a2 2 0 0 1-2 2H6M6.5 9h7M6.5 12.5h7M6.5 16h4" />
        </svg>
      );
    case "activity":
      return (
        <svg {...common}>
          <path d="M3 12h4l3-7 4 14 3-7h4" />
        </svg>
      );
    case "review":
      return (
        <svg {...common}>
          <path d="M4 20V10M10 20V4M16 20v-7M22 20H2" />
        </svg>
      );
    case "agents":
      return (
        <svg {...common}>
          <circle cx="12" cy="7" r="2.5" />
          <circle cx="5.5" cy="17" r="2.5" />
          <circle cx="18.5" cy="17" r="2.5" />
          <path d="M10.8 9.2 6.8 14.8M13.2 9.2l4 5.6M8 17h8" />
        </svg>
      );
    case "memory":
      return (
        <svg {...common}>
          <path d="M12 4a5 5 0 0 0-5 5v1a4 4 0 0 0 0 8h1M12 4a5 5 0 0 1 5 5v1a4 4 0 0 1 0 8h-1M12 4v16" />
        </svg>
      );
    case "system":
      return (
        <svg {...common}>
          <circle cx="12" cy="12" r="3" />
          <path d="M12 3v2.5M12 18.5V21M3 12h2.5M18.5 12H21M5.6 5.6l1.8 1.8M16.6 16.6l1.8 1.8M5.6 18.4l1.8-1.8M16.6 7.4l1.8-1.8" />
        </svg>
      );
    case "projects":
      return (
        <svg {...common}>
          <path d="M9 4h6v3H9z" />
          <path d="M7 5.5H5.5A1.5 1.5 0 0 0 4 7v12.5A1.5 1.5 0 0 0 5.5 21h13a1.5 1.5 0 0 0 1.5-1.5V7a1.5 1.5 0 0 0-1.5-1.5H17" />
          <path d="m8 13 2.5 2.5L16 10" />
        </svg>
      );
    case "dev":
      return (
        <svg {...common}>
          <path d="m8 8-4 4 4 4M16 8l4 4-4 4M13.5 5l-3 14" />
        </svg>
      );
    case "jobs":
      return (
        <svg {...common}>
          <rect x="4" y="4" width="16" height="4" rx="1" />
          <rect x="4" y="10" width="16" height="4" rx="1" />
          <rect x="4" y="16" width="10" height="4" rx="1" />
        </svg>
      );
    case "audit":
      return (
        <svg {...common}>
          <path d="M12 3 5 6v5c0 4.4 3 8.3 7 9.5 4-1.2 7-5.1 7-9.5V6l-7-3Z" />
          <path d="m9 12 2 2 4-4" />
        </svg>
      );
  }
}

/** Opens a standard app; returns a German problem or null. */
export async function openApp(app: AppId): Promise<string | null> {
  if (!window.ace) return "Nur im Ace-HUD verfügbar";
  try {
    return await window.ace.openApp(app);
  } catch {
    return "App konnte nicht angefragt werden";
  }
}

export function Dock({
  revealed,
  side,
}: {
  revealed: boolean;
  side: DockSide;
}) {
  const desktop = useHud((s) => s.desktop);
  const [waiting, setWaiting] = useState<AppId | null>(null);
  const [problem, setProblem] = useState("");
  const openIds = useWindowStore((s) =>
    s.windows.map((w) => w.window.id).join(" "),
  );

  // the window arrived (or took too long): stop the waiting pulse
  useEffect(() => {
    if (!waiting) return;
    if (openIds.split(" ").includes(`app-${waiting}`)) {
      setWaiting(null);
      return;
    }
    const t = setTimeout(() => setWaiting(null), WAIT_MS);
    return () => clearTimeout(t);
  }, [openIds, waiting]);

  const launch = async (app: AppId) => {
    setProblem("");
    setWaiting(app);
    const reason = await openApp(app);
    if (reason) {
      setWaiting(null);
      setProblem(reason);
    }
  };

  return (
    <nav
      className={`dock dock--${side} reveal${revealed ? " is-in" : ""}`}
      aria-label={side === "left" ? "Apps: Dein Tag" : "Apps: Ace"}
    >
      {APPS.filter((app) => dockSide(app.id) === side).map((app) => (
        <button
          key={app.id}
          className="dock__app"
          data-app={app.id}
          data-waiting={waiting === app.id}
          data-open={openIds.split(" ").includes(`app-${app.id}`)}
          disabled={!desktop.connected}
          title={desktop.connected ? app.hint : desktop.reason}
          onClick={() => void launch(app.id)}
        >
          <Icon app={app.id} />
          <span className="dock__label">{app.label}</span>
        </button>
      ))}
      {problem && (
        <p className="dock__problem" role="alert">
          {problem}
        </p>
      )}
    </nav>
  );
}
