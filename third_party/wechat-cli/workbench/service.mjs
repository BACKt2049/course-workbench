// One request on private pipes. No listening port, global cache or background process.
import { getSessions } from "../src/db/query-contacts.js";
import { getMessages } from "../src/db/query-messages.js";
import { workbenchMessage } from "../src/server/workbench.js";
import { closeAll } from "./snapshot.mjs";

async function dispatch({method, files, talker, options}) {
  if (method === "health") return {version: 5};
  const {keyword, limit, offset} = options;
  if (!Number.isSafeInteger(limit) || limit < 1 || limit > 500 ||
      !Number.isSafeInteger(offset) || offset < 0) throw new Error("Invalid page");
  if (method === "sessions") {
    const rows = await getSessions(files, keyword, limit, offset, true);
    return rows.map(({username, nickname, remark, alias, accountType, isHidden}) =>
      ({username, nickname, remark, alias, accountType, isHidden}));
  }
  if (method === "messages" && typeof talker === "string" && talker.trim()) {
    const rows = await getMessages(files, talker, {...options, workbench: true});
    return rows.map(m => workbenchMessage(m, true));
  }
  throw new Error("Unknown request");
}

try {
  process.stdin.setEncoding("utf8");
  let input = "";
  for await (const chunk of process.stdin) input += chunk;
  const result = await dispatch(JSON.parse(input));
  closeAll();
  process.stdout.write(JSON.stringify(result));
} catch {
  process.exitCode = 1;
}
