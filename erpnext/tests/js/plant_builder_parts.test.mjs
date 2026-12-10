import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";
import { fileURLToPath } from "node:url";

const SOURCE = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "../../../islands/src/plant_builder/lib/parts.js"
);

// parts.js imports num from a module that needs the desk, so inline it
const source = fs
  .readFileSync(SOURCE, "utf8")
  .replace(
    'import { num } from "./format";',
    "const num = (value) => Number(value) || 0;"
  );
const parts = await import(
  `data:text/javascript,${encodeURIComponent(source)}`
);

function makeDoc() {
  return {
    items: [
      {
        node_id: 1,
        parent_node_id: 0,
        item_code: "Frame",
        source: "Manual",
        operation_id: 0,
      },
      {
        node_id: 2,
        parent_node_id: 1,
        item_code: "Steel Tube",
        source: "Manual",
        operation_id: 0,
      },
      {
        node_id: 3,
        parent_node_id: 0,
        item_code: "Top Board",
        source: "CAD",
        operation_id: 9,
      },
    ],
    operations: [],
  };
}

describe("plant builder parts", () => {
  it("moves parts to the first operation of their assembly", () => {
    const doc = makeDoc();
    parts.addStage(doc, 0);
    parts.addStage(doc, 0);

    assert.deepEqual(
      doc.operations.map((row) => [row.bom_node_id, row.operation_id]),
      [
        [0, 1],
        [0, 2],
      ]
    );
    assert.equal(doc.items[0].operation_id, 1);
    assert.equal(doc.items[2].operation_id, 1);
    assert.equal(doc.items[1].operation_id, 0);
  });

  it("keeps a valid operation and resets parts of a removed operation", () => {
    const doc = makeDoc();
    parts.addStage(doc, 0);
    parts.addStage(doc, 0);
    doc.items[0].operation_id = 2;

    parts.removeStage(doc, doc.operations[1]);
    assert.equal(doc.items[0].operation_id, 1);

    parts.removeStage(doc, doc.operations[0]);
    assert.equal(doc.items[0].operation_id, 0);
  });

  it("moves an operation only within its assembly", () => {
    const doc = makeDoc();
    parts.addStage(doc, 0);
    parts.addStage(doc, 1);
    parts.addStage(doc, 0);

    parts.moveStage(doc, doc.operations[2], -1);
    assert.deepEqual(
      doc.operations.map((row) => row.operation_id),
      [3, 2, 1]
    );

    parts.moveStage(doc, doc.operations[0], -1);
    assert.deepEqual(
      doc.operations.map((row) => row.operation_id),
      [3, 2, 1]
    );
  });

  it("adds a part with the next node id", () => {
    const doc = makeDoc();
    parts.addStage(doc, 1);
    parts.addPart(doc, 1, { item_code: "Bolt", stock_uom: "Nos" }, 1);

    const part = doc.items.at(-1);
    assert.equal(part.node_id, 4);
    assert.equal(part.parent_node_id, 1);
    assert.equal(part.operation_id, 1);
    assert.equal(part.part_name, "Bolt");
  });

  it("removes manual parts with their children and excludes model parts", () => {
    const doc = makeDoc();
    parts.removePart(doc, doc.items[0]);
    assert.deepEqual(
      doc.items.map((row) => row.node_id),
      [3]
    );

    parts.removePart(doc, doc.items[0]);
    assert.equal(doc.items.length, 1);
    assert.equal(doc.items[0].exclude_from_bom, 1);
  });

  it("removes the operations of a removed assembly", () => {
    const doc = makeDoc();
    parts.addStage(doc, 0);
    parts.addStage(doc, 1);
    parts.removePart(doc, doc.items[0]);
    assert.deepEqual(
      doc.operations.map((row) => row.bom_node_id),
      [0]
    );
  });

  it("finds the path to a part", () => {
    const doc = makeDoc();
    assert.deepEqual(
      parts.pathTo(doc.items, 2).map((row) => row.node_id),
      [1, 2]
    );
  });
});
