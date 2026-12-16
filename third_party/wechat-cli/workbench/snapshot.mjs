// Adapt the upstream sql.js queries to the bundled Node runtime. The parent
// supplies explicit immutable URIs or temporary WAL copies for just one request.
import { DatabaseSync } from "node:sqlite";
import { zstdDecompressSync } from "node:zlib";

const connections = new Map();
let failed = false;
export function getConfig() { return {}; }
export function findSingleFile(files, kind) { return files[kind]; }
export function buildShardIndex(files) { return files.shards; }
export function resolveShards(shards) {
  // No global timeline, contact enumeration or sampling from unrelated chats.
  return shards.map(filePath => ({filePath, talkerId: null}));
}
export function saveMessages() { throw new Error("Recall cache disabled"); }
export function findRecalledMessage() { throw new Error("Recall cache disabled"); }

export function getConnection(uri) {
  if (!connections.has(uri)) {
    const db = new DatabaseSync(uri, {readOnly: true, allowExtension: false});
    db.exec("PRAGMA query_only=ON; PRAGMA trusted_schema=OFF; PRAGMA temp_store=MEMORY");
    connections.set(uri, db);
  }
  const db = connections.get(uri);
  return {
    exec(sql, args = []) {
      try {
        const stmt = db.prepare(sql);
        stmt.setReturnArrays(true);
        stmt.setReadBigInts(true);
        const values = stmt.all(...args);
        return values.length ? [{values}] : [];
      } catch (error) {
        // The CLI normally tolerates missing tables. A failed query must
        // never look like a successful empty page to the sync cursor.
        failed = true;
        throw error;
      }
    },
  };
}
export function closeAll() {
  for (const db of connections.values()) db.close();
  if (failed) throw new Error("Incomplete snapshot query");
}

export function decodeMessageContent(raw) {
  const buf = Buffer.from(raw);
  const maxOutputLength = 4 * 1024 * 1024;
  if (buf.length > maxOutputLength) throw new Error("Oversized message");
  return (buf.length >= 4 && buf.readUInt32LE(0) === 0xfd2fb528
    ? zstdDecompressSync(buf, {maxOutputLength}) : buf).toString("utf8");
}
