"use strict";

const fs = require("node:fs");
const vm = require("node:vm");

// Evaluate both published browser bundles in one JS realm. Only the registered geometry is served.
async function readPointLayer(requestJSON, geometry) {
  const request = JSON.parse(requestJSON);
  const answers = { versions: [vega.version, vegaLite.version], node: runtimeVersion };
  for (const phase of ["original", "staged"]) {
    const spec = JSON.parse(JSON.stringify(request.spec));
    const dataset = spec.layer[1].data.name;
    if (request.omit) {
      spec.datasets[dataset] = spec.datasets[dataset].filter(row => row.iata !== request.omit);
    }
    if (phase === "staged") {
      for (const row of spec.datasets[dataset]) {
        for (const field of ["latitude", "longitude"]) {
          const change = request.changes[row.iata + "/" + field];
          if (change) row[field] = Number(change.after);
        }
      }
    }
    const compiled = vegaLite.compile(spec).spec;
    const mark = compiled.marks.find(item => item.type === "symbol");
    const source = compiled.data.find(item => item.name === mark?.from?.data);
    const transform = source?.transform?.find(item => item.type === "geopoint");
    const projection = compiled.projections?.find(item => item.name === transform?.projection);
    const bound = source?.name === "data_0" && projection?.type === "albersUsa"
      && JSON.stringify(transform.fields) === JSON.stringify(["longitude", "latitude"])
      && JSON.stringify(transform.as) === JSON.stringify(["layer_1_x", "layer_1_y"]);
    const expectedURL = spec.layer[0].data.url;
    const requests = [];
    const loader = vega.loader();
    loader.load = async function(url) {
      requests.push(url);
      if (url !== expectedURL) throw new Error("Unregistered resource " + url);
      return geometry;
    };
    const view = new vega.View(vega.parse(compiled), { renderer: "none", loader });
    await view.runAsync();
    const worldProjection = vega.projection("equalEarth")();
    const result = { ids: [], rows: {}, bound: Boolean(bound),
      geometry_loaded: requests.includes(expectedURL) && requests.every(url => url === expectedURL) };
    if (source) {
      for (const row of view.data(source.name)) {
        const coordinates = [row.longitude, row.latitude];
        const point = ["layer_1_x", "layer_1_y"].map(field => {
          if (!Object.hasOwn(row, field)) return "missing_field";
          if (row[field] === undefined) return "undefined";
          return Number.isFinite(row[field]) ? row[field] : "invalid_value";
        });
        result.ids.push(row.iata);
        result.rows[row.iata] = { coordinates, chart: point, world: worldProjection(coordinates) };
      }
    }
    view.finalize();
    answers[phase] = result;
  }
  return JSON.stringify(answers);
}

async function main() {
  const [requestFile, vegaFile, liteFile, statesFile] = process.argv.slice(2);
  const context = vm.createContext({ console, setTimeout, clearTimeout, setInterval, clearInterval,
    performance, URL, structuredClone, runtimeVersion: process.version });
  for (const asset of [vegaFile, liteFile]) {
    vm.runInContext(fs.readFileSync(asset, "utf8"), context, { filename: asset });
  }
  const run = vm.runInContext("(" + readPointLayer.toString() + ")", context);
  const result = await run(fs.readFileSync(requestFile, "utf8"), fs.readFileSync(statesFile, "utf8"));
  process.stdout.write(result);
}

main().catch(error => {
  process.stderr.write(String(error.stack || error));
  process.exitCode = 1;
});
