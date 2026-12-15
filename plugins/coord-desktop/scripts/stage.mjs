import { copyFile, mkdir, writeFile } from "node:fs/promises";
import { dirname } from "node:path";
import { fileURLToPath } from "node:url";
import packageManifest from "../package.json" with { type: "json" };

const root = new URL("../", import.meta.url);
const stage = new URL("stage/", root);
const { name, version, private: privatePackage, type, exports, dependencies } = packageManifest;

for (const entry of Object.values(exports)) {
  const destination = new URL(entry, stage);
  await mkdir(dirname(fileURLToPath(destination)), { recursive: true });
  await copyFile(new URL(entry, root), destination);
}

const manifest = { name, version, private: privatePackage, type, exports, dependencies };
await writeFile(new URL("package.json", stage), JSON.stringify(manifest, null, 2) + "\n");
