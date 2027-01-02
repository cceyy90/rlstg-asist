"""PR #55 — MANUEL final güvenilirlik ve kurtarma zinciri.

Gerçek bileşenlerle (ProductionScheduler, TaskPayloadStore, DeliveryLedger,
SessionManifestStore, ControlledPipeline, vds_bot) doğrulanır; yalnızca
Telegram HTTP yüzeyi taklit edilir.

F1 — Lease deneme sınırı tükenen MANUEL görevi oturumu ``*_CALISIYOR``'da
     bırakmamalı: oturum ``HATA_KURTARILABILIR``'e alınır, kullanıcıya tek
     bildirim + güvenli devam düğmesi gider, iptal çalışır.
N4  — Kurtarma düğmesi: doğru oturumda çalışır, çift basış ikinci görev
      üretmez, onaylı artifact'ler korunur.
N6  — Sınırlı bildirim retry'ı: yalnız geçici hata sınıfları, en fazla 3
      deneme, kalıcı hatada tekrar yok, aynı bildirim iki kez gitmez.
N5  — Scheduler tarama verimliliği: bildirim taraması tüm payload'ları ve
      görev başına tam kuyruk okuması yapmaz; mutate değişim denetimi tüm
      durumu derin kopyalamaz. Kuyruk sırası/önceliği değişmez.
C-2 — Hikâye/Threads/kapak düzeltme kuyruktayken eski onay aşamayı atlayamaz
      (script marker korumasının aynı durum makinesindeki diğer aşamalar).
C-6 — ``active_session`` gerçek store davranışıyla fail-closed doğrulanır.
C-8 — Eski token'sız resume düğmesinin yanlış aşamadaki etkisi pinlenir.

AUTO üretim davranışı bu PR'de değişmez.
"""
import json
import os
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")
os.environ.setdefault("TELEGRAM_CHAT_ID", "42")
os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")

from core.controlled_pipeline import ControlledPipeline  # noqa: E402
from core.production_scheduler import ProductionScheduler  # noqa: E402
from core.session_manifest import SessionError, SessionManifestStore  # noqa: E402
from telegram import vds_bot  # noqa: E402
from telegram.delivery_ledger import DeliveryLedger, TaskPayloadStore  # noqa: E402

CHAT_ID = 42


class Ortam:
    def __init__(self, kok, scheduler, payloads, store):
        self.kok = kok
        self.scheduler = scheduler
        self.payloads = payloads
        self.store = store
        self.clock = {"now": 1000.0}
        self.api_calls = []      # (method, params)
        self.sent = []           # vds_bot.send üzerinden gidenler
        self.api_outcomes = []   # Exception | int(status) | dict(result)
        self.loglar = []
        self._message_seq = 9000

    # Telegram yüzeyi -----------------------------------------------------
    def _next_id(self):
        self._message_seq += 1
        return self._message_seq

    def api(self, method, params=None, timeout=60):
        self.api_calls.append((method, dict(params or {})))
        if self.api_outcomes:
            outcome = self.api_outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            if type(outcome) is int:
                err = RuntimeError(f"{method}: Telegram HTTP {outcome}")
                err.status_code = outcome
                raise err
            return outcome
        return {"message_id": self._next_id()}

    def send(self, chat, text, **extra):
        self.sent.append({"chat": chat, "text": str(text), "extra": extra})
        return {"message_id": self._next_id()}

    def bas(self, data, *, message_id, chat=CHAT_ID):
        vds_bot._controlled_callback({
            "id": f"cb-{uuid.uuid4().hex[:8]}", "from": {"id": chat},
            "data": data,
            "message": {"message_id": message_id, "chat": {"id": chat, "type": "private"}},
        })

    def son_cevap(self):
        for method, params in reversed(self.api_calls):
            if method == "answerCallbackQuery":
                return str((params or {}).get("text") or "")
        return ""

    def tum_bildirimler(self):
        """send() ve api() üzerinden kullanıcıya giden bildirim metinleri."""
        texts = [s["text"] for s in self.sent]
        texts += [
            str(p.get("text") or "")
            for m, p in self.api_calls if m == "sendMessage"
        ]
        return texts

    # Oturum / görev kurucuları ------------------------------------------
    def oturum(self, *, chat=CHAT_ID, status=None, controlled=True):
        source = self.kok / f"source-{chat}-{uuid.uuid4().hex[:6]}.mp4"
        source.write_bytes(b"source-video")
        manifest = self.store.create_session(
            chat, source_path=source,
            metadata={"controlled_pipeline": controlled} if controlled else {},
            reserve_bytes=0,
        )
        sid = manifest["session_id"]
        if status and status != manifest["status"]:
            manifest = self.store._write_update(
                sid, manifest["revision"],
                lambda current: current.update(status=status),
            )
        return sid

    def manuel_payload(self, sid, *, stage="B", action="script_generate",
                       chat=CHAT_ID, update_id="7001", task_id=None):
        task_id = task_id or f"tg_man_{chat}_{sid}_{stage}_{action}_{update_id}"
        payload = {
            "type": "text", "text": "kullanıcı girdisi", "chat_id": chat,
            "update_id": str(update_id), "tone": "dengeli", "mode": "MANUEL",
            "stage": stage, "action": action, "session_id": sid, "note": "",
        }
        if stage == "E":
            payload["delivery_task_id"] = f"controlled_{sid}_E"
        self.payloads.put(task_id, payload)
        self.scheduler.enqueue(
            task_id=task_id, session_id=sid, chat_id=chat,
            mode="MANUEL", stage=stage,
        )
        return task_id, payload

    def auto_payload(self, *, chat=CHAT_ID, update_id="7002"):
        task_id = f"tg_auto_{chat}_{update_id}"
        payload = {
            "type": "text", "text": "auto girdi", "chat_id": chat,
            "update_id": str(update_id), "tone": "dengeli",
        }
        self.payloads.put(task_id, payload)
        self.scheduler.enqueue(
            task_id=task_id, session_id=f"tg_{update_id}", chat_id=chat,
            mode="AUTO", stage="PIPELINE",
        )
        return task_id, payload

    def lease_tuket(self, task_id):
        """Lease'i 3 kez düşürerek görevi worker_lease_expired ile failed yap."""
        for _ in range(3):
            task = self.scheduler.claim_next("worker-1")
            assert task is not None and task["task_id"] == task_id, task
            self.clock["now"] += 11.0
        assert self.scheduler.claim_next("worker-1") is None  # reap -> failed
        failed = self.scheduler.get(task_id)
        assert failed["state"] == "failed"
        assert failed["last_error"] == "worker_lease_expired"
        assert failed["attempts"] == 3
        return failed

    def gorevler(self, session_id):
        return [
            t for t in self.scheduler._read_unlocked()["tasks"].values()
            if t.get("session_id") == session_id
        ]

    def aktif_gorevler(self, session_id):
        return [t for t in self.gorevler(session_id)
                if t["state"] in {"queued", "running"}]


@pytest.fixture
def ortam(monkeypatch, tmp_path):
    kok = tmp_path / "kok"
    kok.mkdir()
    queue_root = kok / "queue"
    clock_holder = {"now": 1000.0}
    scheduler = ProductionScheduler(
        root=queue_root, max_concurrent=1, auto_reserved_slots=0,
        lease_seconds=10.0, max_attempts=3, clock=lambda: clock_holder["now"],
    )
    payloads = TaskPayloadStore(queue_root)
    store = SessionManifestStore(kok / "sessions")
    o = Ortam(kok, scheduler, payloads, store)
    o.clock = clock_holder

    monkeypatch.setattr(vds_bot, "TASK_QUEUE_ROOT", queue_root)
    monkeypatch.setattr(vds_bot, "_scheduler_components",
                        lambda: (scheduler, payloads, "worker-1"))
    monkeypatch.setattr(vds_bot, "_controlled_store", lambda: store)
    monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
    monkeypatch.setattr(vds_bot, "SCHEDULER_WAKE", SimpleNamespace(set=lambda: None))
    monkeypatch.setattr(vds_bot, "log", lambda msg: o.loglar.append(str(msg)))
    monkeypatch.setattr(vds_bot, "api", o.api)
    monkeypatch.setattr(vds_bot, "send", o.send)
    monkeypatch.setattr(vds_bot, "edit", lambda *a, **k: None)
    monkeypatch.setattr(vds_bot, "_EXHAUSTED_NOTICE_RETRY_DELAYS", (0, 0), raising=False)
    return o


# --- F1: lease tükenmesinde MANUEL oturum kurtarma --------------------------

def test_f1_lease_tukenmesi_oturumu_kurtarilabilir_hata_yapar(ortam):
    sid = ortam.oturum(status="B_CALISIYOR")
    task_id, _ = ortam.manuel_payload(sid, stage="B")
    ortam.lease_tuket(task_id)

    vds_bot._notify_exhausted_tasks()

    manifest = ortam.store.read(sid)
    assert manifest["status"] == "HATA_KURTARILABILIR"
    assert manifest.get("resume_state") == "B_CALISIYOR"
    bildirimler = ortam.tum_bildirimler()
    assert len(bildirimler) == 1
    # Bildirim resume düğmesi taşımalı (send extra veya api reply_markup).
    keyboards = [str(s["extra"].get("reply_markup") or "") for s in ortam.sent]
    keyboards += [
        str(p.get("reply_markup") or "")
        for m, p in ortam.api_calls if m == "sendMessage"
    ]
    assert any(f"ctl:resume:{sid}" in kb for kb in keyboards), keyboards

    # İkinci tarama aynı bildirimi tekrar göndermez, durumu bozmaz.
    vds_bot._notify_exhausted_tasks()
    assert len(ortam.tum_bildirimler()) == 1
    assert ortam.store.read(sid)["status"] == "HATA_KURTARILABILIR"

    # Kurtarma düğmesi aynı oturumu doğru aşamadan devam ettirir.
    ortam.bas(f"ctl:resume:{sid}", message_id=555)
    assert ortam.store.read(sid)["status"] == "B_CALISIYOR"
    aktif = ortam.aktif_gorevler(sid)
    assert len(aktif) == 1 and aktif[0]["stage"] == "B"
    assert aktif[0]["task_id"] != task_id


def test_f1_baska_asamadaki_oturum_baska_gorev_hatasiyla_degismez(ortam):
    sid = ortam.oturum(status="C_CALISIYOR")
    task_id, _ = ortam.manuel_payload(sid, stage="B")
    ortam.lease_tuket(task_id)

    vds_bot._notify_exhausted_tasks()

    assert ortam.store.read(sid)["status"] == "C_CALISIYOR", \
        "B aşaması görevi C aşamasındaki oturumu kurtarılabilir duruma alamaz"


def test_f1_aktif_gorevi_olan_oturum_degistirilmez(ortam):
    sid = ortam.oturum(status="B_CALISIYOR")
    task_id, _ = ortam.manuel_payload(sid, stage="B", update_id="7101")
    ortam.lease_tuket(task_id)
    # Aynı oturum için yeni bir aktif görev var (ör. kullanıcı başka yoldan
    # devam ettirdi): tükenmiş eski görev oturumu geriye alamaz.
    ortam.manuel_payload(sid, stage="B", update_id="7102")

    vds_bot._notify_exhausted_tasks()

    assert ortam.store.read(sid)["status"] == "B_CALISIYOR"
    assert len(ortam.aktif_gorevler(sid)) == 1


def test_f1_iptal_ve_teslim_olmus_oturum_yeniden_canlandirilmaz(ortam):
    sid_iptal = ortam.oturum(status="IPTAL")
    task_iptal, _ = ortam.manuel_payload(sid_iptal, stage="B", update_id="7201")
    ortam.lease_tuket(task_iptal)
    vds_bot._notify_exhausted_tasks()
    assert ortam.store.read(sid_iptal)["status"] == "IPTAL"

    sid_teslim = ortam.oturum(chat=43, status="TESLIM_EDILDI")
    task_teslim, _ = ortam.manuel_payload(
        sid_teslim, stage="E", action="render_delivery", chat=43, update_id="7202",
    )
    ortam.lease_tuket(task_teslim)
    vds_bot._notify_exhausted_tasks()
    assert ortam.store.read(sid_teslim)["status"] == "TESLIM_EDILDI"


def test_f1_diger_sohbetin_oturumu_etkilenmez(ortam):
    sid42 = ortam.oturum(chat=42, status="B_CALISIYOR")
    sid43 = ortam.oturum(chat=43, status="B_CALISIYOR")
    task_id, _ = ortam.manuel_payload(sid42, stage="B", update_id="7301")
    ortam.lease_tuket(task_id)

    vds_bot._notify_exhausted_tasks()

    assert ortam.store.read(sid42)["status"] == "HATA_KURTARILABILIR"
    assert ortam.store.read(sid43)["status"] == "B_CALISIYOR"


def test_f1_stage_e_belirsiz_teslimatta_teslim_belirsiz_olur(ortam):
    sid = ortam.oturum(status="GONDERILIYOR")
    task_id, _ = ortam.manuel_payload(
        sid, stage="E", action="render_delivery", update_id="7401",
    )
    ledger = DeliveryLedger(ortam.kok / "queue", f"controlled_{sid}_E")
    ledger.initialize_assets({"controlled_final_video": "pending"})
    ledger.begin("controlled_final_video", 0, 1, lease_valid=lambda: True)
    ortam.lease_tuket(task_id)

    vds_bot._notify_exhausted_tasks()

    manifest = ortam.store.read(sid)
    assert manifest["status"] == "TESLIM_BELIRSIZ", \
        "sending durumunda kalan gönderim kurtarılabilir hataya düşürülemez"
    parca = ledger.summary()["assets"]["controlled_final_video"]["parts"]["0"]
    assert parca["status"] == "ambiguous"
    bildirimler = ortam.tum_bildirimler()
    assert len(bildirimler) == 1 and "belirsiz" in bildirimler[0].lower()
    keyboards = [str(s["extra"].get("reply_markup") or "") for s in ortam.sent]
    keyboards += [str(p.get("reply_markup") or "")
                  for m, p in ortam.api_calls if m == "sendMessage"]
    assert not any("ctl:resume:" in kb for kb in keyboards)


def test_f1_stage_e_kesin_rette_hata_kurtarilabilir_olur(ortam):
    sid = ortam.oturum(status="GONDERILIYOR")
    task_id, _ = ortam.manuel_payload(
        sid, stage="E", action="render_delivery", update_id="7501",
    )
    ledger = DeliveryLedger(ortam.kok / "queue", f"controlled_{sid}_E")
    ledger.initialize_assets({"controlled_final_video": "pending"})
    ledger.begin("controlled_final_video", 0, 1, lease_valid=lambda: True)
    ledger.finish("controlled_final_video", 0, "failed_definitive", http_status=413)
    ortam.lease_tuket(task_id)

    vds_bot._notify_exhausted_tasks()

    manifest = ortam.store.read(sid)
    assert manifest["status"] == "HATA_KURTARILABILIR"
    assert manifest.get("resume_state") == "E_CALISIYOR"


def test_f1_auto_tukenmesi_kontrollu_oturuma_dokunmaz(ortam):
    task_id, _ = ortam.auto_payload(update_id="7601")
    ortam.lease_tuket(task_id)

    vds_bot._notify_exhausted_tasks()

    bildirimler = ortam.tum_bildirimler()
    assert len(bildirimler) == 1
    keyboards = [str(s["extra"].get("reply_markup") or "") for s in ortam.sent]
    keyboards += [str(p.get("reply_markup") or "")
                  for m, p in ortam.api_calls if m == "sendMessage"]
    assert not any("ctl:resume:" in kb for kb in keyboards)
    assert ortam.store.active_session(CHAT_ID) is None


def test_f1_kontrollu_iptal_askida_kalan_oturumu_kapatir(ortam):
    sid = ortam.oturum(status="B_CALISIYOR")

    vds_bot._controlled_cancel(CHAT_ID)

    assert ortam.store.read(sid)["status"] == "IPTAL"
    assert any("iptal edildi" in t.lower() for t in ortam.tum_bildirimler())


def test_f1_kontrollu_iptal_aktif_gorev_varken_ertelenir(ortam):
    sid = ortam.oturum(status="B_CALISIYOR")
    ortam.manuel_payload(sid, stage="B", update_id="7701")

    vds_bot._controlled_cancel(CHAT_ID)

    assert ortam.store.read(sid)["status"] == "B_CALISIYOR"


def test_p1_1_ilk_asama_gorevi_calisirken_iptal_kaynak_videoyu_silmez(ortam):
    """P1-1: ilk Stage A görevi scheduler'da tg_<update_id> kimliğiyle,
    manifest ise UUID ile kayıtlıdır. /kontrollu_iptal çalışan ilk görevi
    sahipsiz sanıp oturumu iptal etmemeli ve kaynak videoyu silmemeli."""
    uid = "9101"
    vds_bot.PENDING[uid] = {
        "type": "video", "file_id": "dosya-1", "filename": "kaynak.mp4",
        "note": "", "chat_id": CHAT_ID, "update_id": uid,
    }
    try:
        # Gerçek seçim yolu: buton_isle MANUEL görevi tg_* ile kuyruğa alır.
        vds_bot.buton_isle({
            "id": "cb-p1-1", "from": {"id": CHAT_ID}, "data": f"manual:dengeli:{uid}",
            "message": {"message_id": 910, "chat": {"id": CHAT_ID, "type": "private"}},
        })
    finally:
        vds_bot.PENDING.pop(uid, None)
    task_id = f"tg_man_{CHAT_ID}_{uid}"
    task = ortam.scheduler.get(task_id)
    assert task["session_id"] == f"tg_{uid}", "ilk görev tg_* kimliğiyle kaydedilmeli"
    assert task["mode"] == "MANUEL" and task["state"] == "queued"

    running = ortam.scheduler.claim_next("worker-1")
    assert running["task_id"] == task_id and running["state"] == "running"

    # Worker manifesti UUID session_id ile oluşturur, A_CALISIYOR'a alır.
    source = ortam.kok / "kaynak.mp4"
    source.write_bytes(b"kaynak-video-icerigi")
    manifest = ortam.store.create_session(
        CHAT_ID, source_path=source,
        metadata={"controlled_pipeline": True}, reserve_bytes=0,
    )
    sid = manifest["session_id"]
    assert sid != task["session_id"]
    ortam.store._write_update(
        sid, manifest["revision"], lambda current: current.update(status="A_CALISIYOR"),
    )
    kaynak_yolu = ortam.store.verify_source(sid)
    assert kaynak_yolu is not None
    assert kaynak_yolu.read_bytes() == b"kaynak-video-icerigi"

    vds_bot._controlled_cancel(CHAT_ID)

    sonra = ortam.store.read(sid)
    assert sonra["status"] == "A_CALISIYOR", "çalışan ilk görev varken iptal reddedilmeli"
    assert sonra["status"] != "IPTAL"
    assert ortam.store.verify_source(sid) == kaynak_yolu
    assert kaynak_yolu.read_bytes() == b"kaynak-video-icerigi", "kaynak video korunmalı"
    assert any("iptal etmedim" in t for t in ortam.tum_bildirimler())

    # Worker normal akışına devam edebilmeli: lease hâlâ geçerli.
    tamamlanan = ortam.scheduler.complete(task_id, "worker-1", running["lease_token"])
    assert tamamlanan["state"] == "completed"



@pytest.mark.parametrize("claim_task", [False, True], ids=["queued", "running"])
def test_p1_1_ikinci_iptal_kapisi_a_kuyrukta_gorevi_ve_kaynagi_korur(ortam, claim_task):
    """P1-1 NOT-1: A_KUYRUKTA ilk kurtarma kapısını atlar; ikinci kapı
    tg_* kimlikli aktif MANUEL görevi görüp iptali reddetmelidir."""
    uid = "9102"
    vds_bot.PENDING[uid] = {
        "type": "video", "file_id": "dosya-2", "filename": "kaynak-a-kuyrukta.mp4",
        "note": "", "chat_id": CHAT_ID, "update_id": uid,
    }
    try:
        # İlk Stage A görevi gerçek buton_isle yoluyla tg_<update_id> olarak eklenir.
        vds_bot.buton_isle({
            "id": "cb-p1-1-a-kuyrukta", "from": {"id": CHAT_ID}, "data": f"manual:dengeli:{uid}",
            "message": {"message_id": 911, "chat": {"id": CHAT_ID, "type": "private"}},
        })
    finally:
        vds_bot.PENDING.pop(uid, None)

    task_id = f"tg_man_{CHAT_ID}_{uid}"
    task = ortam.scheduler.get(task_id)
    assert task["session_id"] == f"tg_{uid}"
    assert task["mode"] == "MANUEL" and task["state"] == "queued"
    running = None
    if claim_task:
        running = ortam.scheduler.claim_next("worker-1")
        assert running["task_id"] == task_id and running["state"] == "running"

    # Worker manifesti farklı UUID ile açılmış, ancak henüz A_CALISIYOR'a geçmemiştir.
    source = ortam.kok / "kaynak-a-kuyrukta.mp4"
    source.write_bytes(b"a-kuyrukta-kaynak-icerigi")
    manifest = ortam.store.create_session(
        CHAT_ID, source_path=source,
        metadata={"controlled_pipeline": True}, reserve_bytes=0,
    )
    sid = manifest["session_id"]
    assert sid != task["session_id"]
    assert manifest["status"] == "A_KUYRUKTA"
    kaynak_yolu = ortam.store.verify_source(sid)
    assert kaynak_yolu is not None
    assert kaynak_yolu.read_bytes() == b"a-kuyrukta-kaynak-icerigi"

    # A_KUYRUKTA ilk kapıyı çalıştırmaz; bu çağrı özellikle ikinci kapıyı sınar.
    vds_bot._controlled_cancel(CHAT_ID)

    sonra = ortam.store.read(sid)
    assert sonra["status"] == "A_KUYRUKTA", "aktif tg_* görevi varken ikinci kapı iptali reddetmeli"
    assert ortam.store.verify_source(sid) == kaynak_yolu
    assert kaynak_yolu.read_bytes() == b"a-kuyrukta-kaynak-icerigi", "kaynak video korunmalı"
    assert any("kuyrukta veya çalışan" in t.lower() for t in ortam.tum_bildirimler())

    # Kuyrukta senaryosunda da iptal reddedildikten sonra görev normal claim/complete olur.
    if running is None:
        running = ortam.scheduler.claim_next("worker-1")
        assert running["task_id"] == task_id and running["state"] == "running"
    tamamlanan = ortam.scheduler.complete(task_id, "worker-1", running["lease_token"])
    assert tamamlanan["state"] == "completed"

def test_p1_1_chat_bazli_aktif_manuel_kontrolu_ayrimi(ortam):
    """Chat kontrolü yalnız aynı sohbetin queued/running MANUEL görevini görür."""
    assert ortam.scheduler.has_active_manual_chat_tasks("42") is False
    ortam.auto_payload(update_id="9201")
    assert ortam.scheduler.has_active_manual_chat_tasks("42") is False, \
        "AUTO görevi MANUEL kontrolünü etkilememeli"
    sid = ortam.oturum(chat=43, status="B_CALISIYOR")
    ortam.manuel_payload(sid, stage="B", chat=43, update_id="9202")
    assert ortam.scheduler.has_active_manual_chat_tasks("42") is False, \
        "başka sohbetin MANUEL görevi bu sohbeti etkilememeli"
    assert ortam.scheduler.has_active_manual_chat_tasks("43") is True
    assert ortam.scheduler.has_active_manual_chat_tasks("42") is False


# --- N4: kurtarma düğmesi davranışları ---------------------------------------

def test_n4_cift_resume_basisi_ikinci_gorev_uretmez(ortam):
    sid = ortam.oturum(status="B_CALISIYOR")
    ortam.store.transition(sid, ortam.store.read(sid)["revision"],
                           "HATA_KURTARILABILIR")

    ortam.bas(f"ctl:resume:{sid}", message_id=991)
    assert len(ortam.aktif_gorevler(sid)) == 1

    ortam.bas(f"ctl:resume:{sid}", message_id=991)
    assert len(ortam.aktif_gorevler(sid)) == 1, "çift basış ikinci görev üretmemeli"
    assert "bekleyen" in ortam.son_cevap().lower() or "çalışıyor" in ortam.son_cevap().lower()


def test_n4_resume_onayli_artifactlari_korur(ortam):
    sid = ortam.oturum(status="B_CALISIYOR")
    path = ortam.store._session_dir(sid) / "text.txt"
    path.write_text("onaylı metin", encoding="utf-8")
    ortam.store.register_artifact(sid, ortam.store.read(sid)["revision"], "text", path)
    manifest = ortam.store.transition(sid, ortam.store.read(sid)["revision"],
                                      "HATA_KURTARILABILIR")
    onceki_artifacts = dict(manifest.get("artifacts") or {})
    onceki_approvals = dict(manifest.get("approvals") or {})

    ortam.bas(f"ctl:resume:{sid}", message_id=992)

    sonra = ortam.store.read(sid)
    assert sonra["status"] == "B_CALISIYOR"
    assert (sonra.get("artifacts") or {}).get("text") == onceki_artifacts.get("text")
    assert (sonra.get("approvals") or {}) == onceki_approvals


def test_c8_eski_resume_dugmesi_yanlis_asamada_gorev_uretmez(ortam):
    sid = ortam.oturum(status="METIN_ONAYI_BEKLIYOR")

    ortam.bas(f"ctl:resume:{sid}", message_id=993)

    assert ortam.aktif_gorevler(sid) == []
    assert ortam.store.read(sid)["status"] == "METIN_ONAYI_BEKLIYOR"


# --- N6: sınırlı bildirim retry ----------------------------------------------

def _auto_tukenmis(ortam, update_id="8001"):
    task_id, _ = ortam.auto_payload(update_id=update_id)
    ortam.lease_tuket(task_id)
    return task_id


def test_n6_gecici_baglanti_hatasi_sinirli_retry_ile_basari(ortam):
    task_id = _auto_tukenmis(ortam, "8101")
    ortam.api_outcomes = [requests.exceptions.ConnectTimeout("connect timeout")]

    vds_bot._notify_exhausted_tasks()

    send_calls = [1 for m, _p in ortam.api_calls if m == "sendMessage"]
    assert len(send_calls) == 2, "geçici hata yalnız sınırlı kez yeniden denenir"
    ledger = DeliveryLedger(ortam.kok / "queue", task_id)
    assert ledger.summary()["assets"]["scheduler_failure_notice"]["status"] == "delivered"

    vds_bot._notify_exhausted_tasks()
    send_calls = [1 for m, _p in ortam.api_calls if m == "sendMessage"]
    assert len(send_calls) == 2, "teslim edilmiş bildirim tekrar gönderilmez"


def test_n6_kalici_400_hatasinda_retry_yok(ortam):
    task_id = _auto_tukenmis(ortam, "8201")
    ortam.api_outcomes = [400]

    vds_bot._notify_exhausted_tasks()
    vds_bot._notify_exhausted_tasks()

    send_calls = [1 for m, _p in ortam.api_calls if m == "sendMessage"]
    assert len(send_calls) == 1, "kalıcı 4xx hatası tekrar denenmez"
    ledger = DeliveryLedger(ortam.kok / "queue", task_id)
    notice = ledger.summary()["assets"]["scheduler_failure_notice"]
    assert notice["status"] == "failed_definitive"


def test_n6_okuma_zaman_asiminda_retry_yok_ve_belirsiz(ortam):
    task_id = _auto_tukenmis(ortam, "8301")
    ortam.api_outcomes = [requests.exceptions.ReadTimeout("read timed out")]

    vds_bot._notify_exhausted_tasks()
    vds_bot._notify_exhausted_tasks()

    send_calls = [1 for m, _p in ortam.api_calls if m == "sendMessage"]
    assert len(send_calls) == 1, "okuma zaman aşımı belirsizdir; çift bildirim riskiyle tekrar edilmez"
    ledger = DeliveryLedger(ortam.kok / "queue", task_id)
    assert ledger.summary()["assets"]["scheduler_failure_notice"]["status"] == "ambiguous"


def test_n6_502_sinirli_sayida_denenir_sonra_durur(ortam):
    task_id = _auto_tukenmis(ortam, "8401")
    ortam.api_outcomes = [502, 502, 502, 502, 502]

    vds_bot._notify_exhausted_tasks()

    send_calls = [1 for m, _p in ortam.api_calls if m == "sendMessage"]
    assert len(send_calls) == 3, "geçici hata en fazla 3 denemeyle sınırlı"
    ledger = DeliveryLedger(ortam.kok / "queue", task_id)
    assert ledger.summary()["assets"]["scheduler_failure_notice"]["status"] == "ambiguous"


# --- N5: scheduler tarama verimliliği (davranış eşdeğerliği ile) ---------------

def test_n5_bildirim_taramasi_tum_payloadlari_okumaz(ortam, monkeypatch):
    task_id = _auto_tukenmis(ortam, "8501")
    for i in range(30):
        ortam.auto_payload(update_id=str(8600 + i))

    def yasak_list(_self):
        raise AssertionError("bildirim taraması payload_store.list() kullanmamalı")

    monkeypatch.setattr(ortam.payloads, "list", yasak_list.__get__(
        ortam.payloads, TaskPayloadStore))
    get_calls = []
    original_get = ortam.scheduler.get

    def sayan_get(task_id_):
        get_calls.append(task_id_)
        return original_get(task_id_)

    monkeypatch.setattr(ortam.scheduler, "get", sayan_get)

    vds_bot._notify_exhausted_tasks()

    assert task_id not in get_calls or len(get_calls) <= 1
    assert len(ortam.tum_bildirimler()) == 1


def test_n5_mutate_tum_durumu_derin_kopyalamaz_ve_sira_korunur(tmp_path, monkeypatch):
    import copy as copy_module

    root = tmp_path / "queue"
    scheduler = ProductionScheduler(
        root=root, max_concurrent=2, auto_reserved_slots=1,
        lease_seconds=60.0, max_attempts=3, clock=lambda: 500.0,
    )
    # Önce MANUEL, sonra AUTO kuyruğa alınır; öncelik AUTO'da kalmalı.
    scheduler.enqueue(task_id="man1", session_id="s-man", chat_id="42",
                      mode="MANUEL", stage="B")
    scheduler.enqueue(task_id="auto1", session_id="s-auto", chat_id="42",
                      mode="AUTO", stage="PIPELINE")

    def yasak_deepcopy(*_a, **_k):
        raise AssertionError("scheduler mutate derin kopya kullanmamalı")

    monkeypatch.setattr(copy_module, "deepcopy", yasak_deepcopy)

    first = scheduler.claim_next("w1")
    assert first["task_id"] == "auto1", "AUTO önceliği değişmemeli"
    second = scheduler.claim_next("w1")
    assert second["task_id"] == "man1"
    scheduler.renew("auto1", "w1", first["lease_token"])
    completed = scheduler.complete("auto1", "w1", first["lease_token"])
    assert completed["state"] == "completed"
    revision = scheduler.snapshot()["revision"]
    assert revision >= 4


# --- C-2: hikâye/threads/kapak düzeltme marker koruması ------------------------

def _dogrulanmis_yanit(manifest, chat, reply_message_id, from_bot=True):
    return {
        "text": "kullanıcı notu", "message_id": 424242,
        "chat": {"id": chat, "type": "private"}, "from": {"id": chat},
        "reply_to_message": {
            "message_id": reply_message_id,
            "from": {"is_bot": from_bot},
        },
    }


def test_c2_hikaye_duzeltmesi_marker_kaydi_olusturur(ortam):
    sid = ortam.oturum(status="HIKAYE_BEKLIYOR")
    ortam.store.set_interaction_state(
        sid, ortam.store.read(sid)["revision"], "story_feedback",
        prompt_message_id=777,
    )

    assert vds_bot._controlled_text_input(CHAT_ID, _dogrulanmis_yanit(None, CHAT_ID, 777))

    manifest = ortam.store.read(sid)
    pending = (manifest.get("metadata") or {}).get("pending_revisions") or {}
    assert "story" in pending
    beklenen = vds_bot._manual_task_id(CHAT_ID, sid, "A", "story_ai", "424242")
    assert pending["story"]["task_id"] == beklenen
    assert [t["task_id"] for t in ortam.aktif_gorevler(sid)] == [beklenen]


@pytest.mark.parametrize("status,waiting,stage,action,stage_letter", [
    ("THREADS_BEKLIYOR", "threads_feedback", "threads", "threads_ai", "C"),
    ("KAPAK_BEKLIYOR", "cover_feedback", "cover", "cover_ai", "C"),
])
def test_c2_threads_kapak_duzeltme_markerlari(ortam, status, waiting, stage, action, stage_letter):
    sid = ortam.oturum(status=status)
    ortam.store.set_interaction_state(
        sid, ortam.store.read(sid)["revision"], waiting, prompt_message_id=778,
    )

    assert vds_bot._controlled_text_input(CHAT_ID, _dogrulanmis_yanit(None, CHAT_ID, 778))

    manifest = ortam.store.read(sid)
    pending = (manifest.get("metadata") or {}).get("pending_revisions") or {}
    assert stage in pending, pending
    beklenen = vds_bot._manual_task_id(CHAT_ID, sid, stage_letter, action, "424242")
    assert pending[stage]["task_id"] == beklenen


def test_c2_hikaye_eski_onayi_duzeltme_kuyruktayken_gecersiz(ortam):
    sid = ortam.oturum(status="HIKAYE_BEKLIYOR")
    story_path = ortam.store._session_dir(sid) / "story.json"
    story_path.write_text(json.dumps({"core_story": "eski hikâye"}), encoding="utf-8")
    manifest = ortam.store.register_artifact(
        sid, ortam.store.read(sid)["revision"], "story", story_path,
    )
    token = str(manifest["artifacts"]["story"]["sha256"])[:16]
    ortam.store.set_interaction_state(
        sid, manifest["revision"], "story_feedback", prompt_message_id=779,
    )
    assert vds_bot._controlled_text_input(CHAT_ID, _dogrulanmis_yanit(None, CHAT_ID, 779))
    duzeltme_task = ortam.aktif_gorevler(sid)[0]["task_id"]

    ortam.bas(f"ctl:story_ok:{sid}:{token}", message_id=1201)

    assert "düzeltme işi" in ortam.son_cevap().lower(), ortam.son_cevap()
    assert ortam.store.read(sid)["status"] == "HIKAYE_BEKLIYOR"
    assert [t["task_id"] for t in ortam.aktif_gorevler(sid)] == [duzeltme_task]

    # Düzeltme görevi bittiğinde güncel onay yeniden çalışır; eski düğme artık
    # canlı kabul edilmez ama yeni paket aynı düğme sözleşmesiyle onaylanır.
    task = ortam.scheduler.claim_next("worker-1")
    ortam.scheduler.complete(task["task_id"], "worker-1", task["lease_token"])
    ortam.bas(f"ctl:story_ok:{sid}:{token}", message_id=1202)
    assert ortam.store.read(sid)["status"] == "B_KUYRUKTA"


def test_c2_cekirdek_onaylari_bekleyen_duzeltme_kaydini_reddeder(ortam):
    flow = ControlledPipeline(ortam.store)

    sid_hikaye = ortam.oturum(status="HIKAYE_BEKLIYOR")
    m = ortam.store.read(sid_hikaye)
    m = ortam.store.request_stage_revision(sid_hikaye, m["revision"], "story",
                                           task_id="is-hikaye", kind="story_ai")
    with pytest.raises(SessionError, match="düzeltme işi kayıtlı"):
        flow.approve_story(sid_hikaye, m["revision"])

    sid_threads = ortam.oturum(chat=43, status="THREADS_BEKLIYOR")
    m = ortam.store.read(sid_threads)
    m = ortam.store.request_stage_revision(sid_threads, m["revision"], "threads",
                                           task_id="is-threads", kind="threads_ai")
    with pytest.raises(SessionError, match="düzeltme işi kayıtlı"):
        flow.approve_threads(sid_threads, m["revision"], "0" * 64)

    sid_kapak = ortam.oturum(chat=44, status="KAPAK_BEKLIYOR")
    m = ortam.store.read(sid_kapak)
    m = ortam.store.request_stage_revision(sid_kapak, m["revision"], "cover",
                                           task_id="is-kapak", kind="cover_ai")
    with pytest.raises(SessionError, match="düzeltme işi kayıtlı"):
        flow.approve_cover_visual(sid_kapak, m["revision"], "0" * 64)
    with pytest.raises(SessionError, match="düzeltme işi kayıtlı"):
        flow.approve_cover(sid_kapak, m["revision"], "0" * 64)


# --- C-6: active_session gerçek store ile fail-closed --------------------------

def test_c6_bozuk_indeks_gercek_store_ile_dogru_oturumu_bulur(ortam):
    sid42 = ortam.oturum(chat=42)
    sid43 = ortam.oturum(chat=43)
    ortam.store.index_path.write_text("{bozuk json", encoding="utf-8")

    assert ortam.store.active_session(42)["session_id"] == sid42
    assert ortam.store.active_session(43)["session_id"] == sid43


def test_c6_terminal_oturum_aktif_sayilmaz(ortam):
    sid = ortam.oturum(chat=42)
    ortam.store.transition(sid, ortam.store.read(sid)["revision"], "IPTAL")
    ortam.store.index_path.write_text(
        json.dumps({"schema_version": 1, "active_by_chat": {"42": sid}}),
        encoding="utf-8",
    )

    assert ortam.store.active_session(42) is None
    assert vds_bot._session_is_current_for_chat(ortam.store, 42, sid) is False


def test_c6_aktif_oturum_okunamazsa_callback_fail_closed():
    class BozukStore:
        def active_session(self, _chat):
            raise RuntimeError("index okunamadı")

    assert vds_bot._session_is_current_for_chat(BozukStore(), 42, "sid") is False
