(function () {
  "use strict";

  const { createApp, ref, reactive, computed, onMounted, onBeforeUnmount } = Vue;
  const MAX_VIDEOS = 20;
  const ACTIVE = new Set(["queued", "discovering", "running", "cancelling"]);
  const AUTH_ACTIVE = new Set(["opening", "waiting", "saving", "cancelling"]);
  const AUTH_HEADERS = { "X-DOU-PULSE-LOCAL": "1" };
  const AUTH_STATUS_LABELS = {
    not_logged_in: "未保存登录态",
    opening: "启动登录窗口",
    waiting: "等待你扫码",
    saving: "保存登录态",
    cancelling: "正在取消",
    saved: "本机已保存",
    invalid: "登录态已失效",
    failed: "登录窗口失败",
    cancelled: "登录窗口已取消",
  };
  const DEFAULT_AUTH = {
    state: "not_logged_in",
    logged_in: false,
    active: false,
    message: "正在读取本机登录状态…",
    error: null,
    available: true,
    profile_dir: "",
    profile_present: false,
    can_cleanup: false,
    saved_at: null,
    limits: { anonymous: 10, authenticated_default: 30, authenticated_max: 100 },
  };
  const STATUS_LABELS = {
    queued: "排队中",
    discovering: "检索候选",
    candidate_ready: "待确认",
    running: "采集中",
    cancelling: "取消中",
    completed: "已完成",
    failed: "失败",
    cancelled: "已取消",
  };
  const MODE_LABELS = {
    video: "单视频",
    links: "视频列表",
    author: "博主系列",
    domain: "领域候选",
  };
  const ORIGIN_LABELS = {
    baseline_domain: "领域种子",
    related_public: "相关推荐",
    author_page: "博主作品",
  };
  const MODE_OPTIONS = [
    {
      key: "video",
      title: "单个视频",
      short: "链接或 ID",
      inputLabel: "视频链接或视频 ID",
      placeholder: "https://www.douyin.com/video/… 或 15–22 位视频 ID",
      action: "开始采集这个视频",
      hint: "支持抖音视频链接、分享文本中的视频 ID。一级评论上限由上方访问方式决定：匿名约 10 条，本机登录态可按需提高；楼中楼默认关闭。",
    },
    {
      key: "links",
      title: "视频列表",
      short: "批量指定",
      inputLabel: "视频链接或 ID 列表（每行一个）",
      placeholder: "每行一个视频链接或 ID，也支持逗号分隔；最多 20 个。",
      action: "开始采集视频列表",
      hint: "适合在博主检索受页面限制时作为稳妥替代。一次最多 20 个视频，统一使用同一套高赞与回复设置。",
    },
    {
      key: "author",
      title: "博主系列",
      short: "主页候选",
      inputLabel: "博主主页链接",
      placeholder: "https://www.douyin.com/user/…",
      action: "检索博主作品",
      hint: "先按匿名公开页读取主页上当前可获取的作品，列出候选后再由你确认。候选检索不使用登录态；匿名页面可能只显示首批作品，不保证读取全部历史视频。",
    },
    {
      key: "domain",
      title: "领域候选",
      short: "高赞候选",
      inputLabel: "领域",
      placeholder: "例如：科技AI、健身跟练、手工创意",
      action: "检索领域候选",
      hint: "抖音搜索页当前可能触发验证码，不使用绕过方式；领域候选来自基线领域种子及公开相关推荐，并按点赞数整理，并非全平台榜单。候选检索不使用登录态，确认后才会采集。",
    },
  ];

  createApp({
    setup() {
      const form = reactive({
        mode: "video",
        inputs: { video: "", links: "", author: "", domain: "" },
        label: "",
        include_replies: false,
        reply_limit: 30,
        min_likes: "",
        top_per_video: "",
        author_sort: "likes",
        candidate_limit: 20,
        viewer_mode: "anonymous",
        max_comments: 30,
      });
      const categories = ref([]);
      const formError = ref("");
      const submitting = ref(false);
      const starting = ref(false);
      const cancelling = ref(false);
      const task = ref(null);
      const tasks = ref([]);
      const selectedIds = ref([]);
      const quickCount = ref(5);
      const auth = ref({ ...DEFAULT_AUTH, limits: { ...DEFAULT_AUTH.limits } });
      const authError = ref("");
      const authBusy = ref(false);
      let pollTimer = null;
      let polling = false;
      let authPollTimer = null;
      let authPolling = false;
      let authPollFailures = 0;

      const modeOptions = MODE_OPTIONS;
      const maxVideos = MAX_VIDEOS;
      const activeMode = computed(() => MODE_OPTIONS.find((item) => item.key === form.mode) || MODE_OPTIONS[0]);
      const needsDiscovery = computed(() => form.mode === "author" || form.mode === "domain");
      const authActive = computed(() => AUTH_ACTIVE.has(auth.value.state) || Boolean(auth.value.active));
      const authLabel = computed(() => AUTH_STATUS_LABELS[auth.value.state] || auth.value.state || "状态未知");
      const authBadgeClass = computed(() => {
        const state = auth.value.state;
        if (state === "saved") return "completed";
        if (state === "failed" || state === "invalid") return "failed";
        if (state === "cancelled") return "cancelled";
        if (state === "opening" || state === "waiting" || state === "saving" || state === "cancelling") return "running";
        return "";
      });
      const loginButtonLabel = computed(() => {
        return ["failed", "invalid", "cancelled"].includes(auth.value.state) ? "重新打开登录窗口" : "打开登录窗口";
      });
      const currentInput = computed({
        get: () => form.inputs[form.mode] || "",
        set: (value) => {
          form.inputs[form.mode] = value;
        },
      });
      const progressPercent = computed(() => {
        const current = task.value;
        if (!current) return 0;
        if (current.status === "completed" || current.status === "candidate_ready") return 100;
        if (current.status === "failed" || current.status === "cancelled") return 100;
        const progress = current.progress || {};
        const total = Number(progress.total || 0);
        const done = Number(progress.current || 0);
        if (total > 0) return Math.max(0, Math.min(99, Math.round((done / total) * 100)));
        return current.status === "queued" ? 2 : current.status === "cancelling" ? 90 : 15;
      });

      async function api(url, options) {
        const response = await fetch(url, options);
        let data = null;
        try {
          data = await response.json();
        } catch (err) {
          data = null;
        }
        if (!response.ok) {
          const error = new Error(data?.error || `请求失败（HTTP ${response.status}）`);
          error.status = response.status;
          throw error;
        }
        return data;
      }

      function isActiveStatus(status) {
        return ACTIVE.has(status);
      }

      function statusLabel(status) {
        return STATUS_LABELS[status] || status || "未知";
      }

      function modeLabel(mode) {
        return MODE_LABELS[mode] || mode || "";
      }

      function originLabel(origin) {
        return ORIGIN_LABELS[origin] || "候选视频";
      }

      function viewerLabel(mode) {
        return mode === "authenticated" ? "本机登录态（只读）" : "匿名";
      }

      function formatNumber(value) {
        return new Intl.NumberFormat("zh-CN").format(Number(value || 0));
      }

      function formatDate(value) {
        if (!value) return "时间未知";
        const date = new Date(value);
        if (Number.isNaN(date.getTime())) return String(value).slice(0, 10);
        return new Intl.DateTimeFormat("zh-CN", {
          timeZone: "Asia/Shanghai",
          year: "numeric",
          month: "2-digit",
          day: "2-digit",
        }).format(date);
      }

      function formatDateTime(value) {
        if (!value) return "时间未知";
        const date = new Date(value);
        if (Number.isNaN(date.getTime())) return String(value).replace("T", " ").slice(0, 16);
        return new Intl.DateTimeFormat("zh-CN", {
          timeZone: "Asia/Shanghai",
          month: "2-digit",
          day: "2-digit",
          hour: "2-digit",
          minute: "2-digit",
          hourCycle: "h23",
        }).format(date);
      }

      function stopPolling() {
        if (pollTimer) {
          window.clearInterval(pollTimer);
          pollTimer = null;
        }
      }

      function stopAuthPolling() {
        if (authPollTimer) {
          window.clearInterval(authPollTimer);
          authPollTimer = null;
        }
      }

      function ensureAuthPolling() {
        if (!authPollTimer) {
          authPollTimer = window.setInterval(() => loadAuth(true), 1000);
        }
      }

      function applyAuth(next) {
        const merged = {
          ...DEFAULT_AUTH,
          ...(auth.value || {}),
          ...(next || {}),
          limits: { ...DEFAULT_AUTH.limits, ...((auth.value && auth.value.limits) || {}), ...((next && next.limits) || {}) },
        };
        auth.value = merged;
        if (!merged.logged_in && form.viewer_mode === "authenticated") {
          form.viewer_mode = "anonymous";
        }
        if (merged.active) {
          ensureAuthPolling();
        } else {
          stopAuthPolling();
        }
      }

      async function loadAuth(silent = false) {
        try {
          const data = await api("/api/auth/status");
          authPollFailures = 0;
          applyAuth(data.auth);
          if (silent !== true) authError.value = "";
        } catch (err) {
          if (silent === true) {
            authPollFailures += 1;
            if (authPollFailures >= 5) stopAuthPolling();
          } else {
            authError.value = `读取登录状态失败：${err.message}`;
          }
        }
      }

      async function startLogin() {
        authError.value = "";
        authBusy.value = true;
        try {
          const data = await api("/api/auth/login", { method: "POST", headers: AUTH_HEADERS });
          applyAuth(data.auth);
        } catch (err) {
          authError.value = err.message || "打开登录窗口失败";
          await loadAuth(true);
        } finally {
          authBusy.value = false;
        }
      }

      async function cancelLogin() {
        authError.value = "";
        authBusy.value = true;
        try {
          const data = await api("/api/auth/cancel", { method: "POST", headers: AUTH_HEADERS });
          applyAuth(data.auth);
        } catch (err) {
          authError.value = err.message || "取消登录失败";
        } finally {
          authBusy.value = false;
        }
      }

      async function logoutAuth() {
        authError.value = "";
        authBusy.value = true;
        try {
          const data = await api("/api/auth/logout", { method: "POST", headers: AUTH_HEADERS });
          applyAuth(data.auth);
        } catch (err) {
          authError.value = err.message || "清理登录态失败";
          await loadAuth(true);
        } finally {
          authBusy.value = false;
        }
      }

      async function pollTask() {
        if (polling || !task.value) return;
        const current = task.value;
        if (!isActiveStatus(current.status)) {
          stopPolling();
          return;
        }
        polling = true;
        try {
          const data = await api(`/api/tasks/${encodeURIComponent(current.task_id)}`);
          if (!task.value || task.value.task_id !== data.task.task_id) return;
          const wasActive = isActiveStatus(task.value.status);
          applyTask(data.task);
          if (wasActive && !isActiveStatus(data.task.status)) {
            await Promise.all([loadTasks(), loadAuth(true)]);
          }
        } catch (err) {
          // A transient poll failure should not destroy the current task view.
        } finally {
          polling = false;
        }
      }

      function ensurePolling() {
        if (!pollTimer) {
          pollTimer = window.setInterval(pollTask, 1300);
        }
      }

      function applyTask(next) {
        const previous = task.value;
        const switched = !previous || previous.task_id !== next.task_id;
        if (switched && next.mode && MODE_LABELS[next.mode]) {
          form.mode = next.mode;
          if (!form.inputs[form.mode] && next.input) form.inputs[form.mode] = next.input;
          formError.value = "";
        }
        task.value = next;
        if (switched || next.status === "candidate_ready") {
          selectedIds.value = Array.isArray(next.selected_video_ids) ? [...next.selected_video_ids] : [];
          if (next.status === "candidate_ready") selectedIds.value = [];
        }
        if (isActiveStatus(next.status)) {
          ensurePolling();
        } else {
          stopPolling();
        }
      }

      async function loadTask(taskId) {
        try {
          const data = await api(`/api/tasks/${encodeURIComponent(taskId)}`);
          applyTask(data.task);
          formError.value = "";
        } catch (err) {
          formError.value = `读取任务失败：${err.message}`;
        }
      }

      async function loadTasks() {
        try {
          const data = await api("/api/tasks?limit=20");
          tasks.value = data.tasks || [];
        } catch (err) {
          // Keep the form usable even if the history list is temporarily unavailable.
        }
      }

      async function loadCategories() {
        try {
          const data = await api("/api/videos");
          categories.value = [...new Set((data.videos || []).map((item) => item.category).filter(Boolean))];
        } catch (err) {
          categories.value = [];
        }
      }

      function clearFormError() {
        formError.value = "";
      }

      function setMode(mode) {
        if (form.mode === mode) return;
        form.mode = mode;
        clearFormError();
        if (form.mode !== "domain") {
          // Keep typed input per mode; no destructive reset.
        }
      }

      function parseOptionalInt(value, label, { allowEmpty = true, min = 0, max = 1_000_000 } = {}) {
        if (value === "" || value === null || value === undefined) {
          if (allowEmpty) return null;
          throw new Error(`${label} 不能为空`);
        }
        const number = Number(value);
        if (!Number.isInteger(number)) throw new Error(`${label} 必须是整数`);
        if (number < min || number > max) throw new Error(`${label} 必须在 ${min}–${max} 之间`);
        return number;
      }

      async function submitTask() {
        formError.value = "";
        if (!currentInput.value.trim()) {
          formError.value = "请先填写要采集的视频、博主主页或领域。";
          return;
        }
        let minLikes;
        let topPerVideo;
        let candidateLimit;
        let replyLimit;
        let maxComments = 10;
        try {
          minLikes = parseOptionalInt(form.min_likes, "全局最低点赞数", { min: 0, max: 10_000_000 });
          topPerVideo = parseOptionalInt(form.top_per_video, "每视频 Top N", { min: 1, max: 200 });
          candidateLimit = parseOptionalInt(form.candidate_limit, "候选数量上限", { allowEmpty: false, min: 1, max: 60 });
          replyLimit = parseOptionalInt(form.reply_limit, "每个视频楼中楼回复上限", { allowEmpty: false, min: 1, max: 200 });
          if (form.viewer_mode === "authenticated") {
            if (!auth.value.logged_in) {
              throw new Error("还没有保存本机登录态，请先打开登录窗口完成扫码登录。");
            }
            const maxAllowed = Number(auth.value.limits?.authenticated_max || 100);
            maxComments = parseOptionalInt(form.max_comments, "每视频一级评论上限", { allowEmpty: false, min: 1, max: maxAllowed });
          }
        } catch (err) {
          formError.value = err.message;
          return;
        }
        submitting.value = true;
        try {
          const data = await api("/api/tasks", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              mode: form.mode,
              input: currentInput.value.trim(),
              options: {
                label: form.label.trim(),
                include_replies: form.include_replies,
                reply_limit: replyLimit,
                min_likes: minLikes,
                top_per_video: topPerVideo,
                author_sort: form.author_sort,
                candidate_limit: candidateLimit,
                viewer_mode: form.viewer_mode,
                max_comments: maxComments,
              },
            }),
          });
          applyTask(data.task);
          await loadTasks();
        } catch (err) {
          formError.value = err.message || "创建任务失败";
        } finally {
          submitting.value = false;
        }
      }

      async function startSelected() {
        if (!task.value || task.value.status !== "candidate_ready") return;
        if (!selectedIds.value.length) {
          formError.value = "请至少勾选一个候选视频。";
          return;
        }
        if (selectedIds.value.length > MAX_VIDEOS) {
          formError.value = `一次最多选择 ${MAX_VIDEOS} 个视频。`;
          return;
        }
        starting.value = true;
        try {
          const data = await api(`/api/tasks/${encodeURIComponent(task.value.task_id)}/start`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ video_ids: selectedIds.value }),
          });
          applyTask(data.task);
          await loadTasks();
        } catch (err) {
          formError.value = err.message || "启动采集失败";
        } finally {
          starting.value = false;
        }
      }

      async function cancelTask() {
        if (!task.value) return;
        cancelling.value = true;
        try {
          const data = await api(`/api/tasks/${encodeURIComponent(task.value.task_id)}/cancel`, { method: "POST" });
          applyTask(data.task);
          await loadTasks();
        } catch (err) {
          formError.value = err.message || "取消任务失败";
        } finally {
          cancelling.value = false;
        }
      }

      function selectTopLikes() {
        if (!task.value) return;
        const count = Math.max(1, Math.min(MAX_VIDEOS, Number(quickCount.value) || 5));
        quickCount.value = count;
        selectedIds.value = [...(task.value.candidates || [])]
          .sort((a, b) => Number(b.like_count || 0) - Number(a.like_count || 0))
          .slice(0, count)
          .map((item) => item.video_id);
      }

      function clearSelection() {
        selectedIds.value = [];
      }

      onMounted(async () => {
        await Promise.all([loadTasks(), loadCategories(), loadAuth(true)]);
        if (tasks.value.length) {
          const preferred = tasks.value.find((item) => isActiveStatus(item.status) || item.status === "candidate_ready") || tasks.value[0];
          await loadTask(preferred.task_id);
        }
      });

      onBeforeUnmount(() => {
        stopPolling();
        stopAuthPolling();
      });

      return {
        form,
        categories,
        formError,
        submitting,
        starting,
        cancelling,
        task,
        tasks,
        selectedIds,
        quickCount,
        auth,
        authError,
        authBusy,
        modeOptions,
        maxVideos,
        activeMode,
        needsDiscovery,
        currentInput,
        progressPercent,
        authActive,
        authLabel,
        authBadgeClass,
        loginButtonLabel,
        statusLabel,
        modeLabel,
        originLabel,
        viewerLabel,
        formatNumber,
        formatDate,
        formatDateTime,
        isActiveStatus,
        setMode,
        submitTask,
        startSelected,
        cancelTask,
        selectTopLikes,
        clearSelection,
        loadTasks,
        loadTask,
        loadAuth,
        startLogin,
        cancelLogin,
        logoutAuth,
      };
    },
  }).mount("#app");
})();
