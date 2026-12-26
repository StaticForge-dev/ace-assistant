import type { ValidWindow } from "../validate";
import type { ActionHandler } from "../WindowFrame";
import { BrowserFrame } from "./BrowserView";
import { CalendarView } from "./CalendarView";
import { CanvasView } from "./CanvasView";
import { ChartView } from "./ChartView";
import { FormView } from "./FormView";
import { ListView } from "./ListView";
import { MediaView } from "./MediaView";
import { LogView } from "./LogView";
import { MarkdownView } from "./MarkdownView";
import { StatsView } from "./StatsView";
import { TableView } from "./TableView";

/** Types whose renderer manages its own scrolling/padding. */
export function isFlush(type: ValidWindow["type"]): boolean {
  return (
    type === "table" || type === "chart" || type === "log" || type === "browser"
  );
}

export function WindowBody({
  win,
  onAction,
}: {
  win: ValidWindow;
  onAction?: ActionHandler;
}) {
  switch (win.type) {
    case "stats":
      return <StatsView data={win.data} />;
    case "list":
      return (
        <ListView
          data={win.data}
          onOpen={
            onAction
              ? (id, title) =>
                  onAction(win.id, { id, label_de: title.slice(0, 80) })
              : undefined
          }
        />
      );
    case "table":
      return <TableView data={win.data} />;
    case "chart":
      return <ChartView data={win.data} />;
    case "log":
      return <LogView data={win.data} />;
    case "markdown":
      return <MarkdownView data={win.data} />;
    case "calendar":
      return <CalendarView data={win.data} />;
    case "browser":
      return <BrowserFrame win={win} />;
    case "form":
      return <FormView windowId={win.id} data={win.data} />;
    case "canvas":
      return <CanvasView data={win.data} />;
    case "media":
      return <MediaView data={win.data} />;
  }
}
