import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import initSqlJs, { type Database } from "sql.js";
import { getSessions } from "../db/query-contacts.js";
import { getMessages } from "../db/query-messages.js";
import { md5 } from "../db/message-parser.js";
import { buildShardIndex, getConnection } from "../db/manager.js";
import { saveMessages, findRecalledMessage } from "../db/recall-store.js";

let db: Database;
const talker = "fixture@chatroom";
const table = "Msg_" + md5(talker);

vi.mock("../db/manager.js", () => ({
  findSingleFile: (_dir: string, type: string) => type === "session" ? "fixture" : undefined,
  closeAll: vi.fn(),
  getConnection: vi.fn(async () => db),
  buildShardIndex: vi.fn(() => []),
  resolveShards: () => [{ filePath: "fixture", talkerId: null }],
}));
vi.mock("../config.js", () => ({ PACKAGE_ROOT: ".", getConfig: () => ({ selfWxid: "self", dataDir: "fixture" }) }));
vi.mock("../db/recall-store.js", () => ({
  saveMessages: vi.fn(),
  findRecalledMessage: vi.fn(),
}));

describe("read-only workbench queries", () => {
  beforeEach(async () => {
    const SQL = await initSqlJs();
    db = new SQL.Database();
    vi.clearAllMocks();
  });
  afterEach(() => db.close());

  it("refresh never scans conversations or builds a recall buffer", async () => {
    const { doRefresh } = await import("../server/refresh.js");
    // The fixture intentionally has no source path. No client files are used.
    expect(await doRefresh()).toEqual({ok: false, error: "未配置微信数据库路径"});
    expect(buildShardIndex).not.toHaveBeenCalled();
    expect(getConnection).not.toHaveBeenCalled();
    expect(saveMessages).not.toHaveBeenCalled();
  });

  it("negotiates v2 without changing the old projection or exposing quoted data", async () => {
    const { app } = await import("../server/api.js");
    const get = async (path: string) => (await app.request("/api/" + path)).json();
    expect(await get("status")).toMatchObject({workbenchVersion: 5, workbenchMinVersion: 4,
      workbenchCapabilities: {richMedia:true, links:true, voice:true, forwardTree:true}});
    db.exec('CREATE TABLE ' + table + '(sort_seq,create_time,local_type,message_content,' +
      'compress_content,status,source,packed_info_data,server_id INTEGER)');
    const add = (i: number, type: number, xml: string, packed: Buffer | null = null) =>
      db.run("INSERT INTO " + table + " VALUES (?,40,?,?,NULL,2,NULL,?,?)", [i,type,xml,packed,i]);
    add(1,49,"<appmsg><title>收到</title><type>57</type><refermsg><svrid>12</svrid>" +
      "<content>secret</content><url>https://secret.invalid</url></refermsg></appmsg>");
    add(2,49,"<appmsg><title>文档</title><type>5</type><des>要求</des><sourcename>作者</sourcename>" +
      "<url>https://example.org/a%20b</url></appmsg>");
    add(3,49,"<appinfo><title>号</title></appinfo>" + ["https://one.test","http://two.test","file:///bad","javascript:bad"]
      .map(url=>"<appmsg><title>文章</title><type>5</type><url>"+url+"</url></appmsg>").join(""));
    add(4,3,"",Buffer.concat([Buffer.from([10,32]),Buffer.from("a".repeat(32))]));
    add(5,43,"",Buffer.concat([Buffer.from([10,32]),Buffer.from("b".repeat(32))]));
    add(6,34,'<voicemsg voicelength="3000"/>',Buffer.from([42,5,18,3,97,98,99]));
    add(7,49,'<title>记录</title><type>19</type><datalist count="1"><dataitem datatype="1">' +
      '<sourcename>同学</sourcename><datadesc>消息</datadesc></dataitem></datalist>');
    add(8,49,'<appmsg><title>合集</title><type>5</type><mmreader><category>' +
      '<item><title>第一篇</title><url>https://one.test</url><digest>摘要</digest><author>作者</author></item>' +
      '<item><title>第二篇</title><url>https://two.test</url></item></category></mmreader></appmsg>');
    add(9,1,"请打开 https://docs.test/work 查看");
    const route = "messages?talker_id=" + talker + "&workbench=1&reverse=false";
    const old = await get(route);
    const keys = ["seq","serverId","replyId","senderId","file","time","talker","sender","isSelf","type","content"];
    for (const msg of old) expect(Object.keys(msg).every(key => keys.includes(key))).toBe(true);
    const rows = await get(route + "&payload_version=2");
    expect(rows.map((row: Record<string, unknown>) =>
      Object.fromEntries(Object.entries(row).filter(([key]) => keys.includes(key))))).toEqual(old);
    expect(await get(route + "&payload_version=1")).toEqual(old);
    expect(rows[0]).toMatchObject({content:"收到",replyId:"12"});
    expect(JSON.stringify(rows)).not.toContain("secret");
    expect(rows[1].links).toEqual([{title:"文档",url:"https://example.org/a%20b",description:"要求",author:"作者"}]);
    expect(rows[2].links.map((a: {url:string})=>a.url)).toEqual(["https://one.test","http://two.test"]);
    expect(rows[3].media.mediaPath).toMatch(/^msg\/attach\/[0-9a-f]{32}\/\d{4}-\d\d\/Img\/a{32}$/);
    expect(rows[4].media.mediaPath).toMatch(/^msg\/video\/\d{4}-\d\d\/b{32}$/);
    expect(rows[5].voice).toMatchObject({duration:3, transcript:"abc", transcriptSource:"wechat"});
    expect(rows[6].forwardTree[0]).toMatchObject({sender:"同学",content:"消息"});
    expect(rows[6].forwardTree[0]).not.toHaveProperty("isSelf");
    expect(rows[7].links).toMatchObject([{title:"第一篇",author:"作者",description:"摘要"},{title:"第二篇"}]);
    expect(rows[8].links[0].url).toBe("https://docs.test/work");
    expect(saveMessages).not.toHaveBeenCalled();
    expect(findRecalledMessage).not.toHaveBeenCalled();
  });

  it("does not require or select a chat preview when paging the directory", async () => {
    db.exec(`CREATE TABLE SessionTable(username TEXT,last_timestamp INT,
      unread_count INT,is_hidden INT,sort_timestamp INT);
      INSERT INTO SessionTable VALUES ('beta',1,0,0,4), ('alpha',2,0,0,4);`);
    const first = await getSessions("fixture", undefined, 1, 0, true);
    const next = await getSessions("fixture", undefined, 1, 1, true);
    expect(first.map(s => s.username)).toEqual(["alpha"]);
    expect(next.map(s => s.username)).toEqual(["beta"]);
    expect(first[0].lastMessage).toBeUndefined();
  });

  it("preserves integer server IDs before sql.js conversion and skips recall cache", async () => {
    db.exec(`CREATE TABLE ${table}(sort_seq,create_time,local_type,message_content,
      compress_content,status,source,packed_info_data,server_id INTEGER);
      INSERT INTO ${table} VALUES
      (8,40,49,'<appmsg><title>总结.docx</title><type>6</type><appattach><totallen>21</totallen>
      <md5>abcdef1234567890abcdef1234567890</md5></appattach></appmsg>',
      NULL,3,NULL,NULL,9007199254740993),
      (9,41,49,'<appmsg><title>已提交</title><type>57</type><refermsg>
      <content>请提交一份总结</content><displayname>老师</displayname>
      <svrid><![CDATA[9007199254740993]]></svrid></refermsg></appmsg>',
      NULL,2,NULL,NULL,9007199254740995),
      (10,42,10002,'',NULL,3,NULL,NULL,0);`);
    const messages = await getMessages("fixture", talker, { workbench: true, reverse: false });
    expect(messages).toHaveLength(3);
    expect(messages[0]).toMatchObject({serverId:"9007199254740993",seq:8,isSelf:false,
      file:{name:"总结.docx",size:21,md5:"abcdef1234567890abcdef1234567890"}});
    expect(messages[1]).toMatchObject({serverId:"9007199254740995",replyId:"9007199254740993",isSelf:true,content:"已提交"});
    expect(messages[2].serverId).toBeUndefined();
    expect(saveMessages).not.toHaveBeenCalled();
    expect(findRecalledMessage).not.toHaveBeenCalled();
    const bounded = await getMessages("fixture",talker,{startTime:41,endTime:41,workbench:true});
    expect(bounded.map(m=>m.seq)).toEqual([9]);
  });

  it("does not use sort_seq as an ID if the optional server column is absent",async()=>{
    db.exec(`CREATE TABLE ${table}(sort_seq,create_time,local_type,message_content,
      compress_content,status,source,packed_info_data);
      INSERT INTO ${table} VALUES (12,30,1,'teacher:'||char(10)||'notice',NULL,3,NULL,NULL)`);
    const [message] = await getMessages("fixture", talker, {workbench:true});
    expect(message.senderId).toBe("teacher");
    expect(message.serverId).toBeUndefined();
  });

  it("reports unreadable pages so a history request remains retryable", async()=>{
    db.exec(`CREATE TABLE ${table}(sort_seq)`);
    await expect(getMessages("fixture", talker, {workbench:true})).rejects.toThrow("Unable to read");
  });
});
