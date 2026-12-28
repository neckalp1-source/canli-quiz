(() => {
  "use strict";

  const OPTION_LETTERS = ["A", "B", "C", "D"];
  const HOST_KEY_STORAGE = "quiz_host_key";
  const HEARTBEAT_INTERVAL_MS = 20000;
  const HEARTBEAT_TIMEOUT_MS = 10000;
  const WS_CONNECT_TIMEOUT_MS = 3000;
  const HTTP_POLL_INTERVAL_MS = 1000;

  const authOverlay = document.getElementById("auth-overlay");
  const authForm = document.getElementById("auth-form");
  const authPinInput = document.getElementById("auth-pin-input");
  const authError = document.getElementById("auth-error");
  const hostApp = document.getElementById("host-app");

  const quizTitleEl = document.getElementById("quiz-title");
  const progressPillEl = document.getElementById("question-progress");
  const connBadgeEl = document.getElementById("conn-badge");
  const connTextEl = document.getElementById("conn-text");
  const fullscreenBtn = document.getElementById("fullscreen-btn");
  const hostBannerEl = document.getElementById("host-banner");

  const views = {
    LOBBY: document.getElementById("view-lobby"),
    QUESTION: document.getElementById("view-question"),
    QUESTION_RESULT: document.getElementById("view-result"),
    LEADERBOARD: document.getElementById("view-leaderboard"),
    FINISHED: document.getElementById("view-finished"),
  };

  // Lobi
  const qrImageEl = document.getElementById("qr-image");
  const joinUrlTextEl = document.getElementById("join-url-text");
  const copyUrlBtn = document.getElementById("copy-url-btn");
  const lobbyCountEl = document.getElementById("lobby-count");
  const lobbyConnectedNoteEl = document.getElementById("lobby-connected-note");
  const lobbyPlayersListEl = document.getElementById("lobby-players-list");
  const startGameBtn = document.getElementById("start-game-btn");
  const lobbyClearBtn = document.getElementById("lobby-clear-btn");

  // Soru
  const timerNumberEl = document.getElementById("timer-number");
  const timerCircleWrap = timerNumberEl.closest(".timer-circle-wrap");
  const timerBarFillEl = document.getElementById("timer-bar-fill");
  const answerCounterValueEl = document.getElementById("answer-counter-value");
  const endQuestionBtn = document.getElementById("end-question-btn");
  const questionTextEl = document.getElementById("question-text");
  const questionOptionsEl = document.getElementById("question-options");

  // Sonuç
  const resultQuestionTextEl = document.getElementById("result-question-text");
  const showLeaderboardBtn = document.getElementById("show-leaderboard-btn");
  const resultNextBtn = document.getElementById("result-next-btn");
  const barChartEl = document.getElementById("bar-chart");
  const resultOptionsLegendEl = document.getElementById("result-options-legend");

  // Liderlik
  const leaderboardNextBtn = document.getElementById("leaderboard-next-btn");
  const leaderboardListEl = document.getElementById("leaderboard-list");

  // Final
  const podiumStageEl = document.getElementById("podyum-stage");
  const finalRestCardEl = document.getElementById("final-rest-card");
  const finalRestListEl = document.getElementById("final-rest-list");
  const replaySameBtn = document.getElementById("replay-same-btn");
  const resetClearBtn = document.getElementById("reset-clear-btn");

  let ws = null;
  let hostKey = "";
  let authRequired = true;
  let authBlocked = false;
  let reconnectTimer = null;
  let reconnectAttempt = 0;
  let heartbeatInterval = null;
  let heartbeatTimeout = null;
  let timerRafId = null;
  let timerDeadlinePerf = 0;
  let timerDurationMs = 20000;
  let latestState = null;
  let transportMode = "ws"; // "ws" | "http"
  let wsConnectTimeout = null;
  let wsEverOpened = false;
  let httpPollTimer = null;
  let httpActive = false;
  let renderedPhase = null;
  let renderedQuestionIndex = -2;
  let lastRenderedVersion = -1;

  function setupDynamicQr() {
    const joinUrl = `${window.location.origin}/play`;
    joinUrlTextEl.textContent = joinUrl;
    qrImageEl.src = `/api/qr?data=${encodeURIComponent(joinUrl)}`;
  }

  function setConnStatus(status, label) {
    connBadgeEl.classList.remove("connected", "reconnecting", "disconnected");
    connBadgeEl.classList.add(status);
    connTextEl.textContent = label;
  }

  function showBanner(msg) {
    hostBannerEl.textContent = msg;
    hostBannerEl.classList.remove("hidden");
    setTimeout(() => {
      hostBannerEl.classList.add("hidden");
    }, 6000);
  }

  function showAuthOverlay(message = "") {
    authBlocked = true;
    stopReconnect();
    stopHeartbeat();
    clearWsConnectTimeout();
    stopHttpFallback();
    hostApp.classList.add("hidden");
    authOverlay.classList.remove("hidden");
    if (message) {
      authError.textContent = message;
      authError.classList.remove("hidden");
    } else {
      authError.classList.add("hidden");
    }
    authPinInput.focus();
  }

  function showHostApp() {
    authBlocked = false;
    authOverlay.classList.add("hidden");
    hostApp.classList.remove("hidden");
  }

  function showView(phase) {
    Object.entries(views).forEach(([key, el]) => {
      if (key === phase) {
        el.classList.remove("hidden");
      } else {
        el.classList.add("hidden");
      }
    });
  }

  function clearWsConnectTimeout() {
    if (wsConnectTimeout) {
      clearTimeout(wsConnectTimeout);
      wsConnectTimeout = null;
    }
  }

  function stopHttpFallback() {
    httpActive = false;
    if (httpPollTimer) {
      clearTimeout(httpPollTimer);
      httpPollTimer = null;
    }
  }

  function getHostAuthHeaders(extra = {}) {
    const headers = { ...extra };
    if (hostKey) headers["X-Host-Key"] = hostKey;
    return headers;
  }

  async function pollHostState() {
    if (!httpActive || authBlocked) return;
    try {
      const resp = await fetch("/api/host/state", {
        headers: getHostAuthHeaders(),
        cache: "no-store",
      });
      if (!httpActive || authBlocked) return;
      if (resp.status === 401) {
        stopHttpFallback();
        sessionStorage.removeItem(HOST_KEY_STORAGE);
        showAuthOverlay("Geçersiz Host PIN. Lütfen tekrar giriş yapın.");
        return;
      }
      if (!resp.ok) {
        setConnStatus("reconnecting", "Yeniden bağlanıyor...");
      } else {
        const data = await resp.json();
        setConnStatus("connected", "Bağlı (HTTP)");
        latestState = data;
        renderState(data);
      }
    } catch (_) {
      if (httpActive && !authBlocked) {
        setConnStatus("reconnecting", "Yeniden bağlanıyor...");
      }
    } finally {
      if (httpActive && !authBlocked) {
        httpPollTimer = setTimeout(pollHostState, HTTP_POLL_INTERVAL_MS);
      }
    }
  }

  function startHttpFallback() {
    if (authBlocked || httpActive) return;
    transportMode = "http";
    httpActive = true;
    stopReconnect();
    stopHeartbeat();
    clearWsConnectTimeout();
    if (ws) {
      const oldWs = ws;
      ws = null;
      try {
        oldWs.close();
      } catch (_) {}
    }
    setConnStatus("reconnecting", "HTTP moduna geçiliyor...");
    pollHostState();
  }

  async function sendCommand(payload) {
    if (transportMode === "ws" && ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(payload));
      return;
    }
    if (transportMode === "http") {
      try {
        const resp = await fetch("/api/host/command", {
          method: "POST",
          headers: getHostAuthHeaders({ "Content-Type": "application/json" }),
          body: JSON.stringify(payload),
          cache: "no-store",
        });
        if (resp.status === 401) {
          stopHttpFallback();
          sessionStorage.removeItem(HOST_KEY_STORAGE);
          showAuthOverlay("Geçersiz Host PIN. Lütfen tekrar giriş yapın.");
          return;
        }
        if (!resp.ok) {
          showBanner("Komut gönderilemedi. Bağlantıyı kontrol edin.");
          return;
        }
        const data = await resp.json();
        if (data.warning) showBanner(data.warning);
        if (data.state) {
          latestState = data.state;
          renderState(data.state);
        }
      } catch (_) {
        showBanner("Sunucuya ulaşılamadı, yeniden deneniyor...");
      }
      return;
    }
    showBanner("Sunucu bağlantısı bekleniyor...");
  }

  function stopHeartbeat() {
    if (heartbeatInterval) {
      clearInterval(heartbeatInterval);
      heartbeatInterval = null;
    }
    if (heartbeatTimeout) {
      clearTimeout(heartbeatTimeout);
      heartbeatTimeout = null;
    }
  }

  function startHeartbeat() {
    stopHeartbeat();
    heartbeatInterval = setInterval(() => {
      if (!ws || ws.readyState !== WebSocket.OPEN) return;
      try {
        ws.send(JSON.stringify({ type: "ping" }));
      } catch (_) {
        return;
      }
      if (heartbeatTimeout) clearTimeout(heartbeatTimeout);
      heartbeatTimeout = setTimeout(() => {
        if (ws) ws.close();
      }, HEARTBEAT_TIMEOUT_MS);
    }, HEARTBEAT_INTERVAL_MS);
  }

  function stopReconnect() {
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
  }

  function scheduleReconnect() {
    if (authBlocked) return;
    stopReconnect();
    const delay = Math.min(8000, 1200 * Math.pow(1.4, reconnectAttempt));
    reconnectAttempt += 1;
    setConnStatus("reconnecting", "Yeniden bağlanıyor...");
    reconnectTimer = setTimeout(() => {
      connectWebSocket();
    }, delay);
  }

  function buildWsUrl() {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const params = hostKey ? `?key=${encodeURIComponent(hostKey)}` : "";
    return `${proto}//${window.location.host}/ws/host${params}`;
  }

  function connectWebSocket() {
    if (authBlocked || httpActive) return;
    if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
      return;
    }
    setConnStatus("reconnecting", "Bağlanıyor...");
    const socket = new WebSocket(buildWsUrl());
    ws = socket;

    clearWsConnectTimeout();
    wsConnectTimeout = setTimeout(() => {
      if (ws === socket && socket.readyState !== WebSocket.OPEN) {
        startHttpFallback();
      }
    }, WS_CONNECT_TIMEOUT_MS);

    socket.onopen = () => {
      if (ws !== socket) return;
      clearWsConnectTimeout();
      stopHttpFallback();
      transportMode = "ws";
      wsEverOpened = true;
      reconnectAttempt = 0;
      setConnStatus("connected", "Bağlı");
      startHeartbeat();
    };

    socket.onmessage = (event) => {
      if (ws !== socket) return;
      let msg;
      try {
        msg = JSON.parse(event.data);
      } catch (_) {
        return;
      }
      if (msg.type === "pong") {
        if (heartbeatTimeout) {
          clearTimeout(heartbeatTimeout);
          heartbeatTimeout = null;
        }
        return;
      }
      if (msg.type === "auth_error") {
        sessionStorage.removeItem(HOST_KEY_STORAGE);
        showAuthOverlay(msg.message || "Geçersiz Host PIN.");
        return;
      }
      if (msg.type === "warning") {
        showBanner(msg.message);
        return;
      }
      if (msg.type === "host_state") {
        latestState = msg;
        renderState(msg);
        return;
      }
      if (msg.type === "host_stats") {
        if (latestState) {
          latestState.players_total = msg.players_total;
          latestState.players_connected = msg.players_connected;
          latestState.answered_count = msg.answered_count;
          latestState.players = msg.players;
          renderPlayersAndCounts(latestState);
        }
      }
    };

    socket.onclose = (event) => {
      if (ws !== socket) return;
      clearWsConnectTimeout();
      stopHeartbeat();
      ws = null;
      if (event.code === 4001) {
        sessionStorage.removeItem(HOST_KEY_STORAGE);
        showAuthOverlay("Geçersiz Host PIN. Lütfen tekrar giriş yapın.");
        return;
      }
      if (!wsEverOpened || reconnectAttempt >= 2) {
        startHttpFallback();
        return;
      }
      setConnStatus("disconnected", "Bağlantı koptu");
      scheduleReconnect();
    };

    socket.onerror = () => {
      // onclose tetiklenecek
    };
  }

  function stopCountdown() {
    if (timerRafId) {
      cancelAnimationFrame(timerRafId);
      timerRafId = null;
    }
  }

  function startCountdown(remainingMs, timeLimitSec) {
    stopCountdown();
    timerDurationMs = Math.max(1000, (timeLimitSec || 20) * 1000);
    timerDeadlinePerf = performance.now() + Math.max(0, remainingMs || 0);

    const tick = () => {
      const leftMs = Math.max(0, timerDeadlinePerf - performance.now());
      const leftSec = Math.ceil(leftMs / 1000);
      const pct = Math.max(0, Math.min(100, (leftMs / timerDurationMs) * 100));

      timerNumberEl.textContent = String(leftSec);
      timerBarFillEl.style.width = `${pct}%`;

      timerBarFillEl.classList.remove("warning", "danger");
      timerCircleWrap.classList.remove("urgent");
      if (pct <= 25 || leftSec <= 5) {
        timerBarFillEl.classList.add("danger");
        timerCircleWrap.classList.add("urgent");
      } else if (pct <= 55) {
        timerBarFillEl.classList.add("warning");
      }

      if (leftMs > 0) {
        timerRafId = requestAnimationFrame(tick);
      } else {
        timerRafId = null;
      }
    };

    tick();
  }

  function renderPlayersAndCounts(state) {
    lobbyCountEl.textContent = String(state.players_total || 0);
    if (state.players_total > 0 && state.players_connected < state.players_total) {
      lobbyConnectedNoteEl.textContent = `(${state.players_connected} çevrimiçi)`;
    } else {
      lobbyConnectedNoteEl.textContent = "";
    }

    answerCounterValueEl.textContent = `${state.answered_count || 0} / ${state.players_connected || 0}`;

    lobbyPlayersListEl.innerHTML = "";
    const players = state.players || [];
    if (players.length === 0) {
      const empty = document.createElement("div");
      empty.className = "empty-players";
      empty.textContent = "Katılımcılar bekleniyor... Soldaki QR kodu okutarak katılabilirsiniz.";
      lobbyPlayersListEl.appendChild(empty);
    } else {
      players.forEach((p) => {
        const chip = document.createElement("span");
        chip.className = p.connected ? "player-chip" : "player-chip offline";
        chip.textContent = p.nickname;
        lobbyPlayersListEl.appendChild(chip);
      });
    }
  }

  function renderQuestionView(state) {
    const q = state.question;
    if (!q) return;

    questionTextEl.textContent = q.question;
    questionOptionsEl.innerHTML = "";
    q.options.forEach((optText, idx) => {
      const card = document.createElement("div");
      card.className = `option-card-host opt-${idx}`;

      const badge = document.createElement("span");
      badge.className = "opt-letter";
      badge.textContent = OPTION_LETTERS[idx];

      const label = document.createElement("span");
      label.textContent = optText;

      card.appendChild(badge);
      card.appendChild(label);
      questionOptionsEl.appendChild(card);
    });

    answerCounterValueEl.textContent = `${state.answered_count || 0} / ${state.players_connected || 0}`;
    startCountdown(state.remaining_ms, q.time_limit || state.time_limit_sec);
  }

  function renderResultView(state) {
    stopCountdown();
    const q = state.question;
    if (!q) return;

    resultQuestionTextEl.textContent = q.question;
    const counts = state.counts || [0, 0, 0, 0];
    const totalAnswers = counts.reduce((sum, n) => sum + n, 0);
    const maxCount = Math.max(1, ...counts);
    const correctIndex = q.correct_index;

    barChartEl.innerHTML = "";
    counts.forEach((count, idx) => {
      const isCorrect = idx === correctIndex;
      const pct = totalAnswers > 0 ? Math.round((count / totalAnswers) * 100) : 0;
      const heightPct = totalAnswers > 0 ? Math.max(8, Math.round((count / maxCount) * 76)) : 8;

      const col = document.createElement("div");
      col.className = `bar-col ${isCorrect ? "is-correct" : "dimmed"}`;

      if (isCorrect) {
        const tag = document.createElement("div");
        tag.className = "bar-correct-tag";
        tag.textContent = "✓ Doğru Cevap";
        col.appendChild(tag);
      }

      const val = document.createElement("div");
      val.className = "bar-value";
      val.textContent = `${count} (%${pct})`;

      const rect = document.createElement("div");
      rect.className = `bar-rect opt-${idx}`;
      rect.style.height = "8px";
      requestAnimationFrame(() => {
        rect.style.height = `${heightPct}%`;
      });

      const letter = document.createElement("div");
      letter.className = `bar-letter-badge opt-${idx}`;
      letter.textContent = OPTION_LETTERS[idx];

      col.appendChild(val);
      col.appendChild(rect);
      col.appendChild(letter);
      barChartEl.appendChild(col);
    });

    resultOptionsLegendEl.innerHTML = "";
    q.options.forEach((optText, idx) => {
      const isCorrect = idx === correctIndex;
      const item = document.createElement("div");
      item.className = `legend-item ${isCorrect ? "is-correct" : "dimmed"}`;

      const badge = document.createElement("span");
      badge.className = `legend-badge opt-${idx}`;
      badge.textContent = OPTION_LETTERS[idx];

      const text = document.createElement("span");
      text.textContent = optText;

      item.appendChild(badge);
      item.appendChild(text);

      if (isCorrect) {
        const check = document.createElement("span");
        check.className = "legend-check";
        check.textContent = "✓ Doğru";
        item.appendChild(check);
      }

      resultOptionsLegendEl.appendChild(item);
    });

    if (state.is_last_question) {
      showLeaderboardBtn.classList.add("hidden");
      resultNextBtn.textContent = "🏆 Final Podyumu";
    } else {
      showLeaderboardBtn.classList.remove("hidden");
      resultNextBtn.textContent = "Sonraki Soru →";
    }
  }

  function buildLeaderboardRow(entry) {
    const row = document.createElement("div");
    row.className = `lb-row rank-${entry.rank}`;

    const rankEl = document.createElement("div");
    rankEl.className = "lb-rank";
    if (entry.rank === 1) rankEl.textContent = "🥇";
    else if (entry.rank === 2) rankEl.textContent = "🥈";
    else if (entry.rank === 3) rankEl.textContent = "🥉";
    else rankEl.textContent = `#${entry.rank}`;

    const nameEl = document.createElement("div");
    nameEl.className = "lb-name";
    nameEl.textContent = entry.nickname;

    const deltaEl = document.createElement("div");
    const lastPts = entry.last_points || 0;
    deltaEl.className = lastPts > 0 ? "lb-delta" : "lb-delta zero";
    deltaEl.textContent = lastPts > 0 ? `+${lastPts}` : "+0";

    const scoreEl = document.createElement("div");
    scoreEl.className = "lb-score";
    scoreEl.textContent = `${entry.score} puan`;

    row.appendChild(rankEl);
    row.appendChild(nameEl);
    row.appendChild(deltaEl);
    row.appendChild(scoreEl);
    return row;
  }

  function renderLeaderboardView(state) {
    stopCountdown();
    leaderboardListEl.innerHTML = "";
    const entries = state.leaderboard || [];
    if (entries.length === 0) {
      const empty = document.createElement("div");
      empty.className = "empty-players";
      empty.textContent = "Henüz sıralanacak katılımcı yok.";
      leaderboardListEl.appendChild(empty);
    } else {
      entries.forEach((entry) => {
        leaderboardListEl.appendChild(buildLeaderboardRow(entry));
      });
    }

    leaderboardNextBtn.textContent = state.is_last_question ? "🏆 Final Podyumu" : "Sonraki Soru →";
  }

  function renderFinishedView(state) {
    stopCountdown();
    podiumStageEl.innerHTML = "";
    const podium = state.podium || [];
    const positions = [1, 2, 3];

    positions.forEach((pos) => {
      const entry = podium[pos - 1];
      const col = document.createElement("div");
      col.className = `podium-col pos-${pos}`;

      if (!entry) {
        const block = document.createElement("div");
        block.className = "podium-block";
        block.textContent = String(pos);
        block.style.opacity = "0.25";
        col.appendChild(block);
        podiumStageEl.appendChild(col);
        return;
      }

      if (pos === 1) {
        const crown = document.createElement("div");
        crown.className = "podium-crown";
        crown.textContent = "👑";
        col.appendChild(crown);
      }

      const name = document.createElement("div");
      name.className = "podium-player-name";
      name.textContent = entry.nickname;

      const score = document.createElement("div");
      score.className = "podium-player-score";
      score.textContent = `${entry.score} puan`;

      const block = document.createElement("div");
      block.className = "podium-block";
      block.textContent = String(pos);

      col.appendChild(name);
      col.appendChild(score);
      col.appendChild(block);
      podiumStageEl.appendChild(col);
    });

    const rest = (state.leaderboard || []).slice(3);
    if (rest.length > 0) {
      finalRestCardEl.classList.remove("hidden");
      finalRestListEl.innerHTML = "";
      rest.forEach((entry) => {
        finalRestListEl.appendChild(buildLeaderboardRow(entry));
      });
    } else {
      finalRestCardEl.classList.add("hidden");
    }
  }

  function renderState(state) {
    const version = typeof state.state_version === "number" ? state.state_version : -1;
    if (version >= 0 && version === lastRenderedVersion && state.phase === renderedPhase) {
      return;
    }

    quizTitleEl.textContent = state.title || "Canlı Bilgi Yarışması";

    if (state.phase === "LOBBY" || state.question_index < 0) {
      progressPillEl.classList.add("hidden");
    } else {
      progressPillEl.textContent = `Soru ${Math.min(state.question_index + 1, state.total_questions)} / ${state.total_questions}`;
      progressPillEl.classList.remove("hidden");
    }

    if (
      state.phase === "QUESTION" &&
      renderedPhase === "QUESTION" &&
      state.question_index === renderedQuestionIndex
    ) {
      renderPlayersAndCounts(state);
      const expectedDeadline = performance.now() + Math.max(0, state.remaining_ms || 0);
      if (Math.abs(expectedDeadline - timerDeadlinePerf) > 1500) {
        const q = state.question;
        startCountdown(state.remaining_ms, (q && q.time_limit) || state.time_limit_sec);
      }
      lastRenderedVersion = version;
      return;
    }

    renderPlayersAndCounts(state);
    showView(state.phase);

    switch (state.phase) {
      case "LOBBY":
        stopCountdown();
        break;
      case "QUESTION":
        renderQuestionView(state);
        break;
      case "QUESTION_RESULT":
        renderResultView(state);
        break;
      case "LEADERBOARD":
        renderLeaderboardView(state);
        break;
      case "FINISHED":
        renderFinishedView(state);
        break;
      default:
        break;
    }

    renderedPhase = state.phase;
    renderedQuestionIndex = state.question_index;
    lastRenderedVersion = version;
  }

  async function verifyKey(key) {
    const resp = await fetch("/api/host/verify", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key }),
    });
    return resp.ok;
  }

  async function bootstrap() {
    setupDynamicQr();

    const url = new URL(window.location.href);
    const keyFromUrl = url.searchParams.get("key");
    if (keyFromUrl !== null) {
      hostKey = keyFromUrl;
      sessionStorage.setItem(HOST_KEY_STORAGE, hostKey);
      url.searchParams.delete("key");
      window.history.replaceState({}, "", url.pathname + url.search + url.hash);
    } else {
      hostKey = sessionStorage.getItem(HOST_KEY_STORAGE) || "";
    }

    try {
      const healthResp = await fetch("/api/health", { cache: "no-store" });
      if (healthResp.ok) {
        const health = await healthResp.json();
        authRequired = Boolean(health.host_auth_required);
      }
    } catch (_) {
      // Varsayılan authRequired=true
    }

    if (!authRequired) {
      showHostApp();
      connectWebSocket();
      return;
    }

    if (!hostKey) {
      showAuthOverlay("");
      return;
    }

    try {
      const ok = await verifyKey(hostKey);
      if (ok) {
        showHostApp();
        connectWebSocket();
      } else {
        sessionStorage.removeItem(HOST_KEY_STORAGE);
        showAuthOverlay("Geçersiz Host PIN. Lütfen tekrar deneyin.");
      }
    } catch (_) {
      showHostApp();
      connectWebSocket();
    }
  }

  // Olay dinleyicileri
  authForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const entered = authPinInput.value.trim();
    if (!entered) return;
    authError.classList.add("hidden");
    try {
      const ok = await verifyKey(entered);
      if (!ok) {
        authError.textContent = "PIN hatalı. Lütfen kontrol edip tekrar deneyin.";
        authError.classList.remove("hidden");
        authPinInput.select();
        return;
      }
      hostKey = entered;
      sessionStorage.setItem(HOST_KEY_STORAGE, hostKey);
      authPinInput.value = "";
      showHostApp();
      connectWebSocket();
    } catch (_) {
      authError.textContent = "Sunucuya ulaşılamadı. Tekrar deneyin.";
      authError.classList.remove("hidden");
    }
  });

  fullscreenBtn.addEventListener("click", () => {
    if (!document.fullscreenElement) {
      document.documentElement.requestFullscreen?.().catch(() => {});
    } else {
      document.exitFullscreen?.().catch(() => {});
    }
  });

  document.addEventListener("fullscreenchange", () => {
    fullscreenBtn.textContent = document.fullscreenElement ? "⛶ Tam Ekrandan Çık" : "⛶ Tam Ekran";
  });

  copyUrlBtn.addEventListener("click", async () => {
    const text = joinUrlTextEl.textContent;
    try {
      await navigator.clipboard.writeText(text);
      copyUrlBtn.textContent = "Kopyalandı ✓";
      setTimeout(() => {
        copyUrlBtn.textContent = "Kopyala";
      }, 1800);
    } catch (_) {
      showBanner(`Linki manuel kopyalayın: ${text}`);
    }
  });

  startGameBtn.addEventListener("click", () => {
    sendCommand({ type: "start_game" });
  });

  lobbyClearBtn.addEventListener("click", () => {
    if (window.confirm("Tüm katılımcılar lobiden silinsin mi?")) {
      sendCommand({ type: "reset_game", clear_players: true });
    }
  });

  endQuestionBtn.addEventListener("click", () => {
    sendCommand({ type: "end_question" });
  });

  showLeaderboardBtn.addEventListener("click", () => {
    sendCommand({ type: "show_leaderboard" });
  });

  resultNextBtn.addEventListener("click", () => {
    sendCommand({ type: "next_question" });
  });

  leaderboardNextBtn.addEventListener("click", () => {
    sendCommand({ type: "next_question" });
  });

  replaySameBtn.addEventListener("click", () => {
    sendCommand({ type: "reset_game", clear_players: false });
  });

  resetClearBtn.addEventListener("click", () => {
    if (window.confirm("Tüm oyuncular ve puanlar silinip yeni yarışma başlatılsın mı?")) {
      sendCommand({ type: "reset_game", clear_players: true });
    }
  });

  bootstrap();
})();
