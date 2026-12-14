import { describe, it, expect } from "vitest";
import {
  parseMessageRow,
  extractWords,
  extractAppMessage,
  getMediaTypeLabel,
  md5,
} from "../db/message-parser.js";

describe("message provenance", () => {
  it("reads file identity from XML, not the multiline display label", async () => {
    const xml = '<appmsg><title><![CDATA[通知.docx]]></title><type>6</type><des>大小\n21</des>' +
      '<appattach><totallen><![CDATA[21]]></totallen></appattach></appmsg>';
    const message = await parseMessageRow([1, 1, 49, xml], "x", true);
    expect(message.content).toContain("大小");
    expect(message.file).toMatchObject({name: "通知.docx", size: 21});
  });

  it("bounds the entire forwarded tree and keeps child identity separate", () => {
    const parse = (items: string) => extractAppMessage("<appmsg><title>记录</title><type>19</type>" +
      "<recorditem><![CDATA[<datalist>" + items + "</datalist>]]></recorditem></appmsg>");
    const file = '<dataitem datatype="8"><sourcename>老师</sourcename><sourcetime>10:30</sourcetime>' +
      '<datatitle>模板.docx</datatitle></dataitem>';
    const nested = (s: string) => '<dataitem datatype="17"><sourcename>小明</sourcename>' +
      '<recordxml><datalist>' + s + '</datalist></recordxml></dataitem>';
    expect(parse(nested(file)).forwardTree?.[0]).toMatchObject({sender: "小明", children: [
      {sender: "老师", time: "10:30", kind: "file", fileName: "模板.docx"},
    ]});
    const wide = parse(nested(file.repeat(201)));
    expect(wide.truncated).toBe(true);
    expect(wide.forwardTree?.[0].children).toHaveLength(199);
    let items = file;
    for (let i = 0; i < 8; i++) items = nested(items);
    const deep = parse(items);
    expect(deep.truncated).toBe(true);
    let depth = 0;
    for (let node = deep.forwardTree?.[0]; node; node = node.children?.[0]) depth++;
    expect(depth).toBe(6);
  });
  it("preserves both 64-bit IDs independently of the sort sequence", async () => {
    const raw = "<appmsg><title>已提交</title><type>57</type><refermsg><svrid>9007199254740993</svrid></refermsg></appmsg>";
    const message = await parseMessageRow([7, 1, 49, raw, null, 2, null, null, "9007199254740995"], "x");
    expect(message).toMatchObject({seq:7, serverId:"9007199254740995", replyId:"9007199254740993"});
  });
});

describe("extractWords", () => {
  it("should extract Chinese words", () => {
    const result = extractWords("今天天气真好");
    expect(result.length).toBeGreaterThan(0);
  });

  it("should filter stop words", () => {
    const result = extractWords("好的我知道了");
    expect(result).not.toContain("好");
    expect(result).not.toContain("的");
  });

  it("should filter pure numbers", () => {
    const result = extractWords("123 456");
    expect(result).toHaveLength(0);
  });

  it("should filter short segments", () => {
    const result = extractWords("a b c");
    expect(result).toHaveLength(0);
  });

  it("should return empty for empty input", () => {
    expect(extractWords("")).toHaveLength(0);
    expect(extractWords("   ")).toHaveLength(0);
  });
});

describe("extractAppMessage", () => {
  it("should extract title from app message", () => {
    const xml = '<appmsg><title>测试标题</title><type>5</type><url>http://example.com</url></appmsg>';
    const result = extractAppMessage(xml);
    expect(result.content).toBe("测试标题");
    expect(result.appType).toBe(5);
    expect(result.appUrl).toBe("http://example.com");
  });

  it("should handle refer message (type 57)", () => {
    const xml = '<appmsg><title>回复内容</title><type>57</type><refermsg><content>原始消息</content><displayname>张三</displayname></refermsg></appmsg>';
    const result = extractAppMessage(xml);
    expect(result.content).toContain("回复内容");
    expect(result.content).toContain("张三");
    expect(result.referContent).toBe("原始消息");
  });

  it("should handle file message (type 6)", () => {
    const xml = '<appmsg><title>文档.pdf</title><type>6</type><des>文件大小: 1MB</des></appmsg>';
    const result = extractAppMessage(xml);
    expect(result.content).toContain("[文件]");
    expect(result.content).toContain("文档.pdf");
  });

  it("should return raw content if no title match", () => {
    const result = extractAppMessage("plain text");
    expect(result.content).toBe("plain text");
  });
});

describe("getMediaTypeLabel", () => {
  it("should return correct labels", () => {
    expect(getMediaTypeLabel(3)).toBe("[图片]");
    expect(getMediaTypeLabel(34)).toBe("[语音]");
    expect(getMediaTypeLabel(43)).toBe("[视频]");
    expect(getMediaTypeLabel(47)).toBe("[表情]");
    expect(getMediaTypeLabel(49)).toBe("[文件]");
  });

  it("should return fallback for unknown types", () => {
    expect(getMediaTypeLabel(999)).toContain("消息类型");
  });
});

describe("md5", () => {
  it("should produce consistent MD5 hash", () => {
    const hash1 = md5("test_wxid");
    const hash2 = md5("test_wxid");
    expect(hash1).toBe(hash2);
    expect(hash1).toHaveLength(32);
    expect(hash1).toMatch(/^[0-9a-f]{32}$/);
  });

  it("should produce different hashes for different inputs", () => {
    expect(md5("a")).not.toBe(md5("b"));
  });
});
