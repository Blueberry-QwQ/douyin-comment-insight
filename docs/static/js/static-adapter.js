/*
 * 静态展示版适配器（GitHub Pages）。
 *
 * 只在 window.__DOUYIN_STATIC_BUNDLE__ 存在时启用。它把动态页面里的
 * /api/dashboard、/api/comments、/api/insights 请求映射到预计算好的静态数据，
 * 因此 GitHub Pages 这样的纯静态托管也能保留筛选、搜索、分页与 AI 洞察展示。
 * 采集器、数据库与在线模型调用仍只在本地完整版中运行。
 */
(function () {
  "use strict";

  const bundle = window.__DOUYIN_STATIC_BUNDLE__;
  if (!bundle) return;

  function clone(value) {
    return JSON.parse(JSON.stringify(value));
  }

  function categoryOfVideo(videoId) {
    const video = (bundle.videos || []).find((item) => item.video_id === videoId);
    return video ? video.category : null;
  }

  function insightFor(category, videoId) {
    let key = "all";
    if (videoId) {
      const videoCategory = categoryOfVideo(videoId);
      if (videoCategory && bundle.insights[`category:${videoCategory}`]) {
        key = `category:${videoCategory}`;
      }
    } else if (category && bundle.insights[`category:${category}`]) {
      key = `category:${category}`;
    }
    return bundle.insights[key] || bundle.insights.all;
  }

  function parsePositiveInt(value, fallback) {
    const parsed = Number.parseInt(value, 10);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : fallback;
  }

  function filterComments(params) {
    const category = params.get("category") || "";
    const videoId = params.get("video_id") || "";
    const sentiment = params.get("sentiment") || "";
    const q = (params.get("q") || "").trim().toLowerCase();
    const start = params.get("start") || "";
    const end = params.get("end") || "";
    return (bundle.comments || []).filter((item) => {
      if (category && item.category !== category) return false;
      if (videoId && item.video_id !== videoId) return false;
      if (sentiment && item.sentiment !== sentiment) return false;
      if (start && (item.date || "") < start) return false;
      if (end && (item.date || "") > end) return false;
      if (q) {
        const haystack = `${item.text_raw || ""}\n${item.text_clean || ""}`.toLowerCase();
        if (!haystack.includes(q)) return false;
      }
      return true;
    });
  }

  function sortComments(items, sort) {
    const copy = [...items];
    if (sort === "likes") {
      copy.sort((a, b) => Number(b.like_count || 0) - Number(a.like_count || 0) || String(b.created_at || "").localeCompare(String(a.created_at || "")));
    } else if (sort === "oldest") {
      copy.sort((a, b) => String(a.created_at || "").localeCompare(String(b.created_at || "")) || Number(b.like_count || 0) - Number(a.like_count || 0));
    } else {
      copy.sort((a, b) => String(b.created_at || "").localeCompare(String(a.created_at || "")) || Number(b.like_count || 0) - Number(a.like_count || 0));
    }
    return copy;
  }

  function handleDashboard(params) {
    let key = "all";
    if (params.get("video_id")) key = `video:${params.get("video_id")}`;
    else if (params.get("category")) key = `category:${params.get("category")}`;
    const data = clone(bundle.dashboards[key] || bundle.dashboards.all);
    if (!data.videos) data.videos = clone(bundle.videos);
    if (!data.meta) data.meta = clone(bundle.meta);
    return data;
  }

  function handleComments(params) {
    const page = parsePositiveInt(params.get("page"), 1);
    const pageSize = Math.min(100, Math.max(1, parsePositiveInt(params.get("page_size"), 20)));
    const sort = params.get("sort") || "latest";
    const q = (params.get("q") || "").trim();
    const filtered = sortComments(filterComments(params), sort);
    const total = filtered.length;
    const pages = total ? Math.ceil(total / pageSize) : 0;
    const start = (page - 1) * pageSize;
    return {
      items: filtered.slice(start, start + pageSize),
      total,
      page,
      page_size: pageSize,
      pages,
      filters: {
        category: params.get("category"),
        video_id: params.get("video_id"),
        sentiment: params.get("sentiment"),
        start: params.get("start"),
        end: params.get("end"),
        q,
        sort,
      },
    };
  }

  async function staticRequest(url, options) {
    const target = new URL(url, window.location.href);
    const path = target.pathname.replace(/\/+$/, "");
    if (path.endsWith("/api/dashboard")) return handleDashboard(target.searchParams);
    if (path.endsWith("/api/comments")) return handleComments(target.searchParams);
    if (path.endsWith("/api/insights")) {
      const found = insightFor(target.searchParams.get("category"), target.searchParams.get("video_id"));
      if (!found) throw new Error("当前筛选范围暂无 AI 洞察缓存");
      return clone(found);
    }
    if (path.endsWith("/api/insights/generate")) {
      let body = {};
      try {
        body = JSON.parse(options && options.body ? options.body : "{}");
      } catch (err) {
        body = {};
      }
      const found = insightFor(body.category || null, body.video_id || null);
      if (!found) throw new Error("当前筛选范围暂无 AI 洞察缓存");
      const result = clone(found);
      result.notice = "静态展示版加载的是预生成 AI 洞察；实时重算需运行本地后端并配置模型接口。";
      return result;
    }
    if (path.endsWith("/api/videos")) {
      return { videos: clone(bundle.videos), meta: clone(bundle.meta) };
    }
    if (path.endsWith("/api/meta")) return clone(bundle.meta);
    if (path.endsWith("/api/health")) {
      return { ok: true, mode: "github-pages-static", exists: true };
    }
    throw new Error(`静态展示版不支持接口：${path}`);
  }

  window.__staticRequest = staticRequest;
})();
