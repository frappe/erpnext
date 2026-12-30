import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, it } from "node:test";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "../../.."
);
const LIB = path.join(ROOT, "islands/src/plant_builder/lib");
const SHAPES = path.join(
  ROOT,
  "erpnext/manufacturing/doctype/workstation_type/machine_shapes.json"
);

// Node resolves neither extensionless imports nor JSON imports the way Vite does, so copy and adjust the modules
const dir = fs.mkdtempSync(path.join(os.tmpdir(), "plant-builder-"));
fs.writeFileSync(path.join(dir, "package.json"), '{"type": "module"}');
for (const file of [
  "design.js",
  "plant.js",
  "machines.js",
  "format.js",
  "secondary.js",
  "api.js",
]) {
  let source = fs
    .readFileSync(path.join(LIB, file), "utf8")
    .replace(/from "\.\/(\w+)";/g, 'from "./$1.js";');
  if (file === "machines.js") {
    source = source.replace(
      /^import MACHINE_SHAPES from .*$/m,
      `const MACHINE_SHAPES = ${fs.readFileSync(SHAPES, "utf8")};`
    );
  }
  fs.writeFileSync(path.join(dir, file), source);
}
const { fromDesign, toDesign } = await import(path.join(dir, "design.js"));
const { toScenePlant } = await import(path.join(dir, "plant.js"));
fs.copyFileSync(
  path.join(ROOT, "erpnext/public/js/bom_creator/process_operations.js"),
  path.join(dir, "process_operations.js")
);
const { ProcessOperations } = await import(
  path.join(dir, "process_operations.js")
);
fs.copyFileSync(
  path.join(ROOT, "erpnext/public/js/bom_creator/part_actions.js"),
  path.join(dir, "part_actions.js")
);
const { PartActions } = await import(path.join(dir, "part_actions.js"));

const MODELS = { Kettle: "Steam Kettle", Filler: "Filling Line" };

function makeDesign() {
  return {
    qty: 100,
    item_code: "Ketchup",
    operations: [
      {
        operation_id: 1,
        operation: "Cooking",
        workstation_type: "Kettle",
        sequence_id: 1,
      },
      {
        operation_id: 2,
        operation: "Filling",
        workstation_type: "Filler",
        sequence_id: 2,
      },
    ],
    materials: [
      { name: "m1", operation_id: 1, item_code: "Vinegar", qty: 0.05 },
      { name: "m2", operation_id: 2, item_code: "Bottle", qty: 1 },
    ],
  };
}

describe("packing materials", () => {
  it("keeps the packing materials on the packing operation", () => {
    const design = toDesign(fromDesign(makeDesign(), MODELS));

    assert.deepEqual(
      design.materials.map((row) => [row.operation_id, row.item_code]),
      [
        [1, "Vinegar"],
        [2, "Bottle"],
      ]
    );
  });

  it("does not put packing materials on a last operation that is not a packing machine", () => {
    const doc = fromDesign(makeDesign(), MODELS);
    doc.stages.pop();

    assert.deepEqual(
      toDesign(doc).materials.map((row) => row.item_code),
      ["Vinegar"]
    );
  });
});

describe("raw material store", () => {
  it("has a tank only for items that no operation of the design makes", () => {
    const design = makeDesign();
    design.operations.unshift({
      operation_id: 3,
      operation: "Pulping",
      workstation_type: "Kettle",
      output_item: "Pulp",
      sequence_id: 0,
    });
    design.materials.push(
      { name: "m3", operation_id: 1, item_code: "Pulp", qty: 1 },
      { name: "m4", operation_id: 2, item_code: "Ketchup", qty: 1 }
    );
    const doc = fromDesign(design, MODELS);

    globalThis.window = { __: (text) => text };
    const plant = toScenePlant(doc, {}, null);

    assert.deepEqual(
      plant.materials.map((row) => row.id),
      ["Vinegar"]
    );
    assert.deepEqual(plant.stages[0].packaging, ["Bottle"]);
  });
});

describe("operations table of a process design", () => {
  globalThis.cint = (value) => parseInt(value, 10) || 0;
  globalThis.flt = (value, precision) =>
    precision === undefined
      ? parseFloat(value) || 0
      : Math.round((parseFloat(value) || 0) * 10 ** precision) /
        10 ** precision;
  globalThis.frappe = {
    xcall: async () => ({
      workstation_types: [
        { name: "Kettle", is_packing: false },
        { name: "Filler", is_packing: true },
      ],
    }),
  };

  function makeGrid() {
    const doc = makeDesign();
    doc.operations.forEach((row, index) => (row.idx = index + 1));
    const refreshed = [];
    const grid_rows_by_docname = Object.fromEntries(
      doc.operations.map((row) => [
        row.operation,
        { refresh_field: (field) => refreshed.push([row.operation, field]) },
      ])
    );
    doc.operations.forEach((row) => (row.name = row.operation));
    const frm = {
      doc,
      refresh_field() {},
      fields_dict: { operations: { grid: { grid_rows_by_docname } } },
    };
    const view = { frm, render() {} };
    return { doc, refreshed, operations: new ProcessOperations(view) };
  }

  it("makes the finished good at the last operation only", () => {
    const { doc, operations } = makeGrid();
    doc.operations[0].output_item = "Ketchup";

    operations.update();

    assert.deepEqual(
      doc.operations.map((row) => row.output_item),
      [null, "Ketchup"]
    );
  });

  it("sets the output quantity for the batch and refreshes only changed rows", () => {
    const { doc, refreshed, operations } = makeGrid();
    doc.operations[0].batch_output_quantity = 105;

    operations.set_outputs({ 1: 105, 2: 100 });

    assert.deepEqual(
      doc.operations.map((row) => row.batch_output_quantity),
      [105, 100]
    );
    assert.deepEqual(refreshed, [["Filling", "batch_output_quantity"]]);
  });

  it("puts a new operation before the packing operation", async () => {
    const { doc, operations } = makeGrid();
    const row = { idx: 3, operation: "Mixing" };
    doc.operations.push(row);

    await operations.add(row);

    assert.deepEqual(
      doc.operations.map((row) => [
        row.operation,
        row.operation_id,
        row.sequence_id,
      ]),
      [
        ["Cooking", 1, 1],
        ["Mixing", 3, 2],
        ["Filling", 2, 3],
      ]
    );
  });

  it("removes the materials of a removed operation", () => {
    const { doc, operations } = makeGrid();
    doc.operations.pop();

    operations.update();

    assert.deepEqual(
      doc.materials.map((row) => row.item_code),
      ["Vinegar"]
    );
  });

  it("adds routing operations before the packing operation and runs operations of one sequence in parallel", async () => {
    const { doc, operations } = makeGrid();
    doc.operations.forEach((row) => (row.name = undefined));
    doc.operations[1].output_item = "Ketchup";
    operations.frm.add_child = (table, values) => {
      const row = { ...values, idx: doc[table].length + 1 };
      doc[table].push(row);
      return row;
    };
    const actions = new PartActions({ is_process: true });
    const rows = actions.get_operation_rows([
      { idx: 1, sequence_id: 2, operation: "Mixing", time_in_mins: "20" },
      { idx: 2, sequence_id: 1, operation: "Peeling", workstation: "Peeler" },
      { idx: 3, sequence_id: 2, operation: "Grinding", is_subcontracted: 1 },
    ]);

    await operations.add_rows(rows);

    assert.deepEqual(
      doc.operations.map((row) => [
        row.operation,
        row.operation_id,
        row.is_parallel || 0,
        row.sequence_id,
      ]),
      [
        ["Cooking", 1, 0, 1],
        ["Peeling", 3, 0, 2],
        ["Mixing", 4, 0, 3],
        ["Grinding", 5, 1, 3],
        ["Filling", 2, 0, 4],
      ]
    );
    assert.equal(doc.operations[2].time_in_mins, 20);
    assert.equal(doc.operations[3].is_subcontracted, 0);
  });

  it("numbers the operations in table order and shares the number of parallel ones", () => {
    const { doc, operations } = makeGrid();
    doc.operations[0].is_parallel = 1;
    doc.operations.splice(
      1,
      0,
      { idx: 2, operation_id: 3, is_parallel: 1 },
      { idx: 3, operation_id: 4, sequence_id: 9 }
    );
    doc.operations.at(-1).idx = 4;

    operations.update();

    assert.deepEqual(
      doc.operations.map((row) => [row.is_parallel || 0, row.sequence_id]),
      [
        [0, 1],
        [1, 1],
        [0, 2],
        [0, 3],
      ]
    );
  });
});
