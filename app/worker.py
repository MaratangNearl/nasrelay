import logging
from ftplib import error_temp, error_perm
import httpx
from paramiko import SSHException
import os
import posixpath
import threading
import time
import uuid
from contextlib import suppress
from datetime import datetime, timezone

from .storage import create_remote, NAS, RetryableTransferError, clean_path, join

log = logging.getLogger(__name__)
RECONNECT_ERRORS = (RetryableTransferError, ConnectionError, TimeoutError, EOFError, error_temp, httpx.TransportError, SSHException)
TERMINAL = {"succeeded", "failed", "cancelled"}


def now():
    return datetime.now(timezone.utc).isoformat()


def stored_size(item):
    return item.get("stored_size", item["size"])


def public_job(job, rates=None):
    fields = ("id", "direction", "mode", "sources", "destination", "status", "created_at", "finished_at",
              "total_files", "total_bytes", "completed_files", "completed_bytes", "transferred_bytes",
              "current_file", "error", "cancel_requested", "pause_requested", "warnings",
              "profile_id", "profile_name", "protocol", "conflicts", "auto_disconnect")
    result = {k: job.get(k) for k in fields}
    total = job.get("total_bytes", 0)
    result["progress"] = min(100, round(job.get("transferred_bytes", 0) * 100 / total, 1)) if total else (100 if job["status"] == "succeeded" else 0)
    result["skipped_files"] = sum(x.get("phase") == "skipped" for x in job.get("files", []))
    if job["status"] == "succeeded":
        result["progress"] = 100
    result["failed_files"] = sum(bool(x.get("error")) for x in job.get("files", []))
    result["speed_bytes_per_second"] = rates.current(job['id']) if rates and job['status'] == 'running' else 0.0
    return result


class Interrupted(Exception):
    pass


class Paused(Interrupted):
    pass


class ConflictPending(Exception):
    pass


def control_job(store, action, job_id=None):
    with store.lock:
        jobs = [job for job in store.jobs() if job["status"] not in TERMINAL]
        if job_id:
            if len(job_id) < 8:
                raise ValueError("작업 ID는 8자 이상 입력하세요. /status에서 확인할 수 있습니다.")
            matches = [job for job in jobs if job["id"].startswith(job_id)]
            if len(matches) != 1:
                raise ValueError("진행 중인 작업을 찾을 수 없거나 ID가 모호합니다. /status를 확인하세요.")
            job = matches[0]
        else:
            eligible = jobs if action == "cancel" else [job for job in jobs if (job["status"] == "paused" or bool(job.get("pause_requested"))) == (action == "resume")]
            running = [job for job in eligible if job["status"] in ("running", "planning")]
            if action != "resume" and running:
                eligible = running
            if len(eligible) != 1:
                raise ValueError("대상 작업이 없거나 여러 개입니다. /status에서 ID를 확인해 명령 뒤에 입력하세요.")
            job = eligible[0]
        if action == "pause":
            if job["status"] == "waiting_conflicts":
                raise ValueError("중복 파일을 확인한 후 일시정지하세요.")
            if job.get("cancel_requested") or job["status"] == "paused":
                raise ValueError("이미 정지되었거나 취소 중인 작업입니다.")
            changes = {"pause_requested": True}
            if job["status"] == "queued":
                changes["status"] = "paused"
        elif action == "resume":
            if job.get("cancel_requested") or not (job["status"] == "paused" or job.get("pause_requested")):
                raise ValueError("일시정지한 작업만 재개할 수 있습니다.")
            changes = {"pause_requested": False}
            if job["status"] == "paused":
                changes["status"] = "queued"
        elif action == "cancel":
            changes = {"cancel_requested": True, "pause_requested": False}
            if job["status"] in ("paused", "queued", "waiting_conflicts"):
                changes.update(status="cancelled", finished_at=now(), current_file="")
        else:
            raise ValueError("지원하지 않는 작업 명령입니다.")
        return public_job(store.patch(job["id"], **changes), store.transfer_rates)


class TransferWorker:
    def __init__(self, store, nas_root):
        self.store = store
        self.nas = NAS(nas_root)
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self.run, name="transfer-worker", daemon=True)
        self.active = {}
        self.active_lock = threading.RLock()
        self.max_parallel = 4
        self.on_disconnect = lambda profile_id: None

    def start(self):
        for job in self.store.jobs():
            if job["status"] in ("running", "planning"):
                self.store.patch(job["id"], status="paused" if job.get("pause_requested") else "queued", current_file="재시작 후 복구 대기")
        self.thread.start()

    def shutdown(self):
        self.stop.set()
        self.wake.set()
        self.thread.join(timeout=40)

    def is_alive(self):
        with self.active_lock:
            return self.thread.is_alive() or any(item[0].is_alive() for item in self.active.values())

    def submit(self, profile, direction, mode, sources, destination, confirm_conflicts=False, auto_disconnect=False):
        normalized = sorted(set(clean_path(p) for p in sources), key=lambda p: (len(p), p))
        if not normalized or "/" in normalized:
            raise ValueError("최상위 폴더 대신 그 안의 파일 또는 폴더를 선택하세요.")
        # A folder already includes all its descendants.
        selected = []
        for path in normalized:
            if not any(path.startswith(parent + "/") for parent in selected):
                selected.append(path)
        if sum(j["status"] not in TERMINAL for j in self.store.jobs()) >= 100:
            raise ValueError("대기열이 가득 찼습니다. 작업 완료 후 다시 시도하세요.")
        job = {"id": uuid.uuid4().hex, "profile": self.store.seal(profile), "direction": direction,
               "profile_id": profile.get("id"), "profile_name": profile.get("name", "원격 서버"),
               "protocol": profile.get("protocol", "ftp"), "mode": mode, "sources": selected, "destination": clean_path(destination),
               "status": "queued", "created_at": now(), "finished_at": None, "files": [], "directories": [],
               "confirm_conflicts": confirm_conflicts, "auto_disconnect": auto_disconnect, "conflicts": [],
               "planned": False, "total_files": 0, "total_bytes": 0, "completed_files": 0,
               "completed_bytes": 0, "transferred_bytes": 0, "current_file": "", "error": "",
               "cancel_requested": False, "pause_requested": False, "warnings": [], "notified": False}
        self.store.add_job(job)
        self.wake.set()
        return public_job(job)

    def control(self, action, job_id=None):
        result = control_job(self.store, action, job_id)
        self.wake.set()
        return result

    def resolve_conflicts(self, job_id, choices):
        with self.store.lock:
            job = self.store.job(job_id)
            if job["status"] != "waiting_conflicts":
                raise ValueError("중복 파일 확인 대기 중인 작업이 아닙니다.")
            expected = {entry["source"] for entry in job["conflicts"]}
            if set(choices) != expected or any(value not in ("overwrite", "skip") for value in choices.values()):
                raise ValueError("모든 중복 파일에 대해 덮어쓰기 또는 건너뛰기를 선택하세요.")
            for item in job["files"]:
                if item["source"] in choices:
                    item["conflict_choice"] = choices[item["source"]]
            self.store.patch(job_id, files=job["files"], conflicts=[], status="queued")
        self.wake.set()
        return {"ok": True}

    def find_conflicts(self, job, destination):
        conflicts = []
        parents = {"/": True}

        def parent_exists(path):
            if path not in parents:
                parents[path] = parent_exists(posixpath.dirname(path)) and destination.exists(path) and destination.stat(path)["is_dir"]
            return parents[path]

        for index, item in enumerate(job["files"]):
            self.checkpoint(job["id"])
            if item["phase"] not in ("pending", "staged") or item.get("conflict_choice") or item.get("error"):
                continue
            if not parent_exists(posixpath.dirname(item["target"])):
                continue
            if item["phase"] == "staged":
                temp = join(posixpath.dirname(item["target"]), f".ftn-{job['id']}-{index}.part")
                if not destination.exists(temp):
                    continue
                if isinstance(destination, NAS) and destination.exists(item["target"]) and os.path.samefile(destination.local(temp), destination.local(item["target"])):
                    continue
            if destination.exists(item["target"]):
                info = destination.stat(item["target"])
                if not info["is_dir"]:
                    conflicts.append({"source": item["source"], "target": item["target"],
                                      "size": item["size"], "target_size": info["size"]})
        if conflicts:
            with self.store.lock:
                self.checkpoint(job["id"])
                self.store.patch(job["id"], status="waiting_conflicts", conflicts=conflicts, conflicts_notified=False, current_file="")
            return True
        return False

    def checkpoint(self, job_id):
        job = self.store.job(job_id)
        if self.stop.is_set() or job["cancel_requested"]:
            raise Interrupted()
        if job.get("pause_requested"):
            raise Paused()

    def resources(self, job):
        profile = self.store.unseal(job["profile"])
        server = (profile.get("protocol", "ftp"), profile["host"], profile.get("port", 21),
                  profile["username"], profile.get("base_path", "/"))
        nas_paths = job["sources"] if job["direction"] == "upload" else [
            join(job["destination"], posixpath.basename(path)) for path in job["sources"]]
        return server, nas_paths

    @staticmethod
    def overlap(left, right):
        return any(a == b or a.startswith(b.rstrip("/") + "/") or b.startswith(a.rstrip("/") + "/")
                   for a in left for b in right)

    def run_job(self, job):
        try:
            self.execute(job)
        finally:
            self.wake.set()

    def run(self):
        next_cleanup = 0
        while True:
            if time.monotonic() >= next_cleanup:
                try:
                    self.store.expire_history()
                except Exception:
                    log.exception("History expiration failed")
                next_cleanup = time.monotonic() + 60
            with self.active_lock:
                self.active = {key: item for key, item in self.active.items() if item[0].is_alive()}
                if self.stop.is_set() and not self.active:
                    return
            if not self.stop.is_set():
                try:
                    for job in reversed(self.store.jobs()):
                        with self.active_lock:
                            if len(self.active) >= self.max_parallel:
                                break
                            if job["status"] != "queued" or job["id"] in self.active:
                                continue
                            server, paths = self.resources(job)
                            if any(server == item[1] or self.overlap(paths, item[2]) for item in self.active.values()):
                                continue
                            thread = threading.Thread(target=self.run_job, args=(job,), name=f"transfer-{job['id'][:8]}", daemon=True)
                            self.active[job["id"]] = (thread, server, paths)
                            thread.start()
                except Exception:
                    log.exception("Worker iteration failed")
            self.wake.wait(0.2)
            self.wake.clear()

    def plan(self, job, source):
        files, directories = [], []
        seen = set()

        def walk(path, target, depth=0, info=None):
            self.checkpoint(job["id"])
            if depth > 64 or len(seen) >= 100000:
                raise ValueError("폴더 깊이 또는 파일 수 제한을 초과했습니다.")
            if path in seen:
                raise ValueError("중복 또는 순환 경로입니다.")
            seen.add(path)
            if info is None:
                info = source.stat(path)
            if info["is_dir"]:
                directories.append({"source": path, "target": target})
                for entry in source.list(path):
                    walk(entry["path"], join(target, entry["name"]), depth + 1, entry)
            else:
                files.append({"source": path, "target": target, "size": info["size"],
                              "modified": info.get("modified", ""), "phase": "pending", "error": ""})

        for path in job["sources"]:
            walk(path, join(job["destination"], posixpath.basename(path)))
        return self.store.patch(job["id"], files=files, directories=directories, planned=True,
                                total_files=len(files), total_bytes=sum(f["size"] for f in files))

    @staticmethod
    def unchanged(info, item):
        if info["is_dir"] or info["size"] != item["size"] or (item["modified"] and info.get("modified") != item["modified"]):
            raise ValueError("전송 도중 원본이 변경되었습니다. 원본을 보존합니다.")

    def execute(self, job):
        remote = None
        job_id = job["id"]
        tracking = False
        try:
            with self.store.lock:
                job = self.store.job(job_id)
                if job["status"] != "queued":
                    return
                self.checkpoint(job_id)
                self.store.patch(job_id, status="planning" if not job["planned"] else "running")
            profile = self.store.unseal(job["profile"])
            reconnect = profile.get("auto_reconnect", True)
            remote = create_remote(profile)
            source, destination = (remote, self.nas) if job["direction"] == "download" else (self.nas, remote)
            if not job["planned"]:
                retry_planning = reconnect and job["direction"] == "download" and job.get("protocol") == "webdav"
                planning_attempts = 3 if retry_planning else 1
                for attempt in range(planning_attempts):
                    try:
                        if attempt:
                            self.stop.wait(0.5 * attempt)
                            self.checkpoint(job_id)
                            source = remote = create_remote(profile)
                        job = self.plan(job, source)
                        break
                    except RECONNECT_ERRORS:
                        self.checkpoint(job_id)
                        if attempt == planning_attempts - 1:
                            raise
                        with suppress(Exception):
                            remote.close()
                        self.store.patch(job_id, current_file="원본 목록 조회 · 서버 재연결 중")
            if job.get("confirm_conflicts") and self.find_conflicts(job, destination):
                return
            self.store.patch(job_id, status="running")
            self.store.transfer_rates.start(job_id)
            tracking = True
            for directory in job["directories"]:
                self.checkpoint(job_id)
                destination.mkdir(directory["target"])
            for index, item in enumerate(job["files"]):
                self.checkpoint(job_id)
                if item["phase"] in ("done", "skipped") or item.get("error"):
                    continue
                if item.get("conflict_choice") == "skip":
                    if item["phase"] == "staged":
                        temp = join(posixpath.dirname(item["target"]), f".ftn-{job_id}-{index}.part")
                        destination.remove(temp)
                    item["phase"] = "skipped"
                    self.store.patch(job_id, files=job["files"], transferred_bytes=sum(stored_size(f) for f in job["files"] if f["phase"] in ("done", "copied", "staged")))
                    continue
                self.store.patch(job_id, current_file=item["source"])
                try:
                    for attempt in range(3 if reconnect else 1):
                        try:
                            if attempt:
                                self.checkpoint(job_id)
                                self.stop.wait(0.5 * attempt)
                                self.checkpoint(job_id)
                                remote = create_remote(profile)
                                source, destination = (remote, self.nas) if job["direction"] == "download" else (self.nas, remote)
                            self.store.patch(job_id, current_file=item["source"])
                            self.transfer(job, index, source, destination, remote, preserve_partial=reconnect and attempt < 2)
                            break
                        except RECONNECT_ERRORS:
                            self.checkpoint(job_id)
                            if not reconnect or attempt == 2:
                                raise
                            with suppress(Exception):
                                remote.close()
                            self.store.patch(job_id, current_file=f"{item['source']} · 서버 재연결 중")
                except ConflictPending:
                    if self.find_conflicts(job, destination):
                        return
                    self.store.patch(job_id, status="queued", current_file="")
                    return
                except Interrupted:
                    if item.pop("resume_partial", False):
                        with suppress(Exception):
                            destination.remove(join(posixpath.dirname(item["target"]), f".ftn-{job_id}-{index}.part"))
                    raise
                except Exception as exc:
                    if item["phase"] == "pending":
                        with suppress(Exception):
                            destination.remove(join(posixpath.dirname(item["target"]), f".ftn-{job_id}-{index}.part"))
                    item.pop("resume_partial", None)
                    item["error"] = str(exc)[:600]
                    self.store.patch(job_id, files=job["files"])
                    if not reconnect and isinstance(exc, RECONNECT_ERRORS):
                        raise
                    # A data connection error may invalidate the control connection.
                    with suppress(Exception):
                        remote.close()
                    remote = create_remote(self.store.unseal(job["profile"]))
                    source, destination = (remote, self.nas) if job["direction"] == "download" else (self.nas, remote)
            errors = [f"{f['source']}: {f['error']}" for f in job["files"] if f.get("error")]
            warnings = [
                f"{f['source']}: WebDAV 원본 크기 {f['size']:,}바이트와 다운로드 크기 "
                f"{f['stored_size']:,}바이트가 다릅니다. HTTP 응답과 NAS 저장 크기를 확인해 복사했습니다."
                for f in job["files"] if f["phase"] == "done" and "stored_size" in f
            ]
            if any(f["phase"] == "skipped" for f in job["files"]):
                warnings.append("중복 파일을 건너뛰었습니다.")
            if job["mode"] == "move" and not errors:
                for directory in reversed(job["directories"]):
                    self.checkpoint(job_id)
                    try:
                        source.rmdir(directory["source"])
                    except FileNotFoundError:
                        pass
                    except Exception:
                        warnings.append(f"원본 폴더를 보존했습니다: {directory['source']}")
            with self.store.lock:
                self.checkpoint(job_id)
                auto_disconnect = self.store.job(job_id).get("auto_disconnect")
                self.store.patch(job_id, status="failed" if errors else "succeeded", error="\n".join(errors)[:4000],
                                 warnings=warnings, finished_at=now(), current_file="")
            if not errors and auto_disconnect:
                self.on_disconnect(job.get("profile_id"))
        except Paused:
            with self.store.lock:
                latest = self.store.job(job_id)
                if latest["cancel_requested"]:
                    self.store.patch(job_id, status="cancelled", finished_at=now(), current_file="")
                else:
                    retained = sum(stored_size(item) for item in latest["files"] if item["phase"] in ("done", "copied", "staged"))
                    self.store.patch(job_id, status="paused" if latest.get("pause_requested") else "queued", transferred_bytes=retained)
        except Interrupted:
            if self.stop.is_set():
                self.store.patch(job_id, status="paused" if self.store.job(job_id).get("pause_requested") else "queued", current_file="재시작 후 복구 대기")
            else:
                self.store.patch(job_id, status="cancelled", finished_at=now(), current_file="")
        except Exception as exc:
            self.store.patch(job_id, status="failed", error=str(exc)[:4000], finished_at=now(), current_file="")
        finally:
            if tracking:
                self.store.transfer_rates.stop(job_id)
            if remote:
                remote.close()

    def transfer(self, job, index, source, destination, remote, preserve_partial=False):
        item = job["files"][index]
        job_id = job["id"]
        temp = join(posixpath.dirname(item["target"]), f".ftn-{job_id}-{index}.part")
        direction = job["direction"]

        def save():
            done = [f for f in job["files"] if f["phase"] == "done"]
            return self.store.patch(job_id, files=job["files"], completed_files=len(done),
                                    completed_bytes=sum(stored_size(f) for f in done),
                                    total_bytes=sum(stored_size(f) for f in job["files"]))

        if item["phase"] == "pending":
            self.unchanged(source.stat(item["source"]), item)
            destination.mkdir(posixpath.dirname(item["target"]))
            if destination.exists(item["target"]) and (item.get("conflict_choice") != "overwrite" or destination.stat(item["target"])["is_dir"]):
                if job.get("confirm_conflicts") and not destination.stat(item["target"])["is_dir"]:
                    raise ConflictPending()
                raise FileExistsError(f"대상 파일이 이미 있습니다: {item['target']}")
            base = sum(stored_size(f) for f in job["files"] if f["phase"] in ("done", "copied", "staged"))
            offset = 0
            if item.pop("resume_partial", False) and destination.exists(temp):
                size = destination.stat(temp)["size"]
                if 0 < size < item["size"]:
                    offset = size
            transferred, last = offset, 0.0
            self.store.patch(job_id, transferred_bytes=base + offset)

            def progress(data):
                nonlocal transferred, last
                self.checkpoint(job_id)
                transferred += len(data)
                self.store.transfer_rates.record(job_id, len(data))
                if time.monotonic() - last > 0.5:
                    self.store.patch(job_id, transferred_bytes=base + transferred)
                    last = time.monotonic()

            try:
                content_length = None
                if direction == "download":
                    if offset:
                        fd = os.open(self.nas.local(temp), os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
                    else:
                        fd, item['destination_mode'] = self.nas.create_download_temp(temp)
                    with os.fdopen(fd, "wb") as output:
                        def receive(data):
                            output.write(data)
                            progress(data)
                        if offset and job.get("protocol") == "webdav":
                            def reset():
                                nonlocal transferred
                                output.seek(0)
                                output.truncate()
                                transferred = 0
                                self.store.patch(job_id, transferred_bytes=base)
                            content_length = remote.download(item["source"], receive, offset=offset, reset=reset)
                        elif offset:
                            content_length = remote.download(item["source"], receive, offset=offset)
                        else:
                            content_length = remote.download(item["source"], receive)
                        output.flush()
                        os.fsync(output.fileno())
                else:
                    with self.nas.local(item["source"]).open("rb") as input_file:
                        if offset:
                            input_file.seek(offset)
                            remote.upload(temp, input_file, progress, offset=offset)
                        else:
                            remote.upload(temp, input_file, progress)
                saved_bytes = destination.stat(temp)["size"]
                mismatch = saved_bytes != item["size"] or transferred != item["size"]
                if mismatch and not (direction == "download" and job.get("protocol") == "webdav"
                                     and job["mode"] == "copy" and content_length == transferred == saved_bytes):
                    raise ValueError(f"전송 크기가 원본과 다릅니다. 원본을 보존합니다. "
                                     f"(예상 {item['size']:,} / 전송 {transferred:,} / 저장 {saved_bytes:,}바이트)")
                self.unchanged(source.stat(item["source"]), item)
                if mismatch:
                    item["stored_size"] = saved_bytes
                item["phase"] = "staged"
                save()  # Durable before publication; recovery can identify a completed rename.
                self.store.patch(job_id, transferred_bytes=base + transferred)
            except BaseException as exc:
                if preserve_partial and isinstance(exc, RECONNECT_ERRORS) and (direction == "download" or job.get("protocol") in ("ftp", "sftp")):
                    item["resume_partial"] = True
                else:
                    with suppress(Exception):
                        destination.remove(temp)
                if offset and isinstance(exc, error_perm):
                    raise RetryableTransferError("서버가 부분 전송을 지원하지 않아 현재 파일을 다시 전송합니다.") from exc
                raise

        target_size = stored_size(item) if job["mode"] == "copy" else item["size"]
        if item["phase"] == "staged":
            self.checkpoint(job_id)
            if destination.exists(temp):
                if destination.stat(temp)["size"] != target_size:
                    raise ValueError("임시 파일 크기 검증 실패")
                if direction == "download":
                    local_temp, target = self.nas.local(temp), self.nas.local(item["target"])
                    published = target.exists()
                    overwrite = item.get("conflict_choice") == "overwrite"
                    if published and not overwrite:
                        if not os.path.samefile(local_temp, target):
                            if job.get("confirm_conflicts") and not target.is_dir():
                                raise ConflictPending()
                            raise FileExistsError(f"대상 파일이 이미 있습니다: {item['target']}")
                    self.nas.finish_download_permissions(temp, item.get('destination_mode'))
                    if overwrite:
                        os.replace(local_temp, target)
                    else:
                        if not published:
                            os.link(local_temp, target)
                        local_temp.unlink()
                    fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                else:
                    if item.get("conflict_choice") == "overwrite":
                        if destination.exists(item["target"]) and destination.stat(item["target"])["is_dir"]:
                            raise FileExistsError(f"대상 경로가 폴더입니다: {item['target']}")
                        remote.rename(temp, item["target"], overwrite=True)
                    else:
                        if destination.exists(item["target"]):
                            if job.get("confirm_conflicts") and not destination.stat(item["target"])["is_dir"]:
                                raise ConflictPending()
                            raise FileExistsError(f"대상 파일이 이미 있습니다: {item['target']}")
                        remote.rename(temp, item["target"])
            if destination.stat(item["target"])["size"] != target_size:
                raise ValueError("최종 파일 크기 검증 실패")
            item["phase"] = "copied"
            save()

        if item["phase"] == "copied":
            self.checkpoint(job_id)
            if destination.stat(item["target"])["size"] != target_size:
                raise ValueError("원본 삭제 전 대상 파일 검증 실패")
            if job["mode"] == "move":
                try:
                    info = source.stat(item["source"])
                except FileNotFoundError:
                    pass  # Recovery after a successful delete, before persisting done.
                else:
                    self.unchanged(info, item)
                    source.remove(item["source"])
            item["phase"] = "done"
            result = save()
            self.store.patch(job_id, transferred_bytes=max(result["transferred_bytes"], result["completed_bytes"]))
