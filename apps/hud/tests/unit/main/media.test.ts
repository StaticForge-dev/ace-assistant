import {
  linkSync,
  mkdirSync,
  mkdtempSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { byteRange, drivePath, MediaLinks } from "../../../src/main/media";

const dir = mkdtempSync(join(tmpdir(), "ace-media-"));
const cover = join(dir, "01-cover.jpg");
writeFileSync(cover, "0123456789");
const clip = join(dir, "clip.mp4");
writeFileSync(clip, "mp4");

const media = (items: unknown[], extra: Record<string, unknown> = {}) => ({
  id: "app-media",
  type: "media",
  title: "Medien",
  workspace: "content",
  monitor: "os",
  data: { items },
  actions: [],
  ...extra,
});
type Shown = { data: { items: Record<string, unknown>[] } } & Record<
  string,
  unknown
>;
const get = (
  links: MediaLinks,
  src: unknown,
  headers: Record<string, string> = {},
  method = "GET",
) => links.respond(new Request(String(src), { method, headers }));

describe("media links (main process)", () => {
  it("swaps every path for a link and passes only allowed fields — the page never sees a file", () => {
    const links = new MediaLinks();
    const out = links.rewrite(
      media(
        [
          {
            id: "a",
            kind: "image",
            title: "Cover",
            file: cover,
            originalFile: cover,
          },
          { id: "b", kind: "video", title: "Clip", file: clip },
        ],
        { secret: cover },
      ),
    ) as Shown;
    expect(out.data.items).toHaveLength(2);
    for (const item of out.data.items)
      expect(String(item.src)).toMatch(/^ace-media:\/\/f\/[0-9a-f]{32}$/);
    expect(JSON.stringify(out)).not.toContain("ace-media-"); // no part of any path
    expect(out.secret).toBeUndefined();
  });

  it("a malformed media window is dropped, never passed on with its paths", () => {
    expect(
      new MediaLinks().rewrite({
        type: "media",
        data: { items: [{ file: cover }] },
      }),
    ).toBeNull();
  });

  it("accepts only ordinary drive paths", () => {
    expect(drivePath(cover)).not.toBeNull();
    for (const bad of [
      "relativ.jpg",
      "\\\\server\\share\\a.jpg",
      "//server/share/a.jpg",
      "\\\\?\\C:\\a.jpg",
      "C:\\a.dat:stream.jpg", // alternate data stream
      "C:\\ordner.\\a.jpg",
      "C:\\ordner \\a.jpg",
      "C:\\con\\a.jpg",
      "C:\\a\u0007.jpg",
      "C:\\..\\a.jpg",
    ])
      expect(drivePath(bad), bad).toBeNull();
  });

  it("drops files that are no media of their kind", () => {
    const links = new MediaLinks();
    const out = links.rewrite(
      media([
        { id: "b", kind: "image", title: "x", file: join(dir, "start.bat") },
        { id: "c", kind: "video", title: "x", file: cover }, // a picture is no video
        { id: "f", kind: "constructor", title: "x", file: cover },
      ]),
    ) as Shown;
    expect(out.data.items).toEqual([]);
  });

  it("serves exactly the linked file, whole or one range, GET/HEAD only", async () => {
    const links = new MediaLinks();
    const src = (
      links.rewrite(
        media([{ id: "a", kind: "image", title: "x", file: cover }]),
      ) as Shown
    ).data.items[0]!.src;
    const whole = await get(links, src);
    expect(whole.status).toBe(200);
    expect(whole.headers.get("content-type")).toBe("image/jpeg");
    expect(await whole.text()).toBe("0123456789");
    const part = await get(links, src, { Range: "bytes=2-5" });
    expect(part.status).toBe(206);
    expect(part.headers.get("content-range")).toBe("bytes 2-5/10");
    expect(await part.text()).toBe("2345");
    expect((await get(links, src, { Range: "bytes=50-" })).status).toBe(416);
    expect((await get(links, src, {}, "POST")).status).toBe(405);
    const head = await get(links, src, {}, "HEAD");
    expect(head.status).toBe(200);
    expect(await head.text()).toBe("");
    expect((await get(links, `ace-media://f/${"0".repeat(32)}`)).status).toBe(
      404,
    );
  });

  it("parses ranges strictly", () => {
    expect(byteRange(null, 10)).toBeNull();
    expect(byteRange("bytes=-3", 10)).toEqual({ start: 7, end: 9 });
    expect(byteRange("bytes=0-0,5-6", 10)).toBe("bad");
    expect(byteRange("bytes=5-2", 10)).toBe("bad");
  });

  it("closing a window voids its links at once, never another window's", async () => {
    const links = new MediaLinks();
    const mine = (
      links.rewrite(
        media([{ id: "a", kind: "image", title: "x", file: cover }]),
      ) as Shown
    ).data.items[0]!.src;
    const other = (
      links.rewrite(
        media([{ id: "b", kind: "video", title: "y", file: clip }], {
          id: "app-other",
        }),
      ) as Shown
    ).data.items[0]!.src;
    links.close("app-media");
    expect((await get(links, mine)).status).toBe(404);
    expect((await get(links, other)).status).toBe(200);
    links.close(42); // anything but an id is ignored
    links.close("../app-other");
    expect((await get(links, other)).status).toBe(200);
  });

  it("a fresh window voids its old links; a move keeps them; another type drops them", async () => {
    const links = new MediaLinks();
    const first = links.rewrite(
      media([{ id: "a", kind: "image", title: "x", file: cover }]),
    ) as Shown;
    const old = first.data.items[0]!.src;
    const moved = links.rewrite({ ...first, monitor: "side" }) as Shown;
    expect(moved.data.items[0]!.src).toBe(old);
    expect((await get(links, old)).status).toBe(200);
    links.rewrite(media([{ id: "a", kind: "image", title: "x", file: cover }]));
    expect((await get(links, old)).status).toBe(404);
    const again = (
      links.rewrite(
        media([{ id: "a", kind: "image", title: "x", file: cover }]),
      ) as Shown
    ).data.items[0]!.src;
    links.rewrite({ id: "app-media", type: "list", data: { items: [] } });
    expect((await get(links, again)).status).toBe(404);
  });

  it("never serves through a junction or a hard link", async () => {
    const real = join(dir, "real");
    mkdirSync(real);
    writeFileSync(join(real, "b.png"), "png");
    const via = join(dir, "via");
    symlinkSync(real, via, "junction");
    const hard = join(dir, "hard.png");
    linkSync(join(real, "b.png"), hard);
    const links = new MediaLinks();
    const out = links.rewrite(
      media([
        { id: "a", kind: "image", title: "x", file: join(via, "b.png") },
        { id: "b", kind: "image", title: "x", file: hard },
      ]),
    ) as Shown;
    for (const item of out.data.items)
      expect((await get(links, item.src)).status).toBe(404);
  });

  it("leaves every other window alone", () => {
    const list = { id: "app-x", type: "list", data: { items: [] } };
    expect(new MediaLinks().rewrite(list)).toBe(list);
  });
});

describe("media envelope and edge cases (Codex round 2)", () => {
  it("rebuilds actions and scalars — nothing else crosses", () => {
    const out = new MediaLinks().rewrite(
      media([{ id: "a", kind: "image", title: "x", file: cover }], {
        workspace: { file: cover },
        actions: [{ id: "ok", label_de: "OK", file: cover }, { file: cover }],
      }),
    ) as Shown;
    expect(out.workspace).toBe("content");
    expect(out.actions).toEqual([{ id: "ok", label_de: "OK" }]);
  });

  it("refuses device names, also with superscript digits", () => {
    expect(drivePath("C:\media\COM\u00b9.mp4")).toBeNull();
    expect(drivePath("C:\media\lpt3.jpg")).toBeNull();
  });

  it("ignores Range for HEAD and an empty file; answers 405 with Allow", async () => {
    const empty = join(dir, "leer.png");
    writeFileSync(empty, "");
    const links = new MediaLinks();
    const out = links.rewrite(
      media([
        { id: "a", kind: "image", title: "x", file: cover },
        { id: "b", kind: "image", title: "x", file: empty },
      ]),
    ) as Shown;
    const [full, none] = out.data.items.map((i) => i.src);
    expect(
      (await get(links, full, { Range: "bytes=50-" }, "HEAD")).status,
    ).toBe(200);
    expect((await get(links, none, { Range: "bytes=-1" })).status).toBe(200);
    expect((await get(links, full, {}, "PUT")).headers.get("allow")).toBe(
      "GET, HEAD",
    );
  });
});

it("a malformed src never throws and If-Range gets the whole file", async () => {
  const links = new MediaLinks();
  expect(() =>
    links.rewrite(
      media([{ id: "a", kind: "video", title: "x", src: { toString: null } }]),
    ),
  ).not.toThrow();
  const src = (
    links.rewrite(
      media([{ id: "a", kind: "image", title: "x", file: cover }]),
    ) as Shown
  ).data.items[0]!.src;
  expect(
    (await get(links, src, { Range: "bytes=0-1", "If-Range": "x" })).status,
  ).toBe(200);
});
