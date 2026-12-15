// Drives the REAL server.ts against a stub Radicale: the clash question's Replace,
// its undo, and the Skipped note's Add all anyway / OK. Run by tests/run.sh inside
// the afterimage image (bun is not on the host).
//
// Every case is a way an event could be lost, from the 2026-11-26 review: Replace must
// add before it deletes, refuse an edited target, and be undoable; Add all anyway
// must reach records already filed as duplicates.
import { mkdirSync, writeFileSync, readFileSync, existsSync } from "node:fs";

const DATA = "/tmp/spool";
const ID = "22222222-2222-2222-2222-222222222222";
const G1 = "33333333-3333-3333-3333-333333333333";
const G2 = "44444444-4444-4444-4444-444444444444";
const OLD = "/carrein/gen/old-event.ics";
const items = new Map<string, string>();
const etags = new Map<string, string>();
let failPut = false, failDelete = 0;
let n = 0;
const stub = Bun.serve({
  port: 5997,
  async fetch(req) {
    const k = decodeURIComponent(new URL(req.url).pathname);
    if (req.method === "GET") {
      return items.has(k) ? new Response(items.get(k), { headers: { etag: etags.get(k)! } }) : new Response("", { status: 404 });
    }
    if (req.method === "PUT") {
      if (failPut) return new Response("", { status: 500 });
      if (req.headers.get("if-none-match") === "*" && items.has(k)) return new Response("", { status: 412 });
      const had = items.has(k); items.set(k, await req.text()); etags.set(k, `"e${++n}"`);
      return new Response("", { status: had ? 204 : 201 });
    }
    if (req.method === "DELETE") {
      if (failDelete) return new Response("", { status: failDelete });
      const m = req.headers.get("if-match");
      if (m && items.has(k) && etags.get(k) !== m) return new Response("", { status: 412 });
      const had = items.delete(k); return new Response("", { status: had ? 204 : 404 });
    }
    return new Response("", { status: 405 });
  },
});
process.env.CAPTURE_DATA = DATA; process.env.RADICALE_URL = "http://127.0.0.1:5997";
process.env.CAL_GENERAL = "gen"; process.env.CAPTURE_PORT = "5996"; process.env.NTFY_URL = "";
process.env.HITOME_DAV_B64 = "x";
await import("/app/src/server.ts");

let pass = 0, fail = 0;
const check = (name: string, got: unknown, want: unknown) => {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  ok ? pass++ : fail++; console.log(`  ${ok ? "ok  " : "FAIL"}  ${name}${ok ? "" : `\n     want ${JSON.stringify(want)}\n     got  ${JSON.stringify(got)}`}`);
};
const tap = async (id: string, act: string) =>
  (await fetch(`http://127.0.0.1:5996/afterimage/${id}/${act}`, { method: "POST", headers: { "x-afterimage": "1" } })).status;
const newHref = (id: string) => `/carrein/gen/${id}.ics`;
const outcome = (id: string) => JSON.parse(readFileSync(`${DATA}/archive/${id}/decision.json`, "utf8")).outcome;
const pendingHas = (id: string) => existsSync(`${DATA}/pending/${id}`);

const record = (id: string, extra: Record<string, string>) => {
  const r = `${DATA}/pending/${id}`; mkdirSync(r, { recursive: true });
  writeFileSync(`${r}/proposal.json`, '{"calendar":"general"}');
  writeFileSync(`${r}/event.ics`, `NEW-${id.slice(0, 2)}`);
  for (const [f, v] of Object.entries(extra)) writeFileSync(`${r}/${f}`, v);
};
const reset = (replaceTarget = true) => {
  items.clear(); etags.clear(); failPut = false; failDelete = 0;
  Bun.spawnSync(["rm", "-rf", `${DATA}/pending`, `${DATA}/archive`]);
  for (const d of ["pending", "archive", "incoming"]) mkdirSync(`${DATA}/${d}`, { recursive: true });
  items.set(OLD, "OLD"); etags.set(OLD, '"e0"');
  record(ID, { "clash.json": JSON.stringify({
    verdict: "clash", existing: [{ summary: "Team call" }],
    replace: replaceTarget ? { path: OLD, etag: '"e0"', summary: "Team call" } : null }) });
};

// --- Replace -----------------------------------------------------------------------
reset();
check("replace: 200", await tap(ID, "replace"), 200);
check("replace: new event in, old event gone", [items.get(newHref(ID)), items.has(OLD)], ["NEW-22", false]);
check("replace: outcome replace", outcome(ID), "replace");
check("replace again: ok, nothing changes", [await tap(ID, "replace"), items.has(newHref(ID))], [200, true]);

reset(); await tap(ID, "replace");
check("discard after replace undoes BOTH halves",
  [await tap(ID, "drop"), items.has(newHref(ID)), items.get(OLD), outcome(ID)], [200, false, "OLD", "undone"]);

reset(); await tap(ID, "replace");
check("keep both after replace restores the old one",
  [await tap(ID, "add"), items.get(newHref(ID)), items.get(OLD), outcome(ID)], [200, "NEW-22", "OLD", "add"]);

reset(); await tap(ID, "add");
check("replace after keep both (in the window) removes the old one",
  [await tap(ID, "replace"), items.has(newHref(ID)), items.has(OLD), outcome(ID)], [200, true, false, "replace"]);

// Rule 1: the target was edited after the proposal was built.
reset(); etags.set(OLD, '"edited"');
check("edited target: refused with 409",  await tap(ID, "replace"), 409);
check("and nothing was written or deleted", [items.has(newHref(ID)), items.get(OLD)], [false, "OLD"]);
check("and the proposal is still pending", pendingHas(ID), true);

// Rule 2: the new event must land before the old one goes.
reset(); failPut = true;
check("failed PUT: 502", await tap(ID, "replace"), 502);
check("and the old event is untouched", items.get(OLD), "OLD");
check("and the proposal is still pending", pendingHas(ID), true);

// A failed delete keeps both, which loses nothing.
reset(); failDelete = 500;
check("failed DELETE: 200, both kept", [await tap(ID, "replace"), items.has(newHref(ID)), items.get(OLD)], [200, true, "OLD"]);
check("and the outcome says add, not replace", outcome(ID), "add");

reset(); items.delete(OLD);
check("target already gone: it is an add", [await tap(ID, "replace"), items.has(newHref(ID)), outcome(ID)], [200, true, "add"]);

reset(false);
check("no target offered: 409, nothing written", [await tap(ID, "replace"), items.has(newHref(ID))], [409, false]);

reset();
const r = `${DATA}/pending/${ID}/clash.json`;
writeFileSync(r, JSON.stringify({ verdict: "clash", replace: { path: "/carrein/../etc/x.ics", etag: '"e0"' } }));
check("a path outside carrein/ is refused", [await tap(ID, "replace"), items.get(OLD)], [409, "OLD"]);

// --- Remove (a cancellation) ---------------------------------------------------------
const removal = (etag = '"e0"', path = OLD) => {
  reset();
  Bun.spawnSync(["rm", "-rf", `${DATA}/pending/${ID}`]);
  const d = `${DATA}/pending/${ID}`; mkdirSync(d, { recursive: true });
  writeFileSync(`${d}/proposal.json`, '{"calendar":"general"}');
  writeFileSync(`${d}/remove.json`, JSON.stringify({ path, etag, summary: "Physio" }));
};
removal();
check("remove: 200, event gone", [await tap(ID, "remove"), items.has(OLD), outcome(ID)], [200, false, "remove"]);
check("and a copy is kept in the record", readFileSync(`${DATA}/archive/${ID}/replaced.ics`, "utf8"), "OLD");
check("remove again: ok, still gone", [await tap(ID, "remove"), items.has(OLD)], [200, false]);
check("keep after remove (in the window) puts it back", [await tap(ID, "drop"), items.get(OLD), outcome(ID)], [200, "OLD", "kept"]);

removal();
check("keep: 200, event stays, outcome kept", [await tap(ID, "drop"), items.get(OLD), outcome(ID)], [200, "OLD", "kept"]);
check("remove after keep does nothing", [await tap(ID, "remove"), items.get(OLD)], [404, "OLD"]);

removal(); etags.set(OLD, '"edited"');
check("remove of an edited event: refused, kept, still pending", [await tap(ID, "remove"), items.get(OLD), pendingHas(ID)], [409, "OLD", true]);
removal(); failDelete = 412;
check("edited during the tap: refused, still pending", [await tap(ID, "remove"), items.get(OLD), pendingHas(ID)], [409, "OLD", true]);
removal(); failDelete = 500;
check("failed delete: 502, still pending", [await tap(ID, "remove"), items.get(OLD), pendingHas(ID)], [502, "OLD", true]);
removal(); items.delete(OLD);
check("already gone: resolved", [await tap(ID, "remove"), outcome(ID)], [200, "remove"]);
removal('"e0"', "/carrein/../etc/x.ics");
check("remove outside carrein/ is refused", [await tap(ID, "remove"), items.get(OLD)], [409, "OLD"]);
removal();
check("a cancellation can never be added", [await tap(ID, "add"), items.has(newHref(ID))], [409, false]);
reset();
check("an ordinary proposal can never remove", [await tap(ID, "remove"), items.get(OLD)], [409, "OLD"]);

// --- Skipped note -------------------------------------------------------------------
const group = () => {
  reset();
  const dup = JSON.stringify({ group: G1, ids: [G1, G2] });
  record(G1, { "duplicate.json": dup }); record(G2, { "duplicate.json": dup });
};
group();
check("add all anyway: 200", await tap(G1, "addall"), 200);
check("and both events are in", [items.has(newHref(G1)), items.has(newHref(G2))], [true, true]);
check("and both are archived as add", [outcome(G1), outcome(G2)], ["add", "add"]);

group();
check("OK: 200", await tap(G1, "dropall"), 200);
check("and nothing is written", [items.has(newHref(G1)), items.has(newHref(G2))], [false, false]);
check("and both are filed as duplicate", [outcome(G1), outcome(G2)], ["duplicate", "duplicate"]);
check("OK again is a 409, not ok-doing-nothing", await tap(G1, "dropall"), 409);
check("add all anyway AFTER OK still adds them", [await tap(G1, "addall"), items.has(newHref(G1)), items.has(newHref(G2))], [200, true, true]);
check("and restamps them add", [outcome(G1), outcome(G2)], ["add", "add"]);

group(); failPut = true;
check("add all with Radicale failing: 502", await tap(G1, "addall"), 502);
check("and the group's own record stays pending (the note keeps its button)", pendingHas(G1), true);
failPut = false;
check("and the retry adds them", [await tap(G1, "addall"), items.has(newHref(G1)), items.has(newHref(G2))], [200, true, true]);

check("an unknown group is a 404", await tap("55555555-5555-5555-5555-555555555555", "addall"), 404);

stub.stop(); console.log(`${pass} passed, ${fail} failed`); process.exit(fail ? 1 : 0);
