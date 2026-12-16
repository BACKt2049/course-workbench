import type { AppArticle, Message } from "../db/models.js";

function richPayload(m: Message) {
  const { type, appType, forwardTree, truncated } = m;
  const key = m.mediaPath?.replace(/\\/g, "/") || "";
  const pattern = type === 3 ? /^msg\/attach\/[a-f0-9]{32}\/\d{4}-\d{2}\/Img\/[a-f0-9]{32}$/i
                             : /^msg\/video\/\d{4}-\d{2}\/[a-f0-9]{32}$/i;
  const media = type === 3 || type === 43 ? {
    kind: type === 3 ? "image" : "video", mediaPath: pattern.test(key) ? key : undefined,
  } : undefined;
  const voice = type === 34 ? {
    duration: m.voiceDuration, transcript: m.voiceText, transcriptSource: m.voiceText ? "wechat" : undefined,
  } : undefined;
  const articles: AppArticle[] = [];
  if (type === 1) {
    const urls = m.content.match(/https?:\/\/[^\s<>"'，。；）]+/gi) || [];
    articles.push(...urls.slice(0, 10).map(url => ({title: "", url})));
  } else if (type === 49 && appType !== 57 && appType !== 19 && appType !== 6) {
    articles.push(...(m.appArticles || [{ title: m.appTitle || "", url: m.appUrl,
      description: m.appDescription, author: m.appAuthor }]));
  }
  const links = articles.flatMap(({title, url, description, author}) => {
    if (!url || !/^https?:\/\/[^/\\\s]/i.test(url) || /[\s\\\x00-\x1f]/.test(url)) return [];
    try {
      const parsed = new URL(url);
      if (!parsed.hostname || parsed.username || parsed.password) return [];
    } catch { return []; }
    return [{title, url, description: description || "", author: author || ""}];
  });
  return {appType, media, links, voice, forwardTree, truncated};
}

export function workbenchMessage(m: Message, rich: boolean) {
  const {seq, serverId, replyId, senderId, file, time, talker, sender, isSelf, type, content} = m;
  const base = {seq, serverId, replyId, senderId, file, time, talker, sender, isSelf, type, content};
  return rich ? {...base, ...richPayload(m)} : base;
}
