from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import secrets
import time
from typing import Any, Optional
import uuid

from fastapi import FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import segno

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
QUESTIONS_PATH = BASE_DIR / "questions.json"
HOST_KEY = os.getenv("QUIZ_HOST_KEY", "1234")
MAX_NICKNAME_LEN = 20
SEND_TIMEOUT_SEC = 3.0
NO_CACHE_HEADERS = {"Cache-Control": "no-cache, no-store, must-revalidate"}
HTTP_PLAYER_TTL_SEC = 12.0


def normalize_nickname(raw: str) -> str:
    return " ".join((raw or "").strip().split())


def load_questions(path: Path) -> tuple[str, list[dict[str, Any]]]:
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, dict):
        raise ValueError("questions.json kök yapısı bir nesne (dict) olmalıdır.")

    title = str(data.get("title") or "Canlı Bilgi Yarışması").strip()
    default_time_limit = data.get("default_time_limit", 20)
    if not isinstance(default_time_limit, (int, float)) or default_time_limit < 5:
        raise ValueError("default_time_limit en az 5 saniye olmalıdır.")

    raw_questions = data.get("questions")
    if not isinstance(raw_questions, list) or len(raw_questions) == 0:
        raise ValueError("questions listesi boş olamaz.")

    validated: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_questions, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"{idx}. soru bir nesne olmalıdır.")
        q_text = str(item.get("question") or "").strip()
        if not q_text:
            raise ValueError(f"{idx}. soru metni boş olamaz.")
        options = item.get("options")
        if not isinstance(options, list) or len(options) != 4:
            raise ValueError(f"{idx}. soru tam olarak 4 şık içermelidir.")
        clean_options = [str(opt).strip() for opt in options]
        if any(not opt for opt in clean_options):
            raise ValueError(f"{idx}. soruda boş şık olamaz.")
        correct_index = item.get("correct_index")
        if (
            not isinstance(correct_index, int)
            or isinstance(correct_index, bool)
            or not (0 <= correct_index <= 3)
        ):
            raise ValueError(f"{idx}. soruda correct_index 0 ile 3 arasında tam sayı olmalıdır.")
        time_limit = item.get("time_limit", default_time_limit)
        if not isinstance(time_limit, (int, float)) or isinstance(time_limit, bool) or time_limit < 5:
            raise ValueError(f"{idx}. soruda time_limit en az 5 saniye olmalıdır.")

        validated.append(
            {
                "id": item.get("id", idx),
                "question": q_text,
                "options": clean_options,
                "correct_index": correct_index,
                "time_limit": float(time_limit),
            }
        )

    return title, validated


def is_valid_host_key(provided: Optional[str]) -> bool:
    if not HOST_KEY:
        return True
    if provided is None:
        return False
    return secrets.compare_digest(str(provided), HOST_KEY)


@dataclass
class Player:
    id: str
    nickname: str
    score: int = 0
    last_points: int = 0
    total_answer_time_ms: int = 0
    correct_count: int = 0
    connected: bool = True
    ws_connected: bool = False
    http_last_seen_mono: float = 0.0
    joined_seq: int = 0

    def is_online(self, now: Optional[float] = None) -> bool:
        if self.ws_connected:
            return True
        if self.http_last_seen_mono <= 0.0:
            return False
        cur = time.monotonic() if now is None else now
        return (cur - self.http_last_seen_mono) <= HTTP_PLAYER_TTL_SEC


@dataclass
class AnswerRecord:
    option_index: int
    elapsed_ms: int
    is_correct: bool
    points: int


class QuizEngine:
    def __init__(self, questions_path: Path) -> None:
        self.questions_path = questions_path
        self.title, self.questions = load_questions(questions_path)
        self.phase: str = "LOBBY"  # LOBBY | QUESTION | QUESTION_RESULT | LEADERBOARD | FINISHED
        self.current_index: int = -1
        self.players: dict[str, Player] = {}
        self.current_answers: dict[str, AnswerRecord] = {}
        self.question_started_mono: float = 0.0
        self.question_ends_mono: float = 0.0
        self.question_duration_sec: float = 20.0
        self.question_token: int = 0
        self.timer_task: Optional[asyncio.Task[None]] = None
        self.lock = asyncio.Lock()
        self._join_counter: int = 0
        self.state_version: int = 1

    def _bump_version_unlocked(self) -> None:
        self.state_version += 1

    def _sync_online_flags_unlocked(self, now: Optional[float] = None) -> float:
        cur = time.monotonic() if now is None else now
        changed = False
        for p in self.players.values():
            online = p.is_online(cur)
            if p.connected != online:
                p.connected = online
                changed = True
        if changed:
            self._bump_version_unlocked()
        return cur

    def _cancel_timer_unlocked(self) -> None:
        if self.timer_task is not None and not self.timer_task.done():
            self.timer_task.cancel()
        self.timer_task = None

    async def shutdown(self) -> None:
        async with self.lock:
            self._cancel_timer_unlocked()

    def _remaining_ms_unlocked(self) -> int:
        if self.phase != "QUESTION":
            return 0
        return max(0, int((self.question_ends_mono - time.monotonic()) * 1000))

    def _current_question_unlocked(self) -> Optional[dict[str, Any]]:
        if 0 <= self.current_index < len(self.questions):
            return self.questions[self.current_index]
        return None

    def _make_unique_nickname_unlocked(self, desired: str) -> tuple[str, bool]:
        existing = {p.nickname.casefold() for p in self.players.values()}
        if desired.casefold() not in existing:
            return desired, False

        suffix_num = 2
        while True:
            suffix = f" {suffix_num}"
            max_base_len = MAX_NICKNAME_LEN - len(suffix)
            base = desired[:max_base_len].rstrip() or "Oyuncu"
            candidate = f"{base}{suffix}"
            if candidate.casefold() not in existing:
                return candidate, True
            suffix_num += 1

    async def register_player(self, raw_nickname: str, via_ws: bool = True) -> tuple[Player, bool]:
        cleaned = normalize_nickname(raw_nickname)
        if not cleaned:
            raise ValueError("Lütfen geçerli bir takma ad girin.")
        cleaned = cleaned[:MAX_NICKNAME_LEN].strip()
        if not cleaned:
            raise ValueError("Lütfen geçerli bir takma ad girin.")

        async with self.lock:
            unique_name, adjusted = self._make_unique_nickname_unlocked(cleaned)
            self._join_counter += 1
            now = time.monotonic()
            player = Player(
                id=uuid.uuid4().hex,
                nickname=unique_name,
                connected=True,
                ws_connected=via_ws,
                http_last_seen_mono=0.0 if via_ws else now,
                joined_seq=self._join_counter,
            )
            self.players[player.id] = player
            self._bump_version_unlocked()
            return player, adjusted

    async def resume_player(self, player_id: str, via_ws: bool = True) -> Optional[Player]:
        if not player_id:
            return None
        async with self.lock:
            player = self.players.get(player_id)
            if player is None:
                return None
            if via_ws:
                player.ws_connected = True
            else:
                player.http_last_seen_mono = time.monotonic()
            player.connected = player.is_online()
            self._bump_version_unlocked()
            return player

    async def touch_http_player(self, player_id: str) -> tuple[Optional[Player], bool]:
        """HTTP polling oyuncusunu canlı tutar. Dönüş: (player_or_none, became_online)."""
        if not player_id:
            return None, False
        async with self.lock:
            player = self.players.get(player_id)
            if player is None:
                return None, False
            now = time.monotonic()
            was_online = player.is_online(now)
            player.http_last_seen_mono = now
            player.connected = True
            if not was_online:
                self._bump_version_unlocked()
                return player, True
            return player, False

    async def mark_player_disconnected(self, player_id: str) -> bool:
        """Oyuncuyu WS bağlantısı koptu işaretler. Herkes cevapladığı için soru bitmeli ise True döner."""
        async with self.lock:
            player = self.players.get(player_id)
            if player is None:
                return False
            now = time.monotonic()
            player.ws_connected = False
            now_online = player.is_online(now)
            changed = player.connected != now_online
            player.connected = now_online
            if changed:
                self._bump_version_unlocked()
            if not now_online and self.phase == "QUESTION" and self._all_connected_answered_unlocked(now):
                return True
            return False

    def _all_connected_answered_unlocked(self, now: Optional[float] = None) -> bool:
        cur = self._sync_online_flags_unlocked(now)
        connected_ids = [p.id for p in self.players.values() if p.is_online(cur)]
        return bool(connected_ids) and all(pid in self.current_answers for pid in connected_ids)

    def _get_rankings_unlocked(self) -> list[dict[str, Any]]:
        sorted_players = sorted(
            self.players.values(),
            key=lambda p: (-p.score, p.total_answer_time_ms, p.joined_seq),
        )
        rankings: list[dict[str, Any]] = []
        last_score: Optional[int] = None
        current_rank = 0
        for idx, p in enumerate(sorted_players, start=1):
            if last_score is None or p.score != last_score:
                current_rank = idx
                last_score = p.score
            rankings.append(
                {
                    "id": p.id,
                    "rank": current_rank,
                    "nickname": p.nickname,
                    "score": p.score,
                    "last_points": p.last_points,
                    "correct_count": p.correct_count,
                    "connected": p.connected,
                }
            )
        return rankings

    def _answer_counts_unlocked(self) -> list[int]:
        counts = [0, 0, 0, 0]
        for rec in self.current_answers.values():
            if 0 <= rec.option_index <= 3:
                counts[rec.option_index] += 1
        return counts

    async def start_next_question(self, start_from_beginning: bool = False) -> Optional[tuple[int, float]]:
        """Bir sonraki soruyu başlatır ve (question_token, duration_sec) döndürür."""
        async with self.lock:
            if start_from_beginning:
                if self.phase != "LOBBY":
                    return None
                self.current_index = 0
            else:
                if self.phase not in ("QUESTION_RESULT", "LEADERBOARD"):
                    return None
                if self.current_index + 1 >= len(self.questions):
                    self._cancel_timer_unlocked()
                    self.phase = "FINISHED"
                    self._bump_version_unlocked()
                    return None
                self.current_index += 1

            question = self._current_question_unlocked()
            if question is None:
                self.phase = "FINISHED"
                self._bump_version_unlocked()
                return None

            self._cancel_timer_unlocked()
            self.current_answers = {}
            for p in self.players.values():
                p.last_points = 0

            duration = float(question["time_limit"])
            now = time.monotonic()
            self.question_duration_sec = duration
            self.question_started_mono = now
            self.question_ends_mono = now + duration
            self.question_token += 1
            self.phase = "QUESTION"
            self._bump_version_unlocked()
            return self.question_token, duration

    async def submit_answer(
        self, player_id: str, question_index: Any, option_index: Any
    ) -> tuple[bool, str, bool]:
        """Dönüş: (accepted, message, should_finish_question)."""
        async with self.lock:
            if self.phase != "QUESTION":
                return False, "Şu anda aktif bir soru bulunmuyor.", False
            if player_id not in self.players:
                return False, "Oyuncu oturumu bulunamadı.", False
            if not isinstance(question_index, int) or isinstance(question_index, bool):
                return False, "Geçersiz soru numarası.", False
            if question_index != self.current_index:
                return False, "Bu soru artık aktif değil.", False
            if (
                not isinstance(option_index, int)
                or isinstance(option_index, bool)
                or not (0 <= option_index <= 3)
            ):
                return False, "Geçersiz şık seçimi.", False
            if player_id in self.current_answers:
                return False, "Bu soruya zaten cevap verdiniz.", False

            question = self._current_question_unlocked()
            if question is None:
                return False, "Soru bulunamadı.", False

            now = time.monotonic()
            if now >= self.question_ends_mono:
                return False, "Süre doldu.", True

            elapsed = max(0.0, min(self.question_duration_sec, now - self.question_started_mono))
            elapsed_ms = int(round(elapsed * 1000))
            is_correct = option_index == question["correct_index"]
            if is_correct:
                ratio = max(0.0, min(1.0, 1.0 - (elapsed / self.question_duration_sec)))
                points = int(round(500 + 500 * ratio))
            else:
                points = 0

            self.current_answers[player_id] = AnswerRecord(
                option_index=option_index,
                elapsed_ms=elapsed_ms,
                is_correct=is_correct,
                points=points,
            )
            self._bump_version_unlocked()
            should_finish = self._all_connected_answered_unlocked(now)
            return True, "Cevabınız alındı.", should_finish

    async def finish_current_question(self, expected_token: Optional[int] = None) -> bool:
        async with self.lock:
            if self.phase != "QUESTION":
                return False
            if expected_token is not None and expected_token != self.question_token:
                return False

            self._cancel_timer_unlocked()
            for p in self.players.values():
                p.last_points = 0

            for pid, rec in self.current_answers.items():
                player = self.players.get(pid)
                if player is None:
                    continue
                player.last_points = rec.points
                player.score += rec.points
                if rec.is_correct:
                    player.correct_count += 1
                    player.total_answer_time_ms += rec.elapsed_ms

            self.phase = "QUESTION_RESULT"
            self._bump_version_unlocked()
            return True

    async def show_leaderboard(self) -> bool:
        async with self.lock:
            if self.phase != "QUESTION_RESULT":
                return False
            if self.current_index + 1 >= len(self.questions):
                self.phase = "FINISHED"
            else:
                self.phase = "LEADERBOARD"
            self._bump_version_unlocked()
            return True

    async def advance_after_result_or_leaderboard(self) -> tuple[bool, Optional[tuple[int, float]]]:
        """Dönüş: (state_changed, timer_info_or_none)."""
        async with self.lock:
            if self.phase not in ("QUESTION_RESULT", "LEADERBOARD"):
                return False, None
            if self.current_index + 1 >= len(self.questions):
                self._cancel_timer_unlocked()
                self.phase = "FINISHED"
                self._bump_version_unlocked()
                return True, None

            self.current_index += 1
            question = self._current_question_unlocked()
            if question is None:
                self.phase = "FINISHED"
                self._bump_version_unlocked()
                return True, None

            self._cancel_timer_unlocked()
            self.current_answers = {}
            for p in self.players.values():
                p.last_points = 0

            duration = float(question["time_limit"])
            now = time.monotonic()
            self.question_duration_sec = duration
            self.question_started_mono = now
            self.question_ends_mono = now + duration
            self.question_token += 1
            self.phase = "QUESTION"
            self._bump_version_unlocked()
            return True, (self.question_token, duration)

    async def reset_game(self, clear_players: bool = False) -> Optional[str]:
        """Oyunu sıfırlar ve questions.json dosyasını yeniden yükler. Hata mesajı varsa döner."""
        warning: Optional[str] = None
        reloaded: Optional[tuple[str, list[dict[str, Any]]]] = None
        try:
            reloaded = load_questions(self.questions_path)
        except Exception as exc:
            warning = f"questions.json yeniden yüklenemedi, mevcut sorular korunuyor: {exc}"

        async with self.lock:
            self._cancel_timer_unlocked()
            if reloaded is not None:
                self.title, self.questions = reloaded
            self.phase = "LOBBY"
            self.current_index = -1
            self.current_answers = {}
            self.question_started_mono = 0.0
            self.question_ends_mono = 0.0
            self.question_token += 1

            if clear_players:
                self.players.clear()
                self._join_counter = 0
            else:
                for p in self.players.values():
                    p.score = 0
                    p.last_points = 0
                    p.total_answer_time_ms = 0
                    p.correct_count = 0
            self._bump_version_unlocked()

        return warning

    async def set_timer_task(self, token: int, task: asyncio.Task[None]) -> None:
        async with self.lock:
            if self.phase == "QUESTION" and self.question_token == token:
                self.timer_task = task
            else:
                task.cancel()

    async def build_host_state(self) -> dict[str, Any]:
        async with self.lock:
            self._sync_online_flags_unlocked()
            total_questions = len(self.questions)
            players_total = len(self.players)
            players_connected = sum(1 for p in self.players.values() if p.connected)
            answered_count = len(self.current_answers)
            players_list = [
                {
                    "id": p.id,
                    "nickname": p.nickname,
                    "score": p.score,
                    "connected": p.connected,
                }
                for p in sorted(self.players.values(), key=lambda x: x.joined_seq)
            ]

            payload: dict[str, Any] = {
                "type": "host_state",
                "state_version": self.state_version,
                "title": self.title,
                "phase": self.phase,
                "question_index": self.current_index,
                "total_questions": total_questions,
                "is_last_question": self.current_index >= total_questions - 1 and total_questions > 0,
                "players_total": players_total,
                "players_connected": players_connected,
                "answered_count": answered_count,
                "players": players_list,
                "question": None,
                "counts": [0, 0, 0, 0],
                "leaderboard": [],
                "podium": [],
                "remaining_ms": 0,
                "time_limit_sec": 0,
            }

            q = self._current_question_unlocked()
            if q is not None and self.phase in ("QUESTION", "QUESTION_RESULT"):
                question_view: dict[str, Any] = {
                    "id": q["id"],
                    "question": q["question"],
                    "options": q["options"],
                    "time_limit": q["time_limit"],
                }
                if self.phase == "QUESTION_RESULT":
                    question_view["correct_index"] = q["correct_index"]
                    payload["counts"] = self._answer_counts_unlocked()
                else:
                    payload["remaining_ms"] = self._remaining_ms_unlocked()
                payload["question"] = question_view
                payload["time_limit_sec"] = q["time_limit"]

            if self.phase in ("LEADERBOARD", "FINISHED"):
                rankings = self._get_rankings_unlocked()
                payload["leaderboard"] = rankings[:10]
                if self.phase == "FINISHED":
                    payload["podium"] = rankings[:3]

            return payload

    async def build_host_stats_update(self) -> dict[str, Any]:
        async with self.lock:
            self._sync_online_flags_unlocked()
            players_list = [
                {
                    "id": p.id,
                    "nickname": p.nickname,
                    "score": p.score,
                    "connected": p.connected,
                }
                for p in sorted(self.players.values(), key=lambda x: x.joined_seq)
            ]
            return {
                "type": "host_stats",
                "state_version": self.state_version,
                "phase": self.phase,
                "players_total": len(self.players),
                "players_connected": sum(1 for p in self.players.values() if p.connected),
                "answered_count": len(self.current_answers),
                "players": players_list,
            }

    async def build_player_states(self, only_player_id: Optional[str] = None) -> dict[str, dict[str, Any]]:
        async with self.lock:
            total_questions = len(self.questions)
            players_total = len(self.players)
            remaining_ms = self._remaining_ms_unlocked()
            q = self._current_question_unlocked()
            rankings_by_id: dict[str, dict[str, Any]] = {}
            if self.phase in ("QUESTION_RESULT", "LEADERBOARD", "FINISHED"):
                for entry in self._get_rankings_unlocked():
                    rankings_by_id[entry["id"]] = entry

            target_ids = [only_player_id] if only_player_id is not None else list(self.players.keys())
            result: dict[str, dict[str, Any]] = {}

            for pid in target_ids:
                player = self.players.get(pid)
                if player is None:
                    continue

                base: dict[str, Any] = {
                    "type": "player_state",
                    "state_version": self.state_version,
                    "title": self.title,
                    "phase": self.phase,
                    "question_index": self.current_index,
                    "total_questions": total_questions,
                    "is_last_question": self.current_index >= total_questions - 1 and total_questions > 0,
                    "players_total": players_total,
                    "me": {
                        "id": player.id,
                        "nickname": player.nickname,
                        "score": player.score,
                        "last_points": player.last_points,
                        "correct_count": player.correct_count,
                        "rank": rankings_by_id[pid]["rank"] if pid in rankings_by_id else None,
                    },
                    "remaining_ms": remaining_ms,
                    "time_limit_sec": q["time_limit"] if q is not None else 0,
                    "question": None,
                    "my_answer": None,
                    "last_result": None,
                }

                if q is not None and self.phase == "QUESTION":
                    base["question"] = {
                        "id": q["id"],
                        "question": q["question"],
                        "options": q["options"],
                        "time_limit": q["time_limit"],
                    }
                    rec = self.current_answers.get(pid)
                    if rec is not None:
                        base["my_answer"] = {
                            "option_index": rec.option_index,
                            "submitted": True,
                        }
                elif q is not None and self.phase == "QUESTION_RESULT":
                    rec = self.current_answers.get(pid)
                    correct_index = q["correct_index"]
                    base["question"] = {
                        "id": q["id"],
                        "question": q["question"],
                        "options": q["options"],
                        "correct_index": correct_index,
                    }
                    base["last_result"] = {
                        "answered": rec is not None,
                        "option_index": rec.option_index if rec is not None else None,
                        "is_correct": rec.is_correct if rec is not None else False,
                        "points_earned": rec.points if rec is not None else 0,
                        "correct_index": correct_index,
                        "correct_text": q["options"][correct_index],
                        "rank": rankings_by_id[pid]["rank"] if pid in rankings_by_id else None,
                        "total_players": players_total,
                        "total_score": player.score,
                    }
                elif self.phase in ("LEADERBOARD", "FINISHED"):
                    rank = rankings_by_id[pid]["rank"] if pid in rankings_by_id else None
                    base["last_result"] = {
                        "rank": rank,
                        "total_players": players_total,
                        "total_score": player.score,
                        "correct_count": player.correct_count,
                    }

                result[pid] = base

            return result

    async def get_health_summary(self) -> dict[str, Any]:
        async with self.lock:
            self._sync_online_flags_unlocked()
            return {
                "status": "ok",
                "title": self.title,
                "phase": self.phase,
                "players_total": len(self.players),
                "players_connected": sum(1 for p in self.players.values() if p.connected),
                "questions_count": len(self.questions),
                "host_auth_required": bool(HOST_KEY),
            }


class ConnectionManager:
    def __init__(self) -> None:
        self.host_sockets: set[WebSocket] = set()
        self.player_sockets: dict[str, WebSocket] = {}

    async def connect_host(self, ws: WebSocket) -> None:
        self.host_sockets.add(ws)

    def disconnect_host(self, ws: WebSocket) -> None:
        self.host_sockets.discard(ws)

    async def connect_player(self, player_id: str, ws: WebSocket) -> None:
        old_ws = self.player_sockets.get(player_id)
        self.player_sockets[player_id] = ws
        if old_ws is not None and old_ws is not ws:
            try:
                await asyncio.wait_for(
                    old_ws.close(code=4002, reason="Başka bir bağlantı açıldı"),
                    timeout=1.0,
                )
            except Exception:
                pass

    def disconnect_player(self, player_id: str, ws: WebSocket) -> bool:
        """Yalnızca aktif soket kapanıyorsa haritadan çıkarır ve True döner."""
        if self.player_sockets.get(player_id) is ws:
            self.player_sockets.pop(player_id, None)
            return True
        return False

    async def _safe_send_text(self, ws: WebSocket, payload_text: str) -> bool:
        try:
            await asyncio.wait_for(ws.send_text(payload_text), timeout=SEND_TIMEOUT_SEC)
            return True
        except Exception:
            return False

    async def send_json(self, ws: WebSocket, payload: dict[str, Any]) -> bool:
        text = json.dumps(payload, ensure_ascii=False)
        return await self._safe_send_text(ws, text)

    async def broadcast_hosts(self, payload: dict[str, Any]) -> None:
        sockets = list(self.host_sockets)
        if not sockets:
            return
        text = json.dumps(payload, ensure_ascii=False)
        results = await asyncio.gather(
            *(self._safe_send_text(ws, text) for ws in sockets),
            return_exceptions=True,
        )
        for ws, ok in zip(sockets, results):
            if ok is not True:
                self.host_sockets.discard(ws)
                try:
                    await asyncio.wait_for(ws.close(), timeout=0.5)
                except Exception:
                    pass

    async def broadcast_players_json(self, payload: dict[str, Any]) -> None:
        items = list(self.player_sockets.items())
        if not items:
            return
        text = json.dumps(payload, ensure_ascii=False)
        results = await asyncio.gather(
            *(self._safe_send_text(ws, text) for _, ws in items),
            return_exceptions=True,
        )
        for (pid, ws), ok in zip(items, results):
            if ok is not True and self.player_sockets.get(pid) is ws:
                self.player_sockets.pop(pid, None)
                try:
                    await asyncio.wait_for(ws.close(), timeout=0.5)
                except Exception:
                    pass

    async def broadcast_players_state(self, quiz_engine: QuizEngine) -> None:
        items = list(self.player_sockets.items())
        if not items:
            return
        states = await quiz_engine.build_player_states()
        tasks = []
        valid_items = []
        for pid, ws in items:
            state = states.get(pid)
            if state is None:
                continue
            text = json.dumps(state, ensure_ascii=False)
            valid_items.append((pid, ws))
            tasks.append(self._safe_send_text(ws, text))

        if not tasks:
            return

        results = await asyncio.gather(*tasks, return_exceptions=True)
        for (pid, ws), ok in zip(valid_items, results):
            if ok is not True and self.player_sockets.get(pid) is ws:
                self.player_sockets.pop(pid, None)
                try:
                    await asyncio.wait_for(ws.close(), timeout=0.5)
                except Exception:
                    pass

    async def send_player_state(self, quiz_engine: QuizEngine, player_id: str, ws: WebSocket) -> bool:
        states = await quiz_engine.build_player_states(only_player_id=player_id)
        state = states.get(player_id)
        if state is None:
            return False
        return await self.send_json(ws, state)

    async def send_all_and_disconnect_players(self, payload: dict[str, Any]) -> None:
        items = list(self.player_sockets.items())
        self.player_sockets.clear()
        if not items:
            return
        text = json.dumps(payload, ensure_ascii=False)

        async def _notify_and_close(ws: WebSocket) -> None:
            try:
                await asyncio.wait_for(ws.send_text(text), timeout=SEND_TIMEOUT_SEC)
            except Exception:
                pass
            try:
                await asyncio.wait_for(ws.close(code=1000, reason="Oyun sıfırlandı"), timeout=0.5)
            except Exception:
                pass

        await asyncio.gather(*(_notify_and_close(ws) for _, ws in items), return_exceptions=True)


engine = QuizEngine(QUESTIONS_PATH)
manager = ConnectionManager()


async def broadcast_full_state() -> None:
    host_state = await engine.build_host_state()
    await asyncio.gather(
        manager.broadcast_hosts(host_state),
        manager.broadcast_players_state(engine),
        return_exceptions=True,
    )


async def broadcast_host_stats() -> None:
    stats = await engine.build_host_stats_update()
    await manager.broadcast_hosts(stats)


async def run_question_timer(token: int, duration_sec: float) -> None:
    try:
        await asyncio.sleep(duration_sec)
        finished = await engine.finish_current_question(expected_token=token)
        if finished:
            await broadcast_full_state()
    except asyncio.CancelledError:
        return


def schedule_question_timer(token: int, duration_sec: float) -> None:
    task = asyncio.create_task(run_question_timer(token, duration_sec))
    asyncio.create_task(engine.set_timer_task(token, task))


@asynccontextmanager
async def lifespan(_: FastAPI):
    port = os.getenv("PORT", "8000")
    print("=" * 60)
    print(f"Canlı Quiz Sunucusu Başlatıldı: {engine.title}")
    print(f"Yüklü soru sayısı : {len(engine.questions)}")
    if HOST_KEY:
        print(f"Host PIN koruması : AÇIK (PIN: {HOST_KEY})")
        print(f"Host ekranı       : http://localhost:{port}/host?key={HOST_KEY}")
    else:
        print("Host PIN koruması : KAPALI")
        print(f"Host ekranı       : http://localhost:{port}/host")
    print(f"Oyuncu ekranı     : http://localhost:{port}/play")
    print("=" * 60)
    try:
        yield
    finally:
        await engine.shutdown()


app = FastAPI(title="Canlı Quiz Uygulaması", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class HostVerifyRequest(BaseModel):
    key: str = ""


class HostCommandRequest(BaseModel):
    type: str
    clear_players: bool = False


class PlayJoinRequest(BaseModel):
    nickname: str = ""


class PlayResumeRequest(BaseModel):
    player_id: str = ""


class PlayAnswerRequest(BaseModel):
    player_id: str = ""
    question_index: int
    option_index: int


def _require_host_key(x_host_key: Optional[str], key: Optional[str]) -> None:
    provided = x_host_key if x_host_key is not None else key
    if not is_valid_host_key(provided):
        raise HTTPException(status_code=401, detail="Geçersiz Host PIN")


async def execute_host_command(msg: dict[str, Any]) -> tuple[dict[str, Any], Optional[str]]:
    msg_type = msg.get("type")

    if msg_type == "start_game":
        timer_info = await engine.start_next_question(start_from_beginning=True)
        if timer_info is not None:
            token, duration = timer_info
            await broadcast_full_state()
            schedule_question_timer(token, duration)
        return await engine.build_host_state(), None

    if msg_type == "end_question":
        finished = await engine.finish_current_question()
        if finished:
            await broadcast_full_state()
        return await engine.build_host_state(), None

    if msg_type == "show_leaderboard":
        changed = await engine.show_leaderboard()
        if changed:
            await broadcast_full_state()
        return await engine.build_host_state(), None

    if msg_type == "next_question":
        changed, timer_info = await engine.advance_after_result_or_leaderboard()
        if changed:
            await broadcast_full_state()
            if timer_info is not None:
                token, duration = timer_info
                schedule_question_timer(token, duration)
        return await engine.build_host_state(), None

    if msg_type == "reset_game":
        clear_players = bool(msg.get("clear_players", False))
        warning = await engine.reset_game(clear_players=clear_players)
        if clear_players:
            await manager.send_all_and_disconnect_players(
                {"type": "session_reset", "message": "Yarışma sıfırlandı. Tekrar katılabilirsiniz."}
            )
            state = await engine.build_host_state()
            await manager.broadcast_hosts(state)
            return state, warning
        await broadcast_full_state()
        return await engine.build_host_state(), warning

    raise ValueError(f"Bilinmeyen komut: {msg_type}")


@app.get("/")
async def index_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "play.html", headers=NO_CACHE_HEADERS)


@app.get("/play")
async def play_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "play.html", headers=NO_CACHE_HEADERS)


@app.get("/host")
async def host_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "host.html", headers=NO_CACHE_HEADERS)


@app.get("/api/health")
async def health_check() -> JSONResponse:
    return JSONResponse(await engine.get_health_summary())


@app.get("/api/qr")
async def generate_qr(data: str = Query(..., min_length=1, max_length=512)) -> Response:
    qr = segno.make(data, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="svg", scale=10, border=2, dark="#0f172a", light="#ffffff")
    return Response(
        content=buf.getvalue(),
        media_type="image/svg+xml",
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/host/verify")
async def verify_host_key(body: HostVerifyRequest) -> JSONResponse:
    if is_valid_host_key(body.key):
        return JSONResponse({"ok": True})
    raise HTTPException(status_code=401, detail="Geçersiz Host PIN")


@app.get("/api/host/state")
async def http_host_state(
    x_host_key: Optional[str] = Header(default=None),
    key: Optional[str] = Query(default=None),
) -> JSONResponse:
    _require_host_key(x_host_key, key)
    return JSONResponse(await engine.build_host_state(), headers=NO_CACHE_HEADERS)


@app.post("/api/host/command")
async def http_host_command(
    body: HostCommandRequest,
    x_host_key: Optional[str] = Header(default=None),
    key: Optional[str] = Query(default=None),
) -> JSONResponse:
    _require_host_key(x_host_key, key)
    try:
        state, warning = await execute_host_command(
            {"type": body.type, "clear_players": body.clear_players}
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse({"ok": True, "state": state, "warning": warning}, headers=NO_CACHE_HEADERS)


@app.post("/api/play/join")
async def http_play_join(body: PlayJoinRequest) -> JSONResponse:
    try:
        player, adjusted = await engine.register_player(body.nickname, via_ws=False)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    states = await engine.build_player_states(only_player_id=player.id)
    await broadcast_host_stats()
    if engine.phase == "LOBBY":
        await manager.broadcast_players_json({"type": "lobby_count", "player_count": len(engine.players)})

    return JSONResponse(
        {
            "joined": {
                "type": "joined",
                "player_id": player.id,
                "nickname": player.nickname,
                "nickname_adjusted": adjusted,
                "restored": False,
            },
            "state": states.get(player.id),
        },
        headers=NO_CACHE_HEADERS,
    )


@app.post("/api/play/resume")
async def http_play_resume(body: PlayResumeRequest) -> JSONResponse:
    requested_id = (body.player_id or "").strip()
    player = await engine.resume_player(requested_id, via_ws=False)
    if player is None:
        return JSONResponse({"found": False}, headers=NO_CACHE_HEADERS)

    states = await engine.build_player_states(only_player_id=player.id)
    await broadcast_host_stats()
    return JSONResponse(
        {
            "found": True,
            "joined": {
                "type": "joined",
                "player_id": player.id,
                "nickname": player.nickname,
                "nickname_adjusted": False,
                "restored": True,
            },
            "state": states.get(player.id),
        },
        headers=NO_CACHE_HEADERS,
    )


@app.get("/api/play/state")
async def http_play_state(player_id: str = Query(..., min_length=1)) -> JSONResponse:
    player, became_online = await engine.touch_http_player(player_id.strip())
    if player is None:
        return JSONResponse({"found": False, "reset": True}, headers=NO_CACHE_HEADERS)
    if became_online:
        await broadcast_host_stats()
    states = await engine.build_player_states(only_player_id=player.id)
    return JSONResponse({"found": True, "state": states.get(player.id)}, headers=NO_CACHE_HEADERS)


@app.post("/api/play/answer")
async def http_play_answer(body: PlayAnswerRequest) -> JSONResponse:
    pid = (body.player_id or "").strip()
    player, became_online = await engine.touch_http_player(pid)
    if player is None:
        return JSONResponse(
            {"accepted": False, "message": "Oyuncu oturumu bulunamadı.", "reset": True},
            headers=NO_CACHE_HEADERS,
        )

    accepted, message, should_finish = await engine.submit_answer(
        player_id=pid,
        question_index=body.question_index,
        option_index=body.option_index,
    )
    if should_finish and await engine.finish_current_question():
        await broadcast_full_state()
    elif accepted or became_online:
        await broadcast_host_stats()

    states = await engine.build_player_states(only_player_id=pid)
    return JSONResponse(
        {
            "accepted": accepted,
            "question_index": body.question_index,
            "option_index": body.option_index,
            "message": message,
            "state": states.get(pid),
        },
        headers=NO_CACHE_HEADERS,
    )


@app.websocket("/ws/host")
async def ws_host(ws: WebSocket, key: Optional[str] = Query(default=None)) -> None:
    await ws.accept()
    if not is_valid_host_key(key):
        await manager.send_json(ws, {"type": "auth_error", "message": "Geçersiz Host PIN."})
        await ws.close(code=4001, reason="Yetkisiz erişim")
        return

    await manager.connect_host(ws)
    try:
        initial_state = await engine.build_host_state()
        await manager.send_json(ws, initial_state)

        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                await manager.send_json(ws, {"type": "error", "message": "Geçersiz JSON mesajı."})
                continue

            if not isinstance(msg, dict):
                continue

            msg_type = msg.get("type")

            if msg_type == "ping":
                await manager.send_json(ws, {"type": "pong"})
                continue

            if msg_type in ("start_game", "end_question", "show_leaderboard", "next_question", "reset_game"):
                try:
                    state, warning = await execute_host_command(msg)
                except ValueError as exc:
                    await manager.send_json(ws, {"type": "error", "message": str(exc)})
                    continue
                if msg_type == "start_game" and state.get("phase") != "QUESTION":
                    await manager.send_json(ws, state)
                if warning:
                    await manager.send_json(ws, {"type": "warning", "message": warning})
                continue

            await manager.send_json(ws, {"type": "error", "message": f"Bilinmeyen komut: {msg_type}"})

    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        manager.disconnect_host(ws)


@app.websocket("/ws/play")
async def ws_play(ws: WebSocket) -> None:
    await ws.accept()
    player_id: Optional[str] = None

    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                await manager.send_json(ws, {"type": "error", "message": "Geçersiz mesaj formatı."})
                continue

            if not isinstance(msg, dict):
                continue

            msg_type = msg.get("type")

            if msg_type == "ping":
                await manager.send_json(ws, {"type": "pong"})
                continue

            if msg_type == "resume":
                requested_id = str(msg.get("player_id") or "").strip()
                player = await engine.resume_player(requested_id)
                if player is None:
                    await manager.send_json(
                        ws,
                        {
                            "type": "session_not_found",
                            "message": "Önceki oturum bulunamadı. Lütfen yeniden katılın.",
                        },
                    )
                    continue

                if player_id is not None and player_id != player.id:
                    if manager.disconnect_player(player_id, ws):
                        should_finish = await engine.mark_player_disconnected(player_id)
                        if should_finish and await engine.finish_current_question():
                            await broadcast_full_state()

                player_id = player.id
                await manager.connect_player(player_id, ws)
                await manager.send_json(
                    ws,
                    {
                        "type": "joined",
                        "player_id": player.id,
                        "nickname": player.nickname,
                        "nickname_adjusted": False,
                        "restored": True,
                    },
                )
                await manager.send_player_state(engine, player_id, ws)
                await broadcast_host_stats()
                continue

            if msg_type == "join":
                raw_name = str(msg.get("nickname") or "")
                try:
                    player, adjusted = await engine.register_player(raw_name)
                except ValueError as exc:
                    await manager.send_json(ws, {"type": "join_error", "message": str(exc)})
                    continue

                if player_id is not None and player_id != player.id:
                    if manager.disconnect_player(player_id, ws):
                        should_finish = await engine.mark_player_disconnected(player_id)
                        if should_finish and await engine.finish_current_question():
                            await broadcast_full_state()

                player_id = player.id
                await manager.connect_player(player_id, ws)
                await manager.send_json(
                    ws,
                    {
                        "type": "joined",
                        "player_id": player.id,
                        "nickname": player.nickname,
                        "nickname_adjusted": adjusted,
                        "restored": False,
                    },
                )
                await manager.send_player_state(engine, player_id, ws)
                await broadcast_host_stats()
                if engine.phase == "LOBBY":
                    await manager.broadcast_players_json(
                        {"type": "lobby_count", "player_count": len(engine.players)}
                    )
                continue

            if msg_type == "submit_answer":
                if player_id is None:
                    await manager.send_json(
                        ws, {"type": "answer_rejected", "message": "Önce yarışmaya katılmalısınız."}
                    )
                    continue

                question_index = msg.get("question_index")
                option_index = msg.get("option_index")
                accepted, message, should_finish = await engine.submit_answer(
                    player_id=player_id,
                    question_index=question_index,
                    option_index=option_index,
                )
                if not accepted:
                    await manager.send_json(ws, {"type": "answer_rejected", "message": message})
                    if should_finish and await engine.finish_current_question():
                        await broadcast_full_state()
                    continue

                await manager.send_json(
                    ws,
                    {
                        "type": "answer_accepted",
                        "question_index": question_index,
                        "option_index": option_index,
                        "message": message,
                    },
                )
                if should_finish and await engine.finish_current_question():
                    await broadcast_full_state()
                else:
                    await broadcast_host_stats()
                continue

            await manager.send_json(ws, {"type": "error", "message": f"Bilinmeyen mesaj: {msg_type}"})

    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        if player_id is not None and manager.disconnect_player(player_id, ws):
            should_finish = await engine.mark_player_disconnected(player_id)
            if should_finish and await engine.finish_current_question():
                await broadcast_full_state()
            else:
                await broadcast_host_stats()
