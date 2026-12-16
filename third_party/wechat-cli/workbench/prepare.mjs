// One explicit request on private pipes: read-only key extraction and SQLCipher
// decryption of local WeChat databases into a separate private snapshot directory.
// The source database is never modified, and no key material is written to disk.
import fs from "node:fs";
import path from "node:path";
import { decryptDatabase, verifyKey } from "../src/db/db-decrypt.js";
import { extractDbKeys } from "../src/db/key-extractor.js";

const PAGE_SZ = 4096;
const KEY_RE = /^[0-9a-fA-F]{64}$/;

function reply(result) {
  process.stdout.write(JSON.stringify(result));
}

function fail(reason, extra = {}) {
  reply({ ok: false, reason, ...extra });
}

function collect(dir, base = dir, results = []) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (entry.isSymbolicLink()) continue;
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      collect(full, base, results);
    } else if (entry.isFile() && entry.name.endsWith(".db") &&
        !entry.name.endsWith("-wal") && !entry.name.endsWith("-shm")) {
      const size = fs.statSync(full).size;
      if (size < PAGE_SZ) continue;
      results.push({ rel: path.relative(base, full).split(path.sep).join("/"), path: full, size });
    }
  }
  return results;
}

function page1(dbPath) {
  const fd = fs.openSync(dbPath, "r");
  try {
    const buf = Buffer.alloc(PAGE_SZ);
    fs.readSync(fd, buf, 0, PAGE_SZ, 0);
    return buf;
  } finally {
    fs.closeSync(fd);
  }
}

function candidateKeys(raw) {
  const keys = new Set();
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return keys;
  for (const value of Object.values(raw)) {
    if (value && typeof value === "object" && typeof value.enc_key === "string" && KEY_RE.test(value.enc_key)) {
      keys.add(value.enc_key.toLowerCase());
    }
  }
  return keys;
}

function assignKeys(dbFiles, candidates) {
  const chosen = new Map();
  for (const db of dbFiles) {
    const page = page1(db.path);
    for (const hex of candidates) {
      if (verifyKey(Buffer.from(hex, "hex"), page)) {
        chosen.set(db.rel, hex);
        break;
      }
    }
  }
  return chosen;
}

function dispatch(request) {
  if (!request || request.method !== "prepare") return fail("invalid_request");
  const source = path.resolve(String(request.source || ""));
  const out = path.resolve(String(request.out || ""));
  let sourceStat;
  try {
    sourceStat = fs.statSync(source);
  } catch {
    return fail("source_missing");
  }
  if (!sourceStat.isDirectory()) return fail("source_missing");
  if (!out || out === source || out.startsWith(source + path.sep) || source.startsWith(out + path.sep)) {
    return fail("invalid_path");
  }

  let dbFiles;
  try {
    dbFiles = collect(source);
  } catch {
    return fail("source_missing");
  }
  if (!dbFiles.length) return fail("no_database");

  const candidates = candidateKeys(request.keys);
  let chosen = assignKeys(dbFiles, candidates);
  let extracted = false;
  if (chosen.size < dbFiles.length) {
    let extractedKeys;
    try {
      extractedKeys = extractDbKeys(source);
    } catch {
      return fail("key_extract_failed", { dbCount: dbFiles.length });
    }
    extracted = true;
    for (const hex of candidateKeys(extractedKeys.keys)) candidates.add(hex);
    chosen = assignKeys(dbFiles, candidates);
  }

  const decryptedKeys = {};
  let success = 0;
  let failed = 0;
  let skipped = 0;
  fs.mkdirSync(out, { recursive: true });
  for (const db of dbFiles) {
    const hex = chosen.get(db.rel);
    if (!hex) {
      skipped++;
      continue;
    }
    const dest = path.resolve(out, ...db.rel.split("/"));
    if (!dest.startsWith(out + path.sep)) {
      failed++;
      continue;
    }
    let ok = false;
    try {
      fs.mkdirSync(path.dirname(dest), { recursive: true });
      ok = decryptDatabase(db.path, dest, hex);
    } catch {
      ok = false;
    }
    if (ok) {
      success++;
      decryptedKeys[db.rel] = { enc_key: hex };
    } else {
      failed++;
    }
  }

  const reason = failed ? "decrypt_failed" : success === 0 ? "no_keys" : "";
  reply({
    ok: !reason,
    reason,
    dbCount: dbFiles.length,
    decrypted: success,
    failed,
    skipped,
    keyExtracted: extracted,
    keys: success ? { ...decryptedKeys, _db_dir: source } : {},
  });
}

try {
  process.stdin.setEncoding("utf8");
  let input = "";
  for await (const chunk of process.stdin) input += chunk;
  dispatch(JSON.parse(input));
} catch {
  fail("helper_failed");
}
