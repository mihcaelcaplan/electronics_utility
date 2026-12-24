// Draws layers for copper.ts, one at a time: between two it looks whether something newer is wanted.
import { Painter, type FromPainter, type ToPainter } from "./copper";

const painter = new Painter();
const page = self as unknown as { onmessage: (e: MessageEvent<ToPainter>) => void; postMessage(m: unknown, move?: Transferable[]): void };
let turn = 0;

page.onmessage = async ({ data: m }) => {
  if (m.kind !== "draw") return painter.take(m);
  const mine = ++turn;
  for (const j of m.jobs) {
    await new Promise((ok) => setTimeout(ok));
    if (mine !== turn) return;
    const bmp = painter.draw(j.layer, j.pieces, m.cam, m.zones, j.veil);
    page.postMessage({ key: j.key, layer: j.layer, bmp, cam: m.cam } satisfies FromPainter & { cam: unknown }, [bmp]);
  }
};
