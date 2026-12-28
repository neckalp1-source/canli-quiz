(() => {
  "use strict";

  const OPTION_LETTERS = ["A", "B", "C", "D"];
  const STORAGE_PLAYER_ID = "quiz_player_id";
  const STORAGE_NICKNAME = "quiz_nickname";
  const HEARTBEAT_INTERVAL_MS = 20000;
  const HEARTBEAT_TIMEOUT_MS = 10000;
  const WS_CONNECT_TIMEOUT_MS = 3000;
  const HTTP_POLL_INTERVAL_MS = 1000;

  const connBadgeEl = document.getElementById("conn-badge");
  const connTextEl = document.getElementById("conn-text");
  const playerInfoChipEl = document.getElementById("player-info-chip");
  const headerNicknameEl = document.getElementById("header-nickname");
  const headerScoreEl = document.getElementById("header-score");
  const toastBarEl = document.getElementById("toast-bar");

  const views = {
    JOIN: document.getElementById("view-join"),
    LOBBY: document.getElementById("view-lobby"),
    QUESTION: document.getElementById("view-question"),
    WAITING: document.getElementById("view-waiting"),
    QUESTION_RESULT: document.getElementById("view-result"),
    LEADERBOARD: document.getElementById("view-leaderboard"),
    FINISHED: document.getElementById("view-finished"),
  };

  // Giriş
  const joinForm = document.getElementById("join-form");
  const nicknameInput = document.getElementById("nickname-input");
  const joinBtn = document.getElementById("join-btn");
  const joinErrorEl = document.getElementById("join-error");

  // Lobi
  const lobbyWelcomeNameEl = document.getElementById("lobby-welcome-name");
  const playerLobbyCountEl = document.getElementById("player-lobby-count");

  // Soru
  const playQBadgeEl = document.getElementById("play-q-badge");
  const playTimerTextEl = document.getElementById("play-timer-text");
  const playTimerFillEl = document.getElementById("play-timer-fill");
  const playQuestionTextEl = document.getElementById("play-question-text");
  const playOptionsGridEl = document.getElementById("play-options-grid");

  // Bekleme
  const selectedAnswerBadgeEl = document.getElementById("selected-answer-badge");

  // Sonuç
  const resultStatusCardEl = document.getElementById("result-status-card");
  const resultIconEl = document.getElementById("result-icon");
  const resultTitleEl = document.getElementById("result-title");
  const resultPointsEl = document.getElementById("result-points");
  const resultCorrectAnswerEl = document.getElementById("result-correct-answer");
  const resultTotalScoreEl = document.getElementById("result-total-score");
  const resultRankEl = document.getElementById("result-rank");

  // Liderlik
  const lbMyRankEl = document.getElementById("lb-my-rank");
  const lbMyScoreEl = document.getElementById("lb-my-score");

  // Final
  const finalCardEl = document.getElementById("final-card");
  const finalMedalEl = document.getElementById("final-medal");
  const finalHeadingEl = document.getElementById("final-heading");
  const finalSubtitleEl = document.getElementById("final-subtitle");
  const finalRankEl = document.getElementById("final-rank");
  const finalScoreEl = document.getElementById("final-score");

  let ws = null;
  let playerId = localStorage.getItem(STORAGE_PLAYER_ID) || "";
  let savedNickname = localStorage.getItem(STORAGE_NICKNAME) || "";
  let joined = false;
  let currentQuestionIndex = -1;
  let answerLocked = false;
  let pendingOptionIndex = null;
  let pendingJoinNickname = null;
  let reconnectTimer = null;
  let reconnectAttempt = 0;
  let heartbeatInterval = null;
  let heartbeatTimeout = null;
  let timerRafId = null;
  let timerDeadlinePerf = 0;
  let timerDurationMs = 20000;
  let toastTimeout = null;
  let transportMode = "ws"; // "ws" | "http"
  let wsConnectTimeout = null;
  let wsEverOpened = false;
  let httpPollTimer = null;
  let httpActive = false;
  let renderedPhase = null;
  let renderedQuestionIndex = -2;
  let lastRenderedVersion = -1;

  function setConnStatus(status, label) {
    connBadgeEl.classList.remove("connected", "reconnecting", "disconnected");
    connBadgeEl.classList.add(status);
    connTextEl.textContent = label;
  }

  function showToast(msg, durationMs = 4500) {
    if (toastTimeout) clearTimeout(toastTimeout);
    toastBarEl.textContent = msg;
    toastBarEl.classList.remove("hidden");
    toastTimeout = setTimeout(() => {
      toastBarEl.classList.add("hidden");
    }, durationMs);
  }

  function showView(viewKey) {
    Object.entries(views).forEach(([key, el]) => {
      if (key === viewKey) el.classList.remove("hidden");
      else el.classList.add("hidden");
    });
  }

  function updateHeader(nickname, score) {
    if (!nickname) {
      playerInfoChipEl.classList.add("hidden");
      return;
    }
    headerNicknameEl.textContent = nickname;
    headerScoreEl.textContent = `${score ?? 0} p`;
    playerInfoChipEl.classList.remove("hidden");
  }

  function buildWsUrl() {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    return `${proto}//${window.location.host}/ws/play`;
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
    stopReconnect();
    const delay = Math.min(7000, 1200 * Math.pow(1.35, reconnectAttempt));
    reconnectAttempt += 1;
    setConnStatus("reconnecting", "Yeniden bağlanıyor...");
    reconnectTimer = setTimeout(() => {
      connectWebSocket();
    }, delay);
  }

  function safeSend(payload) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(payload));
      return true;
    }
    return false;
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

  function applyJoinedPayload(msg) {
    playerId = msg.player_id;
    savedNickname = msg.nickname;
    joined = true;
    pendingJoinNickname = null;
    joinBtn.disabled = false;
    joinErrorEl.classList.add("hidden");
    localStorage.setItem(STORAGE_PLAYER_ID, playerId);
    localStorage.setItem(STORAGE_NICKNAME, savedNickname);
    updateHeader(savedNickname, 0);

    if (msg.nickname_adjusted) {
      showToast(`Bu isim kullanımda olduğu için '${savedNickname}' olarak katıldınız.`, 5500);
    } else if (msg.restored) {
      showToast("Oturumun geri yüklendi, kaldığın yerden devam ediyorsun.", 3500);
    }
  }

  function scheduleHttpPoll() {
    if (!httpActive) return;
    if (httpPollTimer) clearTimeout(httpPollTimer);
    httpPollTimer = setTimeout(pollPlayerState, HTTP_POLL_INTERVAL_MS);
  }

  async function httpResume() {
    try {
      const resp = await fetch("/api/play/resume", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ player_id: playerId }),
        cache: "no-store",
      });
      if (!resp.ok) {
        setConnStatus("reconnecting", "Yeniden bağlanıyor...");
        return;
      }
      const data = await resp.json();
      setConnStatus("connected", "Bağlı (HTTP)");
      if (!data.found) {
        clearStoredSession(false);
        showView("JOIN");
        return;
      }
      applyJoinedPayload(data.joined);
      if (data.state) renderState(data.state);
    } catch (_) {
      setConnStatus("reconnecting", "Yeniden bağlanıyor...");
    }
  }

  async function httpJoin(name) {
    try {
      const resp = await fetch("/api/play/join", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ nickname: name }),
        cache: "no-store",
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        pendingJoinNickname = null;
        joinBtn.disabled = false;
        joinErrorEl.textContent = data.detail || "Katılım başarısız oldu.";
        joinErrorEl.classList.remove("hidden");
        showView("JOIN");
        return;
      }
      setConnStatus("connected", "Bağlı (HTTP)");
      applyJoinedPayload(data.joined);
      if (data.state) renderState(data.state);
      scheduleHttpPoll();
    } catch (_) {
      joinBtn.disabled = false;
      setConnStatus("reconnecting", "Yeniden bağlanıyor...");
      showToast("Sunucuya ulaşılamadı. Lütfen tekrar dene.", 3500);
    }
  }

  async function httpSubmitAnswer(questionIndex, optionIndex) {
    try {
      const resp = await fetch("/api/play/answer", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          player_id: playerId,
          question_index: questionIndex,
          option_index: optionIndex,
        }),
        cache: "no-store",
      });
      const data = await resp.json().catch(() => ({}));
      if (data.reset) {
        clearStoredSession(true);
        showToast(data.message || "Oturum sıfırlandı. Tekrar katılabilirsiniz.", 5000);
        showView("JOIN");
        return;
      }
      if (!resp.ok || !data.accepted) {
        pendingOptionIndex = null;
        showToast(data.message || "Cevap gönderilemedi.", 3500);
        if (data.state) {
          renderState(data.state);
        } else if (!answerLocked) {
          enableOptionButtons();
        }
        return;
      }
      setConnStatus("connected", "Bağlı (HTTP)");
      answerLocked = true;
      pendingOptionIndex = null;
      if (data.state && data.state.phase === "QUESTION_RESULT") {
        renderState(data.state);
      } else {
        showWaitingScreen(optionIndex);
      }
    } catch (_) {
      pendingOptionIndex = null;
      showToast("Bağlantı hatası, lütfen tekrar dokun.", 3000);
      if (!answerLocked) enableOptionButtons();
    }
  }

  async function pollPlayerState() {
    if (!httpActive) return;
    if (!playerId) {
      try {
        const health = await fetch("/api/health", { cache: "no-store" });
        if (health.ok) {
          setConnStatus("connected", "Bağlı (HTTP)");
        } else {
          setConnStatus("reconnecting", "Yeniden bağlanıyor...");
        }
      } catch (_) {
        setConnStatus("reconnecting", "Yeniden bağlanıyor...");
      }
      scheduleHttpPoll();
      return;
    }

    if (!joined) {
      await httpResume();
      scheduleHttpPoll();
      return;
    }

    try {
      const resp = await fetch(`/api/play/state?player_id=${encodeURIComponent(playerId)}`, {
        cache: "no-store",
      });
      if (!httpActive) return;
      if (!resp.ok) {
        setConnStatus("reconnecting", "Yeniden bağlanıyor...");
      } else {
        const data = await resp.json();
        setConnStatus("connected", "Bağlı (HTTP)");
        if (!data.found) {
          clearStoredSession(true);
          showToast("Yarışma sıfırlandı. Tekrar katılabilirsiniz.", 5000);
          showView("JOIN");
        } else if (data.state) {
          renderState(data.state);
        }
      }
    } catch (_) {
      if (httpActive) {
        setConnStatus("reconnecting", "Yeniden bağlanıyor...");
      }
    } finally {
      scheduleHttpPoll();
    }
  }

  function startHttpFallback() {
    if (httpActive) return;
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
    if (pendingJoinNickname && !playerId) {
      httpJoin(pendingJoinNickname);
    } else {
      pollPlayerState();
    }
  }

  function connectWebSocket() {
    if (httpActive) return;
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

      if (playerId) {
        safeSend({
          type: "resume",
          player_id: playerId,
          nickname: savedNickname,
        });
      } else if (pendingJoinNickname) {
        safeSend({ type: "join", nickname: pendingJoinNickname });
      }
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

      if (msg.type === "joined") {
        applyJoinedPayload(msg);
        return;
      }

      if (msg.type === "join_error") {
        pendingJoinNickname = null;
        joinBtn.disabled = false;
        joinErrorEl.textContent = msg.message || "Katılım başarısız oldu.";
        joinErrorEl.classList.remove("hidden");
        showView("JOIN");
        return;
      }

      if (msg.type === "session_not_found") {
        clearStoredSession(false);
        showView("JOIN");
        return;
      }

      if (msg.type === "session_reset") {
        clearStoredSession(true);
        showToast(msg.message || "Yarışma sıfırlandı. Tekrar katılabilirsiniz.", 5000);
        showView("JOIN");
        return;
      }

      if (msg.type === "lobby_count") {
        playerLobbyCountEl.textContent = String(msg.player_count || 0);
        return;
      }

      if (msg.type === "answer_accepted") {
        answerLocked = true;
        pendingOptionIndex = null;
        showWaitingScreen(msg.option_index);
        return;
      }

      if (msg.type === "answer_rejected") {
        pendingOptionIndex = null;
        showToast(msg.message || "Cevap gönderilemedi.", 3500);
        if (!answerLocked) {
          enableOptionButtons();
        }
        return;
      }

      if (msg.type === "player_state") {
        renderState(msg);
      }
    };

    socket.onclose = () => {
      if (ws !== socket) return;
      clearWsConnectTimeout();
      stopHeartbeat();
      ws = null;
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

  function clearStoredSession(keepNicknameInput) {
    playerId = "";
    joined = false;
    answerLocked = false;
    pendingOptionIndex = null;
    currentQuestionIndex = -1;
    renderedPhase = null;
    renderedQuestionIndex = -2;
    lastRenderedVersion = -1;
    localStorage.removeItem(STORAGE_PLAYER_ID);
    updateHeader("", 0);
    stopCountdown();
    if (keepNicknameInput && savedNickname) {
      nicknameInput.value = savedNickname;
    } else if (savedNickname) {
      nicknameInput.value = savedNickname;
    }
    joinBtn.disabled = false;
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

      playTimerTextEl.textContent = `${leftSec} sn`;
      playTimerFillEl.style.width = `${pct}%`;

      playTimerFillEl.classList.remove("warning", "danger");
      if (pct <= 25 || leftSec <= 5) {
        playTimerFillEl.classList.add("danger");
      } else if (pct <= 55) {
        playTimerFillEl.classList.add("warning");
      }

      if (leftMs > 0) {
        timerRafId = requestAnimationFrame(tick);
      } else {
        timerRafId = null;
      }
    };

    tick();
  }

  function disableOptionButtons() {
    playOptionsGridEl.querySelectorAll("button").forEach((btn) => {
      btn.disabled = true;
    });
  }

  function enableOptionButtons() {
    playOptionsGridEl.querySelectorAll("button").forEach((btn) => {
      btn.disabled = false;
    });
  }

  function showWaitingScreen(optionIndex) {
    if (typeof optionIndex === "number" && optionIndex >= 0 && optionIndex <= 3) {
      selectedAnswerBadgeEl.className = `selected-answer-badge opt-${optionIndex}`;
      selectedAnswerBadgeEl.textContent = `Seçimin: ${OPTION_LETTERS[optionIndex]}`;
      selectedAnswerBadgeEl.classList.remove("hidden");
    } else {
      selectedAnswerBadgeEl.classList.add("hidden");
    }
    showView("WAITING");
  }

  function renderQuestion(state) {
    const q = state.question;
    if (!q) return;

    const isNewQuestion = state.question_index !== currentQuestionIndex;
    currentQuestionIndex = state.question_index;

    if (state.my_answer && state.my_answer.submitted) {
      answerLocked = true;
      showWaitingScreen(state.my_answer.option_index);
      stopCountdown();
      return;
    }

    if (isNewQuestion) {
      answerLocked = false;
      pendingOptionIndex = null;
    }

    playQBadgeEl.textContent = `Soru ${Math.min(state.question_index + 1, state.total_questions)} / ${state.total_questions}`;
    playQuestionTextEl.textContent = q.question;

    playOptionsGridEl.innerHTML = "";
    q.options.forEach((optText, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `option-btn-mobile opt-${idx}`;
      btn.disabled = answerLocked || pendingOptionIndex !== null;

      const letter = document.createElement("span");
      letter.className = "opt-letter";
      letter.textContent = OPTION_LETTERS[idx];

      const label = document.createElement("span");
      label.textContent = optText;

      btn.appendChild(letter);
      btn.appendChild(label);

      btn.addEventListener("click", () => {
        if (answerLocked || pendingOptionIndex !== null) return;
        if (transportMode === "http") {
          pendingOptionIndex = idx;
          disableOptionButtons();
          httpSubmitAnswer(state.question_index, idx);
          return;
        }
        if (!ws || ws.readyState !== WebSocket.OPEN) {
          showToast("Bağlantı koptu, yeniden bağlanılıyor... Lütfen tekrar dokun.", 3000);
          connectWebSocket();
          return;
        }
        pendingOptionIndex = idx;
        disableOptionButtons();
        safeSend({
          type: "submit_answer",
          question_index: state.question_index,
          option_index: idx,
        });
      });

      playOptionsGridEl.appendChild(btn);
    });

    startCountdown(state.remaining_ms, q.time_limit || state.time_limit_sec);
    showView("QUESTION");
  }

  function renderResult(state) {
    stopCountdown();
    const res = state.last_result;
    if (!res) return;

    resultStatusCardEl.classList.remove("correct", "wrong", "timeout");
    if (!res.answered) {
      resultStatusCardEl.classList.add("timeout");
      resultIconEl.textContent = "⏱";
      resultTitleEl.textContent = "Süre Doldu";
      resultPointsEl.textContent = "+0 Puan";
    } else if (res.is_correct) {
      resultStatusCardEl.classList.add("correct");
      resultIconEl.textContent = "✓";
      resultTitleEl.textContent = "Doğru Cevap!";
      resultPointsEl.textContent = `+${res.points_earned} Puan`;
    } else {
      resultStatusCardEl.classList.add("wrong");
      resultIconEl.textContent = "✗";
      resultTitleEl.textContent = "Yanlış Cevap";
      resultPointsEl.textContent = "+0 Puan";
    }

    const correctLetter = OPTION_LETTERS[res.correct_index] || "";
    resultCorrectAnswerEl.textContent = `Doğru şık: ${correctLetter} — ${res.correct_text}`;
    resultTotalScoreEl.textContent = String(res.total_score ?? state.me.score);
    resultRankEl.textContent = res.rank ? `${res.rank}. / ${res.total_players}` : "-";
    showView("QUESTION_RESULT");
  }

  function renderLeaderboard(state) {
    stopCountdown();
    const res = state.last_result || {};
    lbMyRankEl.textContent = res.rank ? `${res.rank}. / ${res.total_players}` : "-";
    lbMyScoreEl.textContent = String(state.me.score ?? 0);
    showView("LEADERBOARD");
  }

  function renderFinished(state) {
    stopCountdown();
    const res = state.last_result || {};
    const rank = res.rank || null;

    finalCardEl.classList.remove("podium-1", "podium-2", "podium-3");
    if (rank === 1) {
      finalCardEl.classList.add("podium-1");
      finalMedalEl.textContent = "🥇";
      finalHeadingEl.textContent = "Tebrikler, Şampiyonsun!";
      finalSubtitleEl.textContent = "1. sırada tamamladın!";
    } else if (rank === 2) {
      finalCardEl.classList.add("podium-2");
      finalMedalEl.textContent = "🥈";
      finalHeadingEl.textContent = "Harika Performans!";
      finalSubtitleEl.textContent = "2. sırada tamamladın!";
    } else if (rank === 3) {
      finalCardEl.classList.add("podium-3");
      finalMedalEl.textContent = "🥉";
      finalHeadingEl.textContent = "Podyumdasın!";
      finalSubtitleEl.textContent = "3. sırada tamamladın!";
    } else {
      finalMedalEl.textContent = "🏁";
      finalHeadingEl.textContent = "Yarışma Bitti!";
      finalSubtitleEl.textContent = "Katıldığın için teşekkürler.";
    }

    finalRankEl.textContent = rank ? `${rank}. / ${res.total_players}` : "-";
    finalScoreEl.textContent = String(state.me.score ?? 0);
    showView("FINISHED");
  }

  function renderState(state) {
    const version = typeof state.state_version === "number" ? state.state_version : -1;
    if (
      version >= 0 &&
      version === lastRenderedVersion &&
      state.phase === renderedPhase &&
      state.question_index === renderedQuestionIndex
    ) {
      return;
    }

    if (state.me) {
      joined = true;
      savedNickname = state.me.nickname;
      localStorage.setItem(STORAGE_NICKNAME, savedNickname);
      updateHeader(state.me.nickname, state.me.score);
    }

    if (
      state.phase === "QUESTION" &&
      renderedPhase === "QUESTION" &&
      state.question_index === renderedQuestionIndex
    ) {
      if (state.my_answer && state.my_answer.submitted && !answerLocked) {
        answerLocked = true;
        showWaitingScreen(state.my_answer.option_index);
        stopCountdown();
      } else if (!answerLocked) {
        const expectedDeadline = performance.now() + Math.max(0, state.remaining_ms || 0);
        if (Math.abs(expectedDeadline - timerDeadlinePerf) > 1500) {
          const q = state.question;
          startCountdown(state.remaining_ms, (q && q.time_limit) || state.time_limit_sec);
        }
      }
      lastRenderedVersion = version;
      return;
    }

    switch (state.phase) {
      case "LOBBY":
        stopCountdown();
        currentQuestionIndex = -1;
        answerLocked = false;
        pendingOptionIndex = null;
        lobbyWelcomeNameEl.textContent = state.me ? state.me.nickname : savedNickname;
        playerLobbyCountEl.textContent = String(state.players_total || 1);
        showView("LOBBY");
        break;
      case "QUESTION":
        renderQuestion(state);
        break;
      case "QUESTION_RESULT":
        renderResult(state);
        break;
      case "LEADERBOARD":
        renderLeaderboard(state);
        break;
      case "FINISHED":
        renderFinished(state);
        break;
      default:
        break;
    }

    renderedPhase = state.phase;
    renderedQuestionIndex = state.question_index;
    lastRenderedVersion = version;
  }

  // Olaylar
  joinForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const name = nicknameInput.value.trim();
    if (!name) {
      joinErrorEl.textContent = "Lütfen takma adını gir.";
      joinErrorEl.classList.remove("hidden");
      return;
    }
    joinErrorEl.classList.add("hidden");
    joinBtn.disabled = true;
    savedNickname = name;
    localStorage.setItem(STORAGE_NICKNAME, savedNickname);
    pendingJoinNickname = name;

    if (transportMode === "http") {
      httpJoin(name);
    } else if (ws && ws.readyState === WebSocket.OPEN) {
      safeSend({ type: "join", nickname: name });
    } else {
      connectWebSocket();
    }
  });

  window.addEventListener("online", () => {
    if (transportMode === "http") {
      pollPlayerState();
      return;
    }
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      reconnectAttempt = 0;
      connectWebSocket();
    }
  });

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState !== "visible") return;
    if (transportMode === "http") {
      pollPlayerState();
      return;
    }
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      reconnectAttempt = 0;
      connectWebSocket();
    }
  });

  if (savedNickname) {
    nicknameInput.value = savedNickname;
  }

  showView("JOIN");
  connectWebSocket();
})();
