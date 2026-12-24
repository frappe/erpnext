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
  it("adds a part with the next node id", () => {
    const doc = makeDoc();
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

  it("finds the path to a part", () => {
    const doc = makeDoc();
    assert.deepEqual(
      parts.pathTo(doc.items, 2).map((row) => row.node_id),
      [1, 2]
    );
  });
});

const OPERATIONS_SOURCE = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "../../public/js/bom_creator/part_operations.js"
);
const { PartOperations } = await import(
  `data:text/javascript,${encodeURIComponent(
    fs.readFileSync(OPERATIONS_SOURCE, "utf8")
  )}`
);

describe("operations table of a discrete design", () => {
  globalThis.cint = (value) => parseInt(value, 10) || 0;

  function makeTable() {
    const doc = {
      design_name: "Bicycle",
      item_code: "BIKE",
      ...makeDoc(),
      secondary_items: [],
    };
    doc.operations = [
      { idx: 1, operation_id: 1, bom_node_id: 0, operation: "Assembly" },
      { idx: 2, operation_id: 2, bom_node_id: 1, operation: "Welding" },
    ];
    const parts = Object.fromEntries(
      doc.items.map((row) => [row.node_id, row])
    );
    const frm = {
      doc,
      refresh_field() {},
      add_child(table, values) {
        const row = { ...values, idx: doc[table].length + 1 };
        doc[table].push(row);
        return row;
      },
    };
    const view = {
      frm,
      open_node_id: 0,
      render() {},
      get_part: (node_id) => parts[node_id],
      get_node_label: (node_id) =>
        node_id ? parts[node_id].item_code : doc.design_name,
    };
    return { doc, view, operations: new PartOperations(view) };
  }

  it("adds rows to the open assembly next to its operations", () => {
    const { doc, view, operations } = makeTable();
    view.open_node_id = 0;

    operations.add_rows([{ operation: "Painting" }]);

    assert.deepEqual(
      doc.operations.map((row) => [
        row.idx,
        row.operation,
        row.operation_id,
        row.assembly,
      ]),
      [
        [1, "Assembly", 1, "Bicycle"],
        [2, "Painting", 3, "Bicycle"],
        [3, "Welding", 2, "Frame"],
      ]
    );
  });

  it("makes the item of an assembly at its last operation", () => {
    const { doc, operations } = makeTable();
    doc.operations[0].output_item = "BIKE";
    doc.operations.splice(1, 0, {
      idx: 2,
      operation_id: 3,
      bom_node_id: 0,
      operation: "Packing",
    });
    doc.operations[2].idx = 3;

    operations.update();

    assert.deepEqual(
      doc.operations.map((row) => row.output_item),
      [null, "BIKE", "Frame"]
    );
  });

  it("moves parts of a removed operation to the first one of their assembly", () => {
    const { doc, operations } = makeTable();
    doc.items[0].operation_id = 7;
    doc.items[1].operation_id = 2;

    operations.update();

    assert.deepEqual(
      doc.items.map((row) => row.operation_id),
      [1, 2, 1]
    );
  });

  it("numbers the operations of each assembly and keeps the first one of an assembly serial", () => {
    const { doc, operations } = makeTable();
    doc.operations[0].is_parallel = 1;
    doc.operations[1].is_parallel = 1;
    doc.operations.push({
      idx: 3,
      operation_id: 3,
      bom_node_id: 1,
      operation: "Grinding",
      is_parallel: 1,
    });

    operations.update();

    assert.deepEqual(
      doc.operations.map((row) => [
        row.operation,
        row.is_parallel,
        row.sequence_id,
      ]),
      [
        ["Assembly", 0, 1],
        ["Welding", 0, 1],
        ["Grinding", 1, 1],
      ]
    );
  });

  it("removes rows of a removed assembly", () => {
    const { doc, operations } = makeTable();
    doc.secondary_items.push({ idx: 1, bom_node_id: 1 });
    doc.items.splice(0, 2);

    assert.equal(operations.sync(), true);
    assert.deepEqual(
      doc.operations.map((row) => row.operation),
      ["Assembly"]
    );
    assert.deepEqual(doc.secondary_items, []);
    assert.equal(operations.sync(), false);
  });
});
