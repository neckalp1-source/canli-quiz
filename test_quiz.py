from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from typing import Any

import httpx
import websockets

BASE_DIR = Path(__file__).resolve().parent
QUESTIONS_PATH = BASE_DIR / "questions.json"
TEST_HOST = "127.0.0.1"
TEST_KEY = "testpin99"


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((TEST_HOST, 0))
        return int(s.getsockname()[1])


async def recv_json(ws: websockets.WebSocketClientProtocol, timeout: float = 5.0) -> dict[str, Any]:
    raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
    return json.loads(raw)


async def wait_for_type(
    ws: websockets.WebSocketClientProtocol,
    msg_type: str,
    predicate=None,
    timeout: float = 8.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Beklenen mesaj tipi gelmedi: {msg_type}")
        msg = await recv_json(ws, timeout=remaining)
        if msg.get("type") == msg_type and (predicate is None or predicate(msg)):
            return msg


async def run_all_tests(port: int) -> None:
    base_http = f"http://{TEST_HOST}:{port}"
    base_ws = f"ws://{TEST_HOST}:{port}"

    with QUESTIONS_PATH.open("r", encoding="utf-8") as f:
        q_data = json.load(f)
    questions = q_data["questions"]
    assert len(questions) >= 2, "Test için en az 2 soru gerekir."

    # 1. HTTP, statik dosyalar ve dinamik QR testi
    async with httpx.AsyncClient(base_url=base_http, timeout=10.0) as client:
        for path in ("/", "/play", "/host", "/static/common.css", "/static/host.js", "/static/play.js"):
            r = await client.get(path)
            assert r.status_code == 200, f"{path} beklenen 200 yerine {r.status_code}"

        health = (await client.get("/api/health")).json()
        assert health["status"] == "ok"
        assert health["questions_count"] == len(questions)
        assert health["host_auth_required"] is True

        qr_resp = await client.get("/api/qr", params={"data": "https://ornek.trycloudflare.com/play"})
        assert qr_resp.status_code == 200
        assert "image/svg+xml" in qr_resp.headers.get("content-type", "")
        assert "<svg" in qr_resp.text

        # Host PIN doğrulama
        bad = await client.post("/api/host/verify", json={"key": "yanlis"})
        assert bad.status_code == 401, f"Yanlış PIN 401 dönmeli, dönen: {bad.status_code}"
        good = await client.post("/api/host/verify", json={"key": TEST_KEY})
        assert good.status_code == 200 and good.json().get("ok") is True

    print("[PASS] 1. HTTP rotaları, statik dosyalar, QR SVG ve Host PIN API doğrulandı.")

    # 2. WebSocket Host PIN reddi
    async with websockets.connect(f"{base_ws}/ws/host?key=yanlis") as bad_host_ws:
        err = await recv_json(bad_host_ws)
        assert err["type"] == "auth_error"
        try:
            await asyncio.wait_for(bad_host_ws.recv(), timeout=3.0)
            raise AssertionError("Yetkisiz host soketi kapatılmalıydı.")
        except websockets.ConnectionClosed as exc:
            assert exc.code == 4001, f"Beklenen close code 4001, gelen {exc.code}"

    print("[PASS] 2. Yetkisiz /ws/host bağlantısı 4001 ile reddedildi.")

    # 3. Host bağlantısı ve 50 eşzamanlı oyuncu + isim çakışması
    host_ws = await websockets.connect(f"{base_ws}/ws/host?key={TEST_KEY}")
    player_sockets: list[websockets.WebSocketClientProtocol] = []
    player_infos: list[dict[str, Any]] = []

    try:
        init_host = await wait_for_type(host_ws, "host_state")
        assert init_host["phase"] == "LOBBY"

        # 3 oyuncu aynı "Ayşe" adını istesin (sıralı olarak kesin deterministik test için)
        desired_names = ["Ayşe", "Ayşe", "Ayşe"] + [f"Oyuncu {i}" for i in range(4, 51)]
        assert len(desired_names) == 50

        async def connect_and_join(name: str) -> tuple[websockets.WebSocketClientProtocol, dict[str, Any]]:
            ws = await websockets.connect(f"{base_ws}/ws/play", ping_interval=None)
            await ws.send(json.dumps({"type": "join", "nickname": name}))
            joined = await wait_for_type(ws, "joined")
            _ = await wait_for_type(ws, "player_state")
            return ws, joined

        # İlk 3 çakışan ismi sıralı bağla ki "Ayşe", "Ayşe 2", "Ayşe 3" sırası net doğrulansın
        for i in range(3):
            ws, info = await connect_and_join(desired_names[i])
            player_sockets.append(ws)
            player_infos.append(info)

        assert [p["nickname"] for p in player_infos[:3]] == ["Ayşe", "Ayşe 2", "Ayşe 3"], (
            f"İsim çakışma sonucu beklenenden farklı: {[p['nickname'] for p in player_infos[:3]]}"
        )
        assert player_infos[0]["nickname_adjusted"] is False
        assert player_infos[1]["nickname_adjusted"] is True
        assert player_infos[2]["nickname_adjusted"] is True

        # Kalan 47 oyuncuyu paralel bağla
        rest = await asyncio.gather(*(connect_and_join(n) for n in desired_names[3:]))
        for ws, info in rest:
            player_sockets.append(ws)
            player_infos.append(info)

        assert len(player_sockets) == 50
        # Tüm player_id'ler benzersiz olmalı
        assert len({p["player_id"] for p in player_infos}) == 50

        host_stats = await wait_for_type(
            host_ws,
            "host_stats",
            predicate=lambda m: m.get("players_total") == 50 and m.get("players_connected") == 50,
            timeout=8.0,
        )
        assert host_stats["players_total"] == 50
        assert host_stats["players_connected"] == 50
        print("[PASS] 3. 50 eşzamanlı oyuncu bağlandı ve isim çakışması ('Ayşe', 'Ayşe 2', 'Ayşe 3') çözüldü.")

        # 4. Soru 1 başlatma, hıza bağlı puanlama, cevap kilidi ve otomatik sonuç geçişi
        q0_correct = questions[0]["correct_index"]
        q0_wrong = (q0_correct + 1) % 4

        await host_ws.send(json.dumps({"type": "start_game"}))
        h_q0 = await wait_for_type(host_ws, "host_state", predicate=lambda m: m.get("phase") == "QUESTION")
        assert h_q0["question_index"] == 0
        assert h_q0["remaining_ms"] > 0

        p_q0_states = await asyncio.gather(
            *(wait_for_type(ws, "player_state", predicate=lambda m: m.get("phase") == "QUESTION") for ws in player_sockets)
        )
        assert all(s["remaining_ms"] > 0 for s in p_q0_states)

        # Oyuncu 0 anında doğru cevap verir
        await player_sockets[0].send(json.dumps({"type": "submit_answer", "question_index": 0, "option_index": q0_correct}))
        ack0 = await wait_for_type(player_sockets[0], "answer_accepted")
        assert ack0["option_index"] == q0_correct

        # Oyuncu 0 ikinci kez cevap değiştirmeyi dener -> reddedilmeli
        await player_sockets[0].send(json.dumps({"type": "submit_answer", "question_index": 0, "option_index": q0_wrong}))
        rej0 = await wait_for_type(player_sockets[0], "answer_rejected")
        assert rej0["type"] == "answer_rejected"

        # Oyuncu 2 yanlış cevap verir
        await player_sockets[2].send(json.dumps({"type": "submit_answer", "question_index": 0, "option_index": q0_wrong}))
        await wait_for_type(player_sockets[2], "answer_accepted")

        # 1.25 sn bekle -> Oyuncu 1 daha geç doğru cevap versin
        await asyncio.sleep(1.25)
        await player_sockets[1].send(json.dumps({"type": "submit_answer", "question_index": 0, "option_index": q0_correct}))
        await wait_for_type(player_sockets[1], "answer_accepted")

        # Kalan 47 oyuncu da paralel cevap göndersin (karışık doğru/yanlış)
        async def submit_rest(idx: int) -> None:
            choice = q0_correct if idx % 2 == 0 else (q0_correct + (idx % 3) + 1) % 4
            await player_sockets[idx].send(
                json.dumps({"type": "submit_answer", "question_index": 0, "option_index": choice})
            )

        await asyncio.gather(*(submit_rest(i) for i in range(3, 50)))

        # Herkes cevapladığı için 20 sn dolmadan otomatik QUESTION_RESULT gelmeli
        h_res0 = await wait_for_type(
            host_ws,
            "host_state",
            predicate=lambda m: m.get("phase") == "QUESTION_RESULT",
            timeout=5.0,
        )
        assert sum(h_res0["counts"]) == 50, f"Bar chart toplamı 50 olmalı, gelen: {h_res0['counts']}"
        assert h_res0["question"]["correct_index"] == q0_correct

        p0_res, p1_res, p2_res = await asyncio.gather(
            wait_for_type(player_sockets[0], "player_state", predicate=lambda m: m.get("phase") == "QUESTION_RESULT"),
            wait_for_type(player_sockets[1], "player_state", predicate=lambda m: m.get("phase") == "QUESTION_RESULT"),
            wait_for_type(player_sockets[2], "player_state", predicate=lambda m: m.get("phase") == "QUESTION_RESULT"),
        )
        # Diğer 47 oyuncunun kuyruklarını boşalt
        await asyncio.gather(
            *(
                wait_for_type(ws, "player_state", predicate=lambda m: m.get("phase") == "QUESTION_RESULT")
                for ws in player_sockets[3:]
            )
        )

        pts0 = p0_res["last_result"]["points_earned"]
        pts1 = p1_res["last_result"]["points_earned"]
        pts2 = p2_res["last_result"]["points_earned"]
        assert 500 <= pts1 < pts0 <= 1000, f"Hıza bağlı puan hatası: p0={pts0}, p1={pts1}"
        assert pts2 == 0 and p2_res["last_result"]["is_correct"] is False
        assert p0_res["last_result"]["total_score"] == pts0
        print(f"[PASS] 4. Puanlama, cevap kilidi ve otomatik geçiş doğrulandı (hızlı={pts0}, yavaş={pts1}, yanlış={pts2}).")

        # 5. Oturum kurtarma (resume) testi
        p0_id = player_infos[0]["player_id"]
        await player_sockets[0].close()
        await wait_for_type(
            host_ws,
            "host_stats",
            predicate=lambda m: m.get("players_connected") == 49,
            timeout=5.0,
        )

        new_ws0 = await websockets.connect(f"{base_ws}/ws/play", ping_interval=None)
        player_sockets[0] = new_ws0
        await new_ws0.send(json.dumps({"type": "resume", "player_id": p0_id, "nickname": "Ayşe"}))
        resumed = await wait_for_type(new_ws0, "joined")
        assert resumed["restored"] is True
        assert resumed["player_id"] == p0_id
        resumed_state = await wait_for_type(new_ws0, "player_state")
        assert resumed_state["me"]["score"] == pts0
        await wait_for_type(
            host_ws,
            "host_stats",
            predicate=lambda m: m.get("players_connected") == 50,
            timeout=5.0,
        )
        print("[PASS] 5. Oturum koruma (resume) ve puan devamlılığı doğrulandı.")

        # 6. Liderlik tablosu testi
        await host_ws.send(json.dumps({"type": "show_leaderboard"}))
        h_lb = await wait_for_type(host_ws, "host_state", predicate=lambda m: m.get("phase") == "LEADERBOARD")
        assert len(h_lb["leaderboard"]) == 10
        assert h_lb["leaderboard"][0]["score"] >= h_lb["leaderboard"][1]["score"]
        await asyncio.gather(
            *(wait_for_type(ws, "player_state", predicate=lambda m: m.get("phase") == "LEADERBOARD") for ws in player_sockets)
        )
        print("[PASS] 6. Liderlik tablosu (İlk 10) doğrulandı.")

        # 7. Kopmuş soket yayın dayanıklılığı + manuel bitiş + kalan sorular + podyum
        # Oyuncu 49'u aniden kapat (yeni soruya geçerken diğer 49 oyuncu kesintisiz almalı)
        dead_ws = player_sockets.pop()
        await dead_ws.close(code=1001)

        await host_ws.send(json.dumps({"type": "next_question"}))
        await wait_for_type(
            host_ws,
            "host_state",
            predicate=lambda m: m.get("phase") == "QUESTION" and m.get("question_index") == 1,
        )
        await asyncio.gather(
            *(
                wait_for_type(ws, "player_state", predicate=lambda m: m.get("phase") == "QUESTION" and m.get("question_index") == 1)
                for ws in player_sockets
            )
        )
        print("[PASS] 7. Bir oyuncu kopmuşken kalan 49 oyuncuya yayın sorunsuz ulaştı.")

        # Kalan tüm soruları hızlıca ilerlet ve final podyumunu doğrula
        for expected_idx in range(1, len(questions)):
            await host_ws.send(json.dumps({"type": "end_question"}))
            await wait_for_type(
                host_ws,
                "host_state",
                predicate=lambda m, ei=expected_idx: m.get("phase") == "QUESTION_RESULT" and m.get("question_index") == ei,
            )
            await host_ws.send(json.dumps({"type": "next_question"}))
            if expected_idx + 1 < len(questions):
                await wait_for_type(
                    host_ws,
                    "host_state",
                    predicate=lambda m, ei=expected_idx: m.get("phase") == "QUESTION" and m.get("question_index") == ei + 1,
                )
            else:
                h_fin = await wait_for_type(
                    host_ws,
                    "host_state",
                    predicate=lambda m: m.get("phase") == "FINISHED",
                )
                assert len(h_fin["podium"]) == 3
                assert len(h_fin["leaderboard"]) == 10

        print("[PASS] 8. Final podyum (İlk 3) ve tüm yarışma akışı doğrulandı.")

        # 8. Aynı oyuncularla sıfırlama testi
        await host_ws.send(json.dumps({"type": "reset_game", "clear_players": False}))
        h_reset = await wait_for_type(host_ws, "host_state", predicate=lambda m: m.get("phase") == "LOBBY")
        assert h_reset["players_total"] == 50
        assert all(p["score"] == 0 for p in h_reset["players"])
        print("[PASS] 9. Aynı oyuncularla sıfırlama ve puanların 0'lanması doğrulandı.")

        # 9. Oyuncuları temizleyerek sıfırlama testi
        await host_ws.send(json.dumps({"type": "reset_game", "clear_players": True}))
        h_cleared = await wait_for_type(
            host_ws,
            "host_state",
            predicate=lambda m: m.get("phase") == "LOBBY" and m.get("players_total") == 0,
        )
        assert h_cleared["players_total"] == 0
        print("[PASS] 10. Oyuncuları temizleyerek sıfırlama doğrulandı.")

    finally:
        await asyncio.gather(*(ws.close() for ws in player_sockets), return_exceptions=True)
        await host_ws.close()


def main() -> int:
    port = find_free_port()
    env = os.environ.copy()
    env["QUIZ_HOST_KEY"] = TEST_KEY
    env["PYTHONIOENCODING"] = "utf-8"

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "main:app",
            "--host",
            TEST_HOST,
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=str(BASE_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    try:
        # Sunucunun ayağa kalkmasını bekle
        ready = False
        for _ in range(50):
            try:
                r = httpx.get(f"http://{TEST_HOST}:{port}/api/health", timeout=1.0)
                if r.status_code == 200:
                    ready = True
                    break
            except Exception:
                time.sleep(0.15)
        if not ready:
            stderr_out = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
            raise RuntimeError(f"Test sunucusu başlatılamadı.\n{stderr_out}")

        asyncio.run(run_all_tests(port))
        print("\nTÜM TESTLER BAŞARIYLA TAMAMLANDI!")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)


if __name__ == "__main__":
    raise SystemExit(main())
