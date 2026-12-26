import type { MediaData } from "../schemas";
import { EmptyState } from "./EmptyState";

/**
 * Pictures, clips and audio Ace made (PLAN §6 media). Every `src` is an `ace-media://` link the main process
 * issued for a file the desktop named — the schema accepts no other address (no web, file, data or blob).
 */
export function MediaView({ data }: { data: MediaData }) {
  if (data.items.length === 0)
    return (
      <EmptyState
        title="Noch keine Medien"
        hint={data.empty_text ?? "Ace hat hier noch nichts zum Ansehen."}
      />
    );
  return (
    <ul className="ace-media">
      {data.items.map((item) => (
        <li key={item.id} className="ace-media__item" data-kind={item.kind}>
          {item.kind === "image" && (
            <img
              className="ace-media__view"
              src={item.src}
              alt={item.title}
              loading="lazy"
            />
          )}
          {item.kind === "video" && (
            <video
              className="ace-media__view"
              src={item.src}
              controls
              preload="metadata"
            />
          )}
          {item.kind === "audio" && (
            <audio
              className="ace-media__audio"
              src={item.src}
              controls
              preload="metadata"
            />
          )}
          <div className="ace-media__text">
            <div className="ace-media__title">{item.title}</div>
            {item.caption && (
              <div className="ace-media__caption">{item.caption}</div>
            )}
          </div>
        </li>
      ))}
    </ul>
  );
}
