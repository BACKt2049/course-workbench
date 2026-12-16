// Compile only the workbench query graph and its explicit one-shot decrypt
// helper. Never walk dist, the local service directory or its configuration
// when assembling a Windows release.
import { build } from "esbuild";
import { mkdir, writeFile } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("../", import.meta.url));
const outfile = resolve(process.argv[2] || resolve(root, "dist/workbench.mjs"));
const builtins = new Set(["node:sqlite", "node:zlib", "node:path", "node:crypto"]);

async function compile(name, entry, target, allowed, externals, plugins = []) {
  const result = await build({
    absWorkingDir: root, entryPoints: [entry],
    platform: "node", format: "esm", target: "node24", bundle: true,
    write: false, metafile: true, charset: "utf8", plugins,
    external: [...externals],
  });
  const inputs = Object.keys(result.metafile.inputs);
  if (inputs.length !== allowed.size || inputs.some(item => !allowed.has(item)) ||
      Object.values(result.metafile.outputs).some(o => o.imports.some(i => !externals.has(i.path)))) {
    throw new Error(`Unexpected wechat-cli ${name} dependency`);
  }
  await mkdir(dirname(target), { recursive: true });
  await writeFile(target, result.outputFiles[0].contents);
}

await compile(
  "workbench",
  "workbench/service.mjs",
  outfile,
  new Set([
    "workbench/service.mjs", "workbench/snapshot.mjs", "src/server/workbench.ts",
    "src/db/query-messages.ts", "src/db/query-contacts.ts", "src/db/message-parser.ts",
  ]),
  builtins,
  [{
    name: "snapshot-only",
    setup(b) {
      b.onResolve({ filter: /\/(config|manager|codec|recall-store)\.js$/ }, () =>
        ({ path: resolve(root, "workbench/snapshot.mjs") }));
    },
  }],
);

await compile(
  "prepare",
  "workbench/prepare.mjs",
  resolve(dirname(outfile), "prepare.mjs"),
  new Set([
    "workbench/prepare.mjs", "src/db/key-extractor.ts", "src/db/db-decrypt.ts",
    "src/win/memory-reader.ts", "src/config.ts",
  ]),
  new Set([...builtins, "koffi", "node:child_process", "node:module", "node:util", "node:url", "node:fs"]),
);
