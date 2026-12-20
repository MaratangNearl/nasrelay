import logging
import threading
import httpx

from .worker import TERMINAL, control_job, public_job

log = logging.getLogger(__name__)


def size(value):
    number = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if number < 1024 or unit == "TiB":
            return f"{number:,.1f} {unit}"
        number /= 1024


class TelegramBot:
    def __init__(self, store, worker=None):
        self.store = store
        self.worker = worker
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, name="telegram-poller", daemon=True)
        self.notifier = threading.Thread(target=self.outbox, name="telegram-notifier", daemon=True)

    def config(self):
        value = self.store.get("telegram")
        return self.store.unseal(value) if value else {"token": "", "chat_id": "", "enabled": False}

    @staticmethod
    def call(config, method, payload, timeout=15):
        # Never log httpx exceptions: their URLs contain the bot token.
        try:
            with httpx.Client(timeout=timeout) as client:
                response = client.post(f"https://api.telegram.org/bot{config['token']}/{method}", json=payload)
                data = response.json()
            if response.status_code != 200 or not data.get("ok"):
                raise ValueError("텔레그램 요청 실패: 봇 토큰, Chat ID와 봇 대화 시작 여부를 확인하세요.")
            return data["result"]
        except (httpx.HTTPError, ValueError, KeyError):
            raise ValueError("텔레그램 연결 실패: 토큰, Chat ID, 네트워크를 확인하세요.") from None

    def send(self, config, message):
        self.call(config, "sendMessage", {"chat_id": config["chat_id"], "text": message[:4000]})

    def notify(self, job):
        config = self.config()
        if not config["enabled"]:
            return
        labels = {"succeeded": "✅ 전송 성공", "failed": "❌ 전송 실패", "cancelled": "⏹ 전송 취소"}
        if job["status"] == "succeeded" and job.get("warnings"):
            labels["succeeded"] = "⚠️ 전송 완료 (경고 있음)"
        message = (f"{labels[job['status']]}\n"
                   f"{job.get('profile_name') or '원격 서버'} · {job.get('protocol', 'ftp').upper()} · {'서버 → NAS' if job['direction'] == 'download' else 'NAS → 서버'} · "
                   f"{'이동' if job['mode'] == 'move' else '복사'}\n"
                   f"완료 파일: {job['completed_files']:,} / {job['total_files']:,}개\n"
                   f"완료 용량: {size(job['completed_bytes'])} / {size(job['total_bytes'])}\n"
                   f"작업: {job['id'][:8]}")
        if job.get("error"):
            message += "\n오류: " + job["error"][:1200]
        if job.get("warnings"):
            message += "\n경고: " + "\n".join(job["warnings"])[:1000]
        self.send(config, message)

    def status(self):
        jobs = [j for j in reversed(self.store.jobs()) if j["status"] in ("running", "planning", "queued", "paused", "waiting_conflicts")]
        if not jobs:
            return "진행중인 작업 없음"
        lines = []
        for job in jobs[:10]:
            speed = public_job(job, self.store.transfer_rates)['speed_bytes_per_second']
            progress = min(100, job["transferred_bytes"] * 100 / job["total_bytes"]) if job["total_bytes"] else 0
            label = "⚠️ 중복 확인 대기" if job["status"] == "waiting_conflicts" else "⏸ 일시정지" if job["status"] == "paused" else "⏳ 일시정지 요청 중" if job.get("pause_requested") else "⏳ 대기" if job["status"] == "queued" else "🔄 전송 중"
            lines.append(f"{label} · {job['id'][:8]}\n"
                         f"{job.get('profile_name') or '원격 서버'} · {job.get('protocol', 'ftp').upper()} · {'서버 → NAS' if job['direction'] == 'download' else 'NAS → 서버'} · {progress:.1f}%\n"
                         f"{job['completed_files']:,}/{job['total_files']:,}개 · "
                         f"{size(job['transferred_bytes'])}/{size(job['total_bytes'])}\n"
                         f"현재 속도: {size(speed)}/s\n{job['current_file']}")
        return "\n\n".join(lines)

    def matching_job(self, prefix, statuses):
        jobs = [j for j in self.store.jobs() if j["status"] in statuses and j["id"].startswith(prefix)]
        if len(prefix) < 8 or len(jobs) != 1:
            raise ValueError("작업 ID 8자 이상을 정확히 입력하세요.")
        return jobs[0]

    def conflict_message(self, job, page=1):
        conflicts = job["conflicts"]
        start = (page - 1) * 10
        if page < 1 or start >= len(conflicts):
            raise ValueError("페이지 범위를 확인하세요.")
        lines = [f"중복 파일 {len(conflicts)}개 · 작업 {job['id'][:8]}",
                 f"/conflicts {job['id'][:8]} [페이지] · /resolve {job['id'][:8]} all 또는 none 또는 덮어쓸 파일 번호 (쉼표 구분)"]
        for index, item in enumerate(conflicts[start:start + 10], start + 1):
            lines.append(f"{index}. {item['source'][:120]} → {item['target'][:120]}")
        return "\n".join(lines)

    def handle_message(self, config, message):
        if (str(message.get("chat", {}).get("id")) != str(config["chat_id"])
                or message.get("chat", {}).get("type") != "private"):
            return
        parts = message.get("text", "").split()
        if not parts:
            return
        command = parts[0].split("@")[0]
        if command == "/status":
            reply = self.status()
        elif command in ("/history", "/deletehistory", "/conflicts", "/resolve", "/disconnectafter"):
            try:
                if command == "/history":
                    jobs = [j for j in self.store.jobs() if j["status"] in TERMINAL]
                    reply = f"기록 {len(jobs)}개 · 완료 파일 {sum(j['completed_files'] for j in jobs)}개 · {size(sum(j['completed_bytes'] for j in jobs))}"
                    for j in jobs[:20]:
                        reply += f"\n{j['id'][:8]} · {j['status']} · {j['completed_files']}개 · {size(j['completed_bytes'])}"
                elif command == "/deletehistory":
                    if len(parts) < 2:
                        raise ValueError("/deletehistory all 또는 작업 ID 목록을 입력하세요.")
                    ids = None if parts[1:] == ["all"] else [self.matching_job(p, TERMINAL)["id"] for p in parts[1:]]
                    reply = f"전송 기록 {self.store.delete_history(ids)}개를 삭제했습니다."
                elif command == "/conflicts":
                    job = self.matching_job(parts[1], {"waiting_conflicts"})
                    reply = self.conflict_message(job, int(parts[2]) if len(parts) > 2 else 1)
                elif command == "/resolve":
                    job = self.matching_job(parts[1], {"waiting_conflicts"})
                    conflicts = job["conflicts"]
                    selected = set(range(1, len(conflicts) + 1)) if parts[2] == "all" else set() if parts[2] == "none" else {int(n) for n in parts[2].split(",")}
                    if not selected <= set(range(1, len(conflicts) + 1)):
                        raise ValueError("파일 번호를 확인하세요.")
                    self.worker.resolve_conflicts(job["id"], {item["source"]: "overwrite" if i in selected else "skip" for i, item in enumerate(conflicts, 1)})
                    reply = "중복 파일 선택을 확인했습니다. 전송을 재개합니다."
                else:
                    if parts[2] not in ("on", "off"):
                        raise ValueError("/disconnectafter [작업ID] on 또는 off")
                    with self.store.lock:
                        job = self.matching_job(parts[1], {"queued", "planning", "running", "paused", "waiting_conflicts"})
                        self.store.patch(job["id"], auto_disconnect=parts[2] == "on")
                    reply = "전송 완료 후 자동 연결 해제 설정을 변경했습니다."
            except (ValueError, IndexError, KeyError) as exc:
                reply = str(exc) if isinstance(exc, ValueError) else "명령 형식을 확인하세요. /help"
        elif command in ("/pause", "/resume", "/cancel"):
            try:
                if len(parts) > 2:
                    raise ValueError("명령 뒤에는 작업 ID 하나만 입력하세요.")
                action, job_id = command[1:], parts[1] if len(parts) == 2 else None
                job = self.worker.control(action, job_id) if self.worker else control_job(self.store, action, job_id)
                labels = {"pause": "⏸ 일시정지 요청을 접수했습니다.", "resume": "▶️ 전송 재개를 요청했습니다.", "cancel": "⏹ 취소 요청을 접수했습니다."}
                reply = f"{labels[action]}\n작업: {job['id'][:8]}"
                if action == "pause":
                    reply += "\n완료 파일은 보존되며, 재개하면 미완료 파일을 처음부터 다시 전송합니다."
            except ValueError as exc:
                reply = str(exc)
        elif command in ("/start", "/help"):
            reply = ("nasrelay에 연결되었습니다.\n/status — 진행률·현재 전송속도·작업 ID\n"
                     "/pause [작업ID] — 일시정지\n/resume [작업ID] — 재개\n/cancel [작업ID] — 취소\n"
                     "/history — 전송 기록 및 합계\n/deletehistory [ID 목록 또는 all] — 기록 삭제\n/conflicts [ID] [페이지] — 중복 파일 목록\n/resolve [ID] [all/none/번호,번호] — 덮어쓸 파일 선택\n/disconnectafter [ID] [on/off] — 완료 후 연결 해제\n작업이 여러 개면 /status에서 확인한 ID 8자 이상을 입력하세요.\n전송 완료·실패·취소 시 알림을 보냅니다.")
        else:
            return
        self.send(config, reply)

    def run(self):
        while not self.stop.is_set():
            config = self.config()
            if not config["enabled"]:
                self.stop.wait(2)
                continue
            try:
                offset = self.store.get("telegram_offset", 0)
                updates = self.call(config, "getUpdates", {"offset": offset, "timeout": 20,
                                                          "allowed_updates": ["message"]}, timeout=25)
                if self.config() != config:
                    continue
                for update in updates:
                    self.handle_message(config, update.get("message", {}))
                    self.store.set("telegram_offset", update["update_id"] + 1)
            except Exception:
                log.warning("Telegram polling failed; retrying in 5 seconds")
                self.stop.wait(5)

    def outbox(self):
        # Telegram latency cannot block the transfer worker.
        while not self.stop.is_set():
            waiting = next((j for j in self.store.jobs() if j["status"] == "waiting_conflicts" and not j.get("conflicts_notified")), None)
            if waiting and self.config()["enabled"]:
                try:
                    self.send(self.config(), self.conflict_message(waiting))
                    with self.store.lock:
                        latest = self.store.job(waiting["id"])
                        if latest["status"] == "waiting_conflicts" and latest["conflicts"] == waiting["conflicts"]:
                            self.store.patch(waiting["id"], conflicts_notified=True)
                except KeyError:
                    pass
                except Exception:
                    self.stop.wait(5)
            job = next((j for j in reversed(self.store.jobs())
                        if j["status"] in ("succeeded", "failed", "cancelled") and not j.get("notified")), None)
            if not job:
                self.stop.wait(2)
                continue
            try:
                self.notify(job)
                with self.store.lock:
                    latest = self.store.job(job["id"])
                    if latest["status"] == job["status"] and latest["finished_at"] == job["finished_at"]:
                        self.store.patch(job["id"], notified=True)
            except KeyError:
                continue
            except Exception:
                log.warning("Telegram notification failed; will retry in 10 seconds")
                self.stop.wait(10)

    def start(self):
        self.thread.start()
        self.notifier.start()

    def shutdown(self):
        self.stop.set()
        self.thread.join(timeout=30)
        self.notifier.join(timeout=20)
