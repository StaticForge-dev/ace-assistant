// Cross-language contract helper, driven by tests/contract/test_protocol.py. All inputs are raw JSON
// texts, so number spellings such as 1.0 or 1e0 reach JSON.parse exactly as Python saw them.
// stdin  {valid, invalid, differential, canonical: string[]}
// stdout {parsed, rejected, accepted, canonical, hashes, eventHashes, generated}
import {
  Envelope,
  canonicalJson,
  eventHash,
  sha256Hex,
  utcNow,
} from "../src/index.ts";

type Input = {
  valid: string[];
  invalid: string[];
  differential: string[];
  canonical: string[];
};

const chunks: Buffer[] = [];
for await (const chunk of process.stdin) chunks.push(chunk as Buffer);
const input = JSON.parse(Buffer.concat(chunks).toString("utf8")) as Input;

const accepts = (text: string): boolean =>
  Envelope.safeParse(JSON.parse(text)).success;

const parsed = input.valid.map((text) => Envelope.parse(JSON.parse(text)));
const rejected = input.invalid.map((text) => !accepts(text));
const accepted = input.differential.map(accepts);
const canonical = input.canonical.map((text) =>
  canonicalJson(JSON.parse(text)),
);
const hashes = await Promise.all(canonical.map(sha256Hex));
const eventHashes = await Promise.all(
  parsed
    .filter((envelope) => envelope.kind === "event")
    .map((envelope) => eventHash(envelope.payload)),
);
const generated = Envelope.parse({
  v: "1.0.0",
  id: "ts-generated-1",
  session_id: "sess-ts",
  seq: 1,
  ts: utcNow(),
  correlation_id: null,
  sender_device: "hud",
  recipient_device: "desktop-noah",
  kind: "ack",
  payload: { session_id: "sess-py", acked_seq: 0 },
  ack_required: false,
});

process.stdout.write(
  JSON.stringify({
    parsed,
    rejected,
    accepted,
    canonical,
    hashes,
    eventHashes,
    generated,
  }),
);
