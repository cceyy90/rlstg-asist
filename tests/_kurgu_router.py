"""Router/script test sahte yardımcıları (B-1).

Bu modül yalnızca standart kütüphaneyi import eder. `Router.metin_uret`,
şema kimlik karşılaştırmaları için `core.candidate_selection`'ı ilk çağrıda
tembelce (lazy) import eder; böylece yalnızca pipeline kurucularını
(`_Router`, `_detective`, `_hook`, `_critic`, `_metadata`) kullanan testler
bu modülü import ettiğinde çekirdek (core) alt modüllerini yüklemez. Bu
modül bir test dosyası DEĞİLDİR (pytest toplamaz).
"""
from pathlib import Path


class Router:
    def __init__(self, outcomes=None, selector_error=False, recovery_error=False):
        self.outcomes = outcomes or {}
        self.selector_error = selector_error
        self.recovery_error = recovery_error
        self.recovery_calls = []
        self.critics = []
        self.selectors = []
        self.solo_prompt = ""
        self.duo_prompt = ""

    def metin_uret(self, content, prompt, schema, log, **kwargs):
        from core import candidate_selection as selection  # şema kimliği: ilk çağrıda tembel import
        if schema is selection.RECOVERY_SCHEMA:
            self.recovery_calls.append(content)
            if self.recovery_error:
                raise TimeoutError("recovery")
            import ast
            records = ast.literal_eval(content.split("### REDDEDİLEN ADAYLAR\n", 1)[1])
            eligible = [r for r in records if r["fallback_eligible"]]
            return {"winner_id": eligible[0]["id"] if eligible else "", "reason": "Bağımsız değerlendirme.",
                    "weakness": "Açılış zayıf.", "assessments": [
                        {"id": r["id"], "classification": "critic_false_rejection" if r["fallback_eligible"] else "fact_lock_rejection",
                         "reason": "Gerekçe ve görüntü karşılaştırıldı.",
                         "safety": "SAFE" if r["fallback_eligible"] else "UNSAFE",
                         "usable": r["fallback_eligible"]} for r in records]}, "independent-model"
        if schema is selection.SELECTOR_SCHEMA:
            self.selectors.append(content)
            if self.selector_error:
                raise TimeoutError("selector")
            # Extract identifiers from the finalist JSON embedded in content.
            import re
            ids = list(dict.fromkeys(re.findall(r"\x27id\x27:\s*\x27((?:DUO|SOLO)-\d-\d)\x27", content)))
            return {"winner_id": ids[-1], "reason": "Daha anlaşılır", "weakness": "Kısa final",
                    "other_candidates": [{"id": i, "reason": "Daha az akıcı"} for i in ids[:-1]]}, "selector-model"
        label = "DUO" if schema is selection.DUO_CANDIDATE_CRITIC_SCHEMA else "SOLO"
        if label == "SOLO":
            self.solo_prompt = prompt
        else:
            self.duo_prompt = prompt
        self.critics.append(label)
        index = sum(1 for v in self.critics if v == label)
        outcome = self.outcomes.get((label, index), "approved")
        if outcome == "error":
            raise TimeoutError("critic")
        names = selection.DUO_DIMENSIONS if label == "DUO" else selection.SOLO_DIMENSIONS
        dimensions = {n: {"score": 8, "reason": "Somut değerlendirme yeterli."} for n in names}
        if outcome == "rejected":
            dimensions["hook"]["score"] = 4
        return {"score": 8, "dimensions": dimensions, "approved": outcome == "approved",
                "safety": "UNSAFE" if outcome == "unsafe" else "SAFE",
                "safety_reason": "Kaynak karşılaştırıldı.", "feedback": "Düzelt."}, "critic-model"


def script_for(mode, number):
    if mode == "DUO":
        segments = [{"speaker": "female", "tts_tag": "[meraklı]", "text": f"Görülen olay {number}. Açıkça izliyoruz."},
                    {"speaker": "male", "tts_tag": "[vurgulu]", "text": "Evet, bu görüntüde belirgin. Sonucu görüyoruz."}]
    else:
        segments = [{"speaker": "female", "tts_tag": "[meraklı]", "text": f"Görülen olay {number}. Sonucu dikkatle izliyoruz."}]
    return {"segments": segments, "yorum_tetikleyici_soru": "Sizce nasıl?"}


class _Router:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def metin_uret(self, *args, **kwargs):
        response = self.responses[self.calls % len(self.responses)]
        self.calls += 1
        return response, f"fake-model-{self.calls}"

    def ses_uret(self, text, voice, output, log, hiz_carpani=1.0, **kwargs):
        Path(output).write_bytes(b"fake-audio-data")
        return True, "fake-tts-model"


def _detective():
    return {
        "kronik_sikayetler": ["Yakıt tüketimi yüksek"],
        "turkiye_ozel_magduriyet": "ÖTV dilimi dezavantajı",
        "viral_kan_mali": "Türkiye fiyatı Avrupa'nın 2 katı"
    }


def _hook():
    return {
        "secilen_sablon": "Ters_Kose",
        "kapak_metni": "Fiyat Şoku",
        "ilk_3_saniye_kanca": "Bu fiyat herkesi şaşırttı"
    }


def _critic(mode="DUO"):
    response = {"score": 8, "approved": True, "feedback": ""}
    if mode == "DUO":
        response["dimensions"] = {
            name: {"score": 8, "reason": "boyut yeterli."}
            for name in ("hook", "curiosity_arc", "dialogue_reciprocity", "rhythm", "payoff")
        }
    return response


def _metadata():
    return {
        "reels_baslik": "Fiyat Şoku",
        "reels_aciklama": "Bu fiyat herkesi şaşırttı",
        "reels_hashtag": ["#otomobil"]
    }
