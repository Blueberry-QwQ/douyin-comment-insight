(function () {
  "use strict";

  const { createApp, ref, reactive, computed, onMounted, onBeforeUnmount, nextTick } = Vue;

  const SENTIMENT = {
    positive: { label: "正向", color: "#43e3b5" },
    neutral: { label: "中性", color: "#7f8aa3" },
    negative: { label: "负向", color: "#ff4d6d" },
  };
  const EMOJI_TEXT = {
    "赞": "👍", "玫瑰": "🌹", "比心": "🫰", "爱心": "❤️", "鼓掌": "👏", "感谢": "🙏",
    "福": "🧧", "撒花": "🎉", "抱抱你": "🤗", "加油": "💪", "大笑": "😆", "偷笑": "🤭",
    "笑哭": "😂", "可爱": "🥰", "喜欢": "😍", "太开心": "😄", "心": "❤️", "666": "666",
    "中国赞": "👍", "胜利": "✌️", "握手": "🤝", "星星": "⭐", "祝福": "🧧", "流泪": "😢",
    "哭泣": "😭", "泣不成声": "😭", "伤心": "💔", "难过": "😔", "心碎": "💔", "愤怒": "😡",
    "发怒": "😡", "咒骂": "🤬", "讨厌": "🙄", "吐": "🤮", "恶心": "🤢", "惊恐": "😱",
    "害怕": "😨", "委屈": "🥺", "叹气": "😮‍💨", "无语": "😑", "裂开": "💔", "生病": "🤒",
    "困": "😴", "哈欠": "🥱", "白眼": "🙄", "傲慢": "😤", "尴尬": "😳", "流汗": "😓",
    "捂脸": "🤦", "打脸": "🤦", "眼含热泪": "🥹", "呲牙": "😁", "微笑": "🙂", "色": "😍",
    "狗头": "🐶", "灵机一动": "🤔", "红包": "🧧", "耶": "✌️", "拳头": "👊", "冷汗": "😰",
    "看": "👀", "酷拽": "😎", "不失礼貌的微笑": "🙂", "黄脸祈祷": "🙏", "黄脸干杯": "🍻",
    "贴贴": "🫂", "杀马特": "😎", "开心": "😄", "惊喜": "😲", "发呆": "😶", "闭嘴": "🤐",
  };
  const PALETTE = ["#36e6dc", "#ff5c7c", "#ffb648", "#a38cff", "#5aa7ff", "#42e2ae", "#ff8e5a", "#d884ff", "#77d6ff", "#f2d067"];
  const TOOLTIP_STYLE = {
    backgroundColor: "rgba(8, 12, 20, 0.96)",
    borderColor: "rgba(255, 255, 255, 0.12)",
    borderWidth: 1,
    padding: [10, 12],
    confine: true,
    textStyle: { color: "#eaf1fb", fontSize: 12, fontFamily: "Segoe UI, Microsoft YaHei, sans-serif" },
  };
  const AXIS_STYLE = {
    axisLine: { show: false },
    axisTick: { show: false },
    axisLabel: { color: "#7f8da4", fontSize: 11 },
    splitLine: { lineStyle: { color: "rgba(255, 255, 255, 0.06)", type: "dashed" } },
  };

  function toParts(iso, withTime) {
    if (!iso) return null;
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return null;
    const options = {
      timeZone: "Asia/Shanghai",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
    };
    if (!withTime) delete options.hour, delete options.minute;
    const formatter = new Intl.DateTimeFormat("en-GB", options);
    return Object.fromEntries(formatter.formatToParts(date).map((part) => [part.type, part.value]));
  }

  createApp({
    setup() {
      const dashboard = ref(null);
      const insights = ref(null);
      const loading = ref(true);
      const insightLoading = ref(false);
      const commentsLoading = ref(false);
      const error = ref("");
      const wordCloudFailed = ref(false);
      const toast = ref("");
      let toastTimer = null;

      const isDynamic = typeof window.__DOUYIN_STATIC_BUNDLE__ === "undefined";
      const initialParams = new URLSearchParams(window.location.search);
      const taskId = ref(isDynamic ? (initialParams.get("task_id") || null) : null);
      const taskContext = ref(null);
      const hasUrlMinLikes = initialParams.has("min_likes");
      const hasUrlTopPerVideo = initialParams.has("top_per_video");
      const minLikes = ref(parseLikeParam(initialParams.get("min_likes")));
      const topPerVideo = ref(parseLikeParam(initialParams.get("top_per_video")));
      const minLikesDraft = ref(minLikes.value || "");
      const topPerVideoDraft = ref(topPerVideo.value || "");

      const filters = reactive({ category: null, video_id: null });
      const comments = ref([]);
      const commentsTotal = ref(0);
      const commentsPage = ref(1);
      const commentsPages = ref(0);
      const commentsPageSize = 12;
      const commentSentiment = ref("");
      const commentQuery = ref("");
      const commentSort = ref("latest");

      const moodEl = ref(null);
      const timelineEl = ref(null);
      const wordEl = ref(null);
      const regionEl = ref(null);
      const hourEl = ref(null);
      const categoryEl = ref(null);
      const charts = {};

      const kpis = computed(() => {
        return (
          dashboard.value?.kpis || {
            videos: 0,
            comments: 0,
            meaningful: 0,
            positive_rate: 0,
            neutral_rate: 0,
            negative_rate: 0,
            meaningful_rate: 0,
            regions: 0,
            first_date: null,
            last_date: null,
          }
        );
      });
      const categoryOptions = computed(() => dashboard.value?.category_options || []);
      const categoryCounts = computed(() => {
        const counts = {};
        for (const video of dashboard.value?.videos || []) {
          counts[video.category] = (counts[video.category] || 0) + 1;
        }
        return counts;
      });
      const currentVideo = computed(() => {
        if (!filters.video_id || !dashboard.value) return null;
        return dashboard.value.videos.find((video) => video.video_id === filters.video_id) || null;
      });
      const galleryVideos = computed(() => {
        const videos = dashboard.value?.videos || [];
        if (filters.category) return videos.filter((video) => video.category === filters.category);
        return videos;
      });
      const sentimentLegend = computed(() =>
        (dashboard.value?.sentiment || []).map((item) => ({
          ...item,
          color: SENTIMENT[item.key]?.color || "#7f8aa3",
        }))
      );
      const hourlySeries = computed(() =>
        dashboard.value?.hourly?.length
          ? dashboard.value.hourly
          : Array.from({ length: 24 }, (_, hour) => ({ hour, count: 0 }))
      );
      const peakHour = computed(() => {
        const total = hourlySeries.value.reduce((sum, item) => sum + Number(item.count || 0), 0);
        if (!total) return null;
        return [...hourlySeries.value].sort((a, b) => Number(b.count) - Number(a.count))[0] || null;
      });
      const peakHourLabel = computed(() => {
        if (!peakHour.value) return "—";
        const hour = Number(peakHour.value.hour);
        return `${String(hour).padStart(2, "0")}:00–${String((hour + 1) % 24).padStart(2, "0")}:00`;
      });
      const peakHourCount = computed(() => Number(peakHour.value?.count || 0));
      const topRegion = computed(() => (dashboard.value?.regions || [])[0] || null);
      const allCategories = computed(() => dashboard.value?.categories || []);
      const topCategory = computed(() => {
        return [...allCategories.value]
          .filter((item) => Number(item.count || 0) > 0)
          .sort((a, b) => Number(b.positive_rate || 0) - Number(a.positive_rate || 0))[0] || null;
      });
      const dateRangeLabel = computed(() => {
        const first = kpis.value.first_date;
        const last = kpis.value.last_date;
        if (!first && !last) return "暂无时间信息";
        const a = formatDate(first);
        const b = formatDate(last);
        return a === b ? a : `${a} — ${b}`;
      });
      const sourceLine = computed(() => {
        const meta = dashboard.value?.meta;
        if (!meta) return "";
        return `数据构建：${formatDate(meta.build_at)}`;
      });
      const commentScopeLabel = computed(() =>
        dashboard.value?.meta?.include_replies === "1"
          ? "公开可见的一级评论与楼中楼"
          : "匿名可见的公开一级评论"
      );
      const likeFilterNote = computed(() => {
        const parts = [];
        if (minLikes.value) parts.push(`最低 ${minLikes.value} 赞`);
        if (topPerVideo.value) parts.push(`每视频 Top ${topPerVideo.value}`);
        return parts.length ? `高赞视图：${parts.join(" · ")}` : "";
      });
      const visiblePages = computed(() => {
        const total = commentsPages.value;
        const current = commentsPage.value;
        const start = Math.max(1, Math.min(current - 2, total - 4));
        const end = Math.min(total, start + 4);
        const pages = [];
        for (let p = start; p <= end; p += 1) pages.push(p);
        return pages;
      });

      function formatNumber(value) {
        const number = Number(value || 0);
        return new Intl.NumberFormat("zh-CN").format(number);
      }

      function parseLikeParam(value) {
        if (value === null || value === undefined || value === "" || value === "0") return null;
        const number = Number.parseInt(value, 10);
        return Number.isFinite(number) && number > 0 ? number : null;
      }

      function parseDraftLike(value, min, max, label) {
        if (value === "" || value === null || value === undefined) return null;
        const number = Number(value);
        if (!Number.isInteger(number)) throw new Error(`${label} 必须是整数`);
        if (number === 0) return null;
        if (number < min || number > max) throw new Error(`${label} 必须在 ${min}–${max} 之间`);
        return number;
      }

      function formatScore(value) {
        if (value === null || value === undefined) return "—";
        return Number(value).toFixed(2);
      }

      function displayText(text) {
        return String(text || "").replace(/\[([^\[\]]{1,12})\]/g, (match, token) => EMOJI_TEXT[token] || match);
      }

      function formatDate(iso) {
        if (!iso) return "—";
        if (/^\d{4}-\d{2}-\d{2}$/.test(iso)) return iso.replaceAll("-", ".");
        const parts = toParts(iso, false);
        return parts ? `${parts.year}.${parts.month}.${parts.day}` : "—";
      }

      function formatDateTime(iso) {
        if (!iso) return "—";
        if (/^\d{4}-\d{2}-\d{2}$/.test(iso)) return iso.slice(5).replace("-", "-");
        const parts = toParts(iso, true);
        return parts ? `${parts.month}-${parts.day} ${parts.hour}:${parts.minute}` : "—";
      }

      function sentimentLabel(key) {
        return SENTIMENT[key]?.label || "未知";
      }

      function sourceLabel(source) {
        return (
          {
            llm_api: "在线模型生成",
            dsh_cached: "DSH 预生成",
            dsh_agent: "DSH 模型离线生成",
            rule_fallback: "本地规则摘要",
          }[source] || "AI 缓存"
        );
      }

      function showToast(message, duration = 2600) {
        toast.value = message;
        window.clearTimeout(toastTimer);
        toastTimer = window.setTimeout(() => {
          toast.value = "";
        }, duration);
      }

      async function requestJson(url, options) {
        if (typeof window.__staticRequest === "function") {
          return window.__staticRequest(url, options);
        }
        const response = await fetch(url, options);
        let data = null;
        try {
          data = await response.json();
        } catch (err) {
          data = null;
        }
        if (!response.ok) {
          const errorObject = new Error(data?.error || `请求失败（HTTP ${response.status}）`);
          errorObject.status = response.status;
          throw errorObject;
        }
        return data;
      }

      function filterQuery() {
        const params = new URLSearchParams();
        if (filters.category) params.set("category", filters.category);
        if (filters.video_id) params.set("video_id", filters.video_id);
        if (isDynamic && taskId.value) {
          params.set("task_id", taskId.value);
          params.set("min_likes", String(minLikes.value || 0));
          params.set("top_per_video", String(topPerVideo.value || 0));
        }
        return params;
      }

      function chartFor(key, element) {
        if (!element) return null;
        if (!charts[key] || charts[key].isDisposed()) {
          charts[key] = echarts.init(element, null, { renderer: "canvas" });
        }
        return charts[key];
      }

      function emptyGraphic(text) {
        return {
          type: "text",
          left: "center",
          top: "middle",
          style: { text, fill: "#5e6a80", fontSize: 12, fontFamily: "Segoe UI, Microsoft YaHei, sans-serif" },
        };
      }

      function drawCharts() {
        if (!dashboard.value) return;
        const data = dashboard.value;
        const textStyle = { fontFamily: "Segoe UI, Microsoft YaHei, sans-serif", color: "#8996aa" };

        const moodChart = chartFor("mood", moodEl.value);
        if (moodChart) {
          moodChart.setOption(
            {
              textStyle,
              tooltip: { ...TOOLTIP_STYLE, trigger: "item", formatter: (p) => `${p.name}<br/><b>${formatNumber(p.value)}</b> 条 · ${p.percent}%` },
              series: [
                {
                  type: "pie",
                  radius: ["70%", "89%"],
                  center: ["50%", "52%"],
                  avoidLabelOverlap: false,
                  label: { show: false },
                  labelLine: { show: false },
                  itemStyle: { borderColor: "#0c111b", borderWidth: 4, borderRadius: 6 },
                  emphasis: { scale: true, scaleSize: 5, itemStyle: { shadowBlur: 22, shadowColor: "rgba(0,0,0,.35)" } },
                  data: data.sentiment.map((item) => ({
                    name: item.name,
                    value: item.value,
                    itemStyle: { color: SENTIMENT[item.key]?.color || "#7f8aa3" },
                  })),
                },
              ],
            },
            true
          );
        }

        const timelineChart = chartFor("timeline", timelineEl.value);
        if (timelineChart) {
          const rows = data.timeline || [];
          timelineChart.setOption(
            {
              textStyle,
              tooltip: {
                ...TOOLTIP_STYLE,
                trigger: "axis",
                axisPointer: { type: "line", lineStyle: { color: "rgba(255,255,255,.18)" } },
                formatter: (params) => {
                  const list = Array.isArray(params) ? params : [params];
                  if (!list.length) return "";
                  const heading = `<b>${rows[list[0].dataIndex]?.date || list[0].axisValue}</b>`;
                  return [heading, ...list.map((p) => `${p.marker}${p.seriesName}：<b>${p.value}</b> 条`)].join("<br/>");
                },
              },
              legend: { right: 4, top: 0, itemWidth: 10, itemHeight: 6, itemGap: 16, textStyle: { color: "#8d9ab0", fontSize: 11 } },
              grid: { left: 6, right: 16, top: 32, bottom: 8, containLabel: true },
              xAxis: {
                type: "category",
                boundaryGap: false,
                data: rows.map((row) => (row.date || "").slice(5).replace("-", ".")),
                axisLabel: { color: "#7f8da4", fontSize: 11, margin: 12 },
                axisLine: { lineStyle: { color: "rgba(255,255,255,.12)" } },
                axisTick: { show: false },
              },
              yAxis: {
                type: "value",
                minInterval: 1,
                ...AXIS_STYLE,
                axisLabel: { color: "#7f8da4", fontSize: 11 },
                splitLine: { lineStyle: { color: "rgba(255,255,255,.055)", type: "dashed" } },
              },
              series: [
                { key: "positive", name: "正向", color: "#43e3b5" },
                { key: "neutral", name: "中性", color: "#7f8aa3" },
                { key: "negative", name: "负向", color: "#ff4d6d" },
              ].map((item) => ({
                name: item.name,
                type: "line",
                stack: "total",
                smooth: 0.32,
                symbol: "circle",
                symbolSize: 5,
                showSymbol: false,
                lineStyle: { width: 2, color: item.color },
                itemStyle: { color: item.color },
                areaStyle: {
                  color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
                    { offset: 0, color: hexToRgba(item.color, 0.24) },
                    { offset: 1, color: hexToRgba(item.color, 0.015) },
                  ]),
                },
                data: rows.map((row) => Number(row[item.key] || 0)),
              })),
              graphic: rows.length ? [] : [emptyGraphic("当前筛选范围暂无时间样本")],
            },
            true
          );
        }

        if (wordCloudFailed.value) {
          // keep fallback tags visible
        } else {
          const wordChart = chartFor("word", wordEl.value);
          if (wordChart) {
            try {
              const words = (data.keywords || []).slice(0, 52).map((word, index) => ({
                name: word.name,
                value: word.value,
                textStyle: { color: PALETTE[index % PALETTE.length] },
              }));
              wordChart.setOption(
                {
                  tooltip: {
                    ...TOOLTIP_STYLE,
                    trigger: "item",
                    formatter: (p) => `${p.name}<br/>TF-IDF 权重 <b>${Number(p.value).toFixed(2)}</b>`,
                  },
                  series: [
                    {
                      type: "wordCloud",
                      shape: "circle",
                      left: "center",
                      top: "center",
                      width: "98%",
                      height: "94%",
                      gridSize: 9,
                      sizeRange: [13, 52],
                      rotationRange: [-28, 28],
                      rotationStep: 14,
                      drawOutOfBound: false,
                      layoutAnimation: true,
                      textStyle: { fontFamily: "Microsoft YaHei, Segoe UI, sans-serif", fontWeight: "bold" },
                      emphasis: { textStyle: { color: "#ffffff", textShadowBlur: 12, textShadowColor: "rgba(37,244,238,.35)" } },
                      data: words,
                    },
                  ],
                  graphic: words.length ? [] : [emptyGraphic("当前范围暂无足够的关键词")],
                },
                true
              );
            } catch (err) {
              wordCloudFailed.value = true;
              wordChart.dispose();
              delete charts.word;
            }
          }
        }

        const regionChart = chartFor("region", regionEl.value);
        if (regionChart) {
          const rows = [...(data.regions || [])].slice(0, 8).reverse();
          regionChart.setOption(
            {
              textStyle,
              tooltip: {
                ...TOOLTIP_STYLE,
                trigger: "axis",
                axisPointer: { type: "shadow", shadowStyle: { color: "rgba(255,255,255,.04)" } },
                formatter: (params) => {
                  const item = rows[params[0]?.dataIndex];
                  return item ? `${item.region}<br/>评论 <b>${item.count}</b> 条 · 平均情绪分 ${Number(item.avg_sentiment).toFixed(2)}` : "";
                },
              },
              grid: { left: 8, right: 30, top: 4, bottom: 4, containLabel: true },
              xAxis: { type: "value", ...AXIS_STYLE, axisLabel: { show: false }, splitLine: { show: false } },
              yAxis: {
                type: "category",
                data: rows.map((row) => row.region),
                axisLine: { show: false },
                axisTick: { show: false },
                axisLabel: { color: "#9ba8bc", fontSize: 11 },
              },
              series: [
                {
                  type: "bar",
                  barWidth: 10,
                  showBackground: true,
                  backgroundStyle: { color: "rgba(255,255,255,.035)", borderRadius: 20 },
                  itemStyle: {
                    borderRadius: [0, 20, 20, 0],
                    color: new echarts.graphic.LinearGradient(0, 0, 1, 0, [
                      { offset: 0, color: "#23827d" },
                      { offset: 1, color: "#41eee2" },
                    ]),
                  },
                  label: { show: true, position: "right", color: "#c4d3e3", fontSize: 11, fontWeight: 600 },
                  data: rows.map((row) => row.count),
                },
              ],
              graphic: rows.length ? [] : [emptyGraphic("当前范围暂无地域标签")],
            },
            true
          );
        }

        const hourChart = chartFor("hour", hourEl.value);
        if (hourChart) {
          const rows = hourlySeries.value;
          const peak = peakHour.value?.hour;
          const hourTotal = rows.reduce((sum, row) => sum + Number(row.count || 0), 0);
          hourChart.setOption(
            {
              textStyle,
              tooltip: {
                ...TOOLTIP_STYLE,
                trigger: "axis",
                axisPointer: { type: "shadow", shadowStyle: { color: "rgba(255,255,255,.04)" } },
                formatter: (params) => {
                  const row = rows[params[0]?.dataIndex];
                  if (!row) return "";
                  return `${String(row.hour).padStart(2, "0")}:00–${String((Number(row.hour) + 1) % 24).padStart(2, "0")}:00<br/>评论 <b>${row.count}</b> 条`;
                },
              },
              grid: { left: 4, right: 6, top: 12, bottom: 6, containLabel: true },
              xAxis: {
                type: "category",
                data: rows.map((row) => String(row.hour).padStart(2, "0")),
                axisLabel: { color: "#7f8da4", fontSize: 10, interval: 3, formatter: (value) => `${value}:00` },
                axisLine: { lineStyle: { color: "rgba(255,255,255,.10)" } },
                axisTick: { show: false },
              },
              yAxis: {
                type: "value",
                minInterval: 1,
                axisLine: { show: false },
                axisTick: { show: false },
                axisLabel: { color: "#7f8da4", fontSize: 10 },
                splitLine: { lineStyle: { color: "rgba(255,255,255,.055)", type: "dashed" } },
              },
              series: [
                {
                  type: "bar",
                  barWidth: "55%",
                  data: rows.map((row) => ({
                    value: row.count,
                    itemStyle: {
                      color:
                        row.hour === peak
                          ? new echarts.graphic.LinearGradient(0, 0, 0, 1, [
                              { offset: 0, color: "#ffb648" },
                              { offset: 1, color: "rgba(255,182,72,.35)" },
                            ])
                          : new echarts.graphic.LinearGradient(0, 0, 0, 1, [
                              { offset: 0, color: "#27bdb5" },
                              { offset: 1, color: "rgba(39,189,181,.14)" },
                            ]),
                      borderRadius: [4, 4, 0, 0],
                    },
                  })),
                },
              ],
              graphic: hourTotal ? [] : [emptyGraphic("当前范围暂无时段数据")],
            },
            true
          );
        }

        const categoryChart = chartFor("category", categoryEl.value);
        if (categoryChart) {
          const rows = [...allCategories.value].filter((row) => row.count > 0).slice(0, 7).reverse();
          categoryChart.setOption(
            {
              textStyle,
              tooltip: {
                ...TOOLTIP_STYLE,
                trigger: "axis",
                axisPointer: { type: "shadow", shadowStyle: { color: "rgba(255,255,255,.04)" } },
                formatter: (params) => {
                  const row = rows[params[0]?.dataIndex];
                  return row ? `${row.category}<br/>正向率 <b>${row.positive_rate}%</b> · 样本 ${row.count} 条<br/>平均情绪分 ${Number(row.avg_sentiment).toFixed(2)}` : "";
                },
              },
              grid: { left: 8, right: 40, top: 4, bottom: 4, containLabel: true },
              xAxis: { type: "value", max: 100, show: false, splitLine: { show: false } },
              yAxis: {
                type: "category",
                data: rows.map((row) => row.category),
                axisLine: { show: false },
                axisTick: { show: false },
                axisLabel: { color: "#9ba8bc", fontSize: 11 },
              },
              series: [
                {
                  type: "bar",
                  barWidth: 10,
                  showBackground: true,
                  backgroundStyle: { color: "rgba(255,255,255,.035)", borderRadius: 20 },
                  itemStyle: { borderRadius: [0, 20, 20, 0] },
                  label: { show: true, position: "right", color: "#d1dfee", fontSize: 11, formatter: (p) => `${p.value}%` },
                  data: rows.map((row, index) => ({
                    value: row.positive_rate,
                    itemStyle: {
                      color: new echarts.graphic.LinearGradient(0, 0, 1, 0, [
                        { offset: 0, color: hexToRgba(PALETTE[index % PALETTE.length], 0.45) },
                        { offset: 1, color: PALETTE[index % PALETTE.length] },
                      ]),
                    },
                  })),
                },
              ],
              graphic: rows.length ? [] : [emptyGraphic("暂无领域对比数据")],
            },
            true
          );
        }
      }

      function resizeCharts() {
        Object.values(charts).forEach((chart) => {
          if (chart && !chart.isDisposed()) chart.resize();
        });
      }

      async function loadDashboard() {
        loading.value = true;
        error.value = "";
        try {
          const params = filterQuery();
          const data = await requestJson(`/api/dashboard${params.toString() ? "?" + params.toString() : ""}`);
          dashboard.value = data;
          await nextTick();
          drawCharts();
        } catch (err) {
          error.value = `看板数据加载失败：${err.message}`;
        } finally {
          loading.value = false;
        }
      }

      async function loadInsights() {
        insightLoading.value = true;
        insights.value = null;
        try {
          const params = filterQuery();
          const data = await requestJson(`/api/insights${params.toString() ? "?" + params.toString() : ""}`);
          insights.value = data;
        } catch (err) {
          if (err.status !== 404) {
            insights.value = null;
          }
        } finally {
          insightLoading.value = false;
        }
      }

      async function refreshInsight() {
        insightLoading.value = true;
        try {
          const data = await requestJson("/api/insights/generate", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              category: filters.category,
              video_id: filters.video_id,
              task_id: taskId.value,
              min_likes: minLikes.value,
              top_per_video: topPerVideo.value,
            }),
          });
          insights.value = data;
          if (data.notice) showToast(data.notice, 4600);
          else showToast("AI 洞察已更新");
        } catch (err) {
          showToast(err.message || "AI 接口暂不可用", 4200);
        } finally {
          insightLoading.value = false;
        }
      }

      async function loadComments() {
        commentsLoading.value = true;
        try {
          const params = new URLSearchParams({
            page: String(commentsPage.value),
            page_size: String(commentsPageSize),
            sort: commentSort.value,
          });
          for (const [key, value] of filterQuery()) params.set(key, value);
          if (commentSentiment.value) params.set("sentiment", commentSentiment.value);
          if (commentQuery.value.trim()) params.set("q", commentQuery.value.trim());
          const data = await requestJson(`/api/comments?${params.toString()}`);
          comments.value = data.items || [];
          commentsTotal.value = Number(data.total || 0);
          commentsPage.value = Number(data.page || 1);
          commentsPages.value = Number(data.pages || 0);
        } catch (err) {
          comments.value = [];
          commentsTotal.value = 0;
          commentsPages.value = 0;
          showToast(`评论加载失败：${err.message}`, 3500);
        } finally {
          commentsLoading.value = false;
        }
      }

      async function reloadAll() {
        commentQuery.value = "";
        commentSentiment.value = "";
        commentsPage.value = 1;
        await Promise.all([loadDashboard(), loadInsights(), loadComments()]);
      }

      async function setCategory(category) {
        if (filters.category === category) return;
        filters.category = category;
        filters.video_id = null;
        await reloadAll();
      }

      async function setVideo(videoId) {
        filters.video_id = filters.video_id === videoId ? null : videoId;
        filters.category = null;
        await reloadAll();
      }

      async function resetView() {
        if (!filters.category && !filters.video_id) return;
        filters.category = null;
        filters.video_id = null;
        await reloadAll();
      }

      async function applySearch() {
        commentsPage.value = 1;
        await loadComments();
      }

      async function clearSearch() {
        commentQuery.value = "";
        commentsPage.value = 1;
        await loadComments();
      }

      async function setCommentSentiment(sentiment) {
        if (commentSentiment.value === sentiment) return;
        commentSentiment.value = sentiment;
        commentsPage.value = 1;
        await loadComments();
      }

      async function applySort() {
        commentsPage.value = 1;
        await loadComments();
      }

      async function goPage(page) {
        if (page < 1 || page > commentsPages.value || page === commentsPage.value) return;
        commentsPage.value = page;
        await loadComments();
      }

      function syncTaskUrl() {
        if (!isDynamic) return;
        const params = new URLSearchParams(window.location.search);
        if (taskId.value) params.set("task_id", taskId.value);
        else params.delete("task_id");
        params.set("min_likes", String(minLikes.value || 0));
        params.set("top_per_video", String(topPerVideo.value || 0));
        const query = params.toString();
        window.history.replaceState(null, "", window.location.pathname + (query ? "?" + query : "") + window.location.hash);
      }

      async function applyLikeFilters() {
        let nextMin;
        let nextTop;
        try {
          nextMin = parseDraftLike(minLikesDraft.value, 0, 10_000_000, "全局最低点赞");
          nextTop = parseDraftLike(topPerVideoDraft.value, 1, 200, "每视频 Top N");
        } catch (err) {
          showToast(err.message, 3600);
          return;
        }
        minLikes.value = nextMin;
        topPerVideo.value = nextTop;
        minLikesDraft.value = nextMin || "";
        topPerVideoDraft.value = nextTop || "";
        syncTaskUrl();
        await reloadAll();
        showToast(likeFilterNote.value || "已显示全部评论样本");
      }

      async function clearLikeFilters() {
        minLikes.value = null;
        topPerVideo.value = null;
        minLikesDraft.value = "";
        topPerVideoDraft.value = "";
        syncTaskUrl();
        await reloadAll();
        showToast("已清除高赞筛选");
      }

      function onCoverError(video) {
        video.cover = null;
      }

      function hexToRgba(hex, alpha) {
        const value = hex.replace("#", "");
        const bigint = parseInt(value.length === 3 ? value.split("").map((c) => c + c).join("") : value, 16);
        const r = (bigint >> 16) & 255;
        const g = (bigint >> 8) & 255;
        const b = bigint & 255;
        return `rgba(${r}, ${g}, ${b}, ${alpha})`;
      }

      onMounted(async () => {
        window.addEventListener("resize", resizeCharts);
        if (taskId.value) {
          try {
            const data = await requestJson(`/api/tasks/${encodeURIComponent(taskId.value)}`);
            taskContext.value = data.task;
            const options = data.task.options || {};
            if (!hasUrlMinLikes && options.min_likes !== null && options.min_likes !== undefined) {
              minLikes.value = Number(options.min_likes) || null;
            }
            if (!hasUrlTopPerVideo && options.top_per_video !== null && options.top_per_video !== undefined) {
              topPerVideo.value = Number(options.top_per_video) || null;
            }
            minLikesDraft.value = minLikes.value || "";
            topPerVideoDraft.value = topPerVideo.value || "";
            syncTaskUrl();
          } catch (err) {
            taskContext.value = null;
            error.value = `无法读取采集任务：${err.message}`;
          }
        }
        await Promise.all([loadDashboard(), loadInsights(), loadComments()]);
      });

      onBeforeUnmount(() => {
        window.removeEventListener("resize", resizeCharts);
        window.clearTimeout(toastTimer);
        Object.values(charts).forEach((chart) => {
          if (chart && !chart.isDisposed()) chart.dispose();
        });
      });

      return {
        dashboard,
        insights,
        loading,
        insightLoading,
        commentsLoading,
        error,
        wordCloudFailed,
        toast,
        filters,
        kpis,
        categoryOptions,
        categoryCounts,
        currentVideo,
        galleryVideos,
        sentimentLegend,
        peakHourLabel,
        peakHourCount,
        topRegion,
        allCategories,
        topCategory,
        dateRangeLabel,
        sourceLine,
        visiblePages,
        comments,
        commentsTotal,
        commentsPage,
        commentsPages,
        commentsPageSize,
        commentSentiment,
        commentQuery,
        commentSort,
        isDynamic,
        taskContext,
        minLikes,
        topPerVideo,
        minLikesDraft,
        topPerVideoDraft,
        commentScopeLabel,
        likeFilterNote,
        moodEl,
        timelineEl,
        wordEl,
        regionEl,
        hourEl,
        categoryEl,
        formatNumber,
        formatScore,
        displayText,
        formatDate,
        formatDateTime,
        sentimentLabel,
        sourceLabel,
        setCategory,
        setVideo,
        resetView,
        refreshInsight,
        applySearch,
        clearSearch,
        setCommentSentiment,
        applySort,
        goPage,
        applyLikeFilters,
        clearLikeFilters,
        onCoverError,
      };
    },
  }).mount("#app");
})();
