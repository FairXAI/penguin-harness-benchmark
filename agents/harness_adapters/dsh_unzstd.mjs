// Decompress DSH's session logs (session.v4.jsonl.zstd) under a directory into plain
// session.v4.jsonl next to them and delete the compressed copy, so the usage parser, the
// log scrub and the secret scanner can read them. DSH appends one zstd frame per write, and
// zlib.zstdDecompressSync stops after the first frame, so the frames are read one by one
// (``info: true`` reports how many input bytes each frame used). Run with the bundle's Node
// (24.x has zstd). Exits non-zero if a file cannot be decompressed whole.
import fs from "node:fs";
import path from "node:path";
import zlib from "node:zlib";

function walk(dir, found) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) walk(full, found);
    else if (entry.isFile() && entry.name.endsWith(".jsonl.zstd")) found.push(full);
  }
  return found;
}

function decompressFrames(data) {
  const parts = [];
  let offset = 0;
  let frames = 0;
  while (offset < data.length) {
    const { buffer, engine } = zlib.zstdDecompressSync(data.subarray(offset), { info: true });
    const used = engine.bytesWritten;
    if (!(used > 0)) throw new Error(`no progress at byte ${offset}`);
    parts.push(buffer);
    offset += used;
    frames += 1;
  }
  return { plain: Buffer.concat(parts), frames };
}

const root = process.argv[2];
let failed = 0;
for (const file of fs.existsSync(root) ? walk(root, []) : []) {
  try {
    const { plain, frames } = decompressFrames(fs.readFileSync(file));
    fs.writeFileSync(file.slice(0, -".zstd".length), plain);
    fs.rmSync(file);
    process.stdout.write(`decompressed ${path.relative(root, file)}: ${frames} frames, ${plain.length} bytes\n`);
  } catch (err) {
    failed += 1;
    process.stderr.write(`cannot decompress ${path.relative(root, file)}: ${err?.code ?? err}\n`);
  }
}
process.exitCode = failed ? 1 : 0;
