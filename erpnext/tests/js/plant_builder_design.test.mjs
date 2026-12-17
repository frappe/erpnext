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
const { removeStage, toScenePlant } = await import(path.join(dir, "plant.js"));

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

describe("removing the packing operation", () => {
  it("removes its packing materials instead of moving them to the operation before it", () => {
    const doc = fromDesign(makeDesign(), MODELS);
    assert.deepEqual(
      doc.packing_materials.map((row) => row.item_code),
      ["Bottle"]
    );

    removeStage(doc, 1);
    const design = toDesign(doc);

    assert.deepEqual(
      design.materials.map((row) => [row.operation_id, row.item_code]),
      [[1, "Vinegar"]]
    );
    assert.deepEqual(doc.packing_materials, []);
  });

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
