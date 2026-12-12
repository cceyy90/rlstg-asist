"""duo_audio.py clean multi-speaker transcript tests.

The TTS network call is isolated elsewhere. These tests ensure the approved
spoken text is speaker-labelled without imposing repetitive performance tags
or identical pauses that can create a staged duet cadence.
"""
import os
import sys
import unittest
from unittest.mock import Mock

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.duo_audio import _duo_transcript, duo_ses_uret


class DuoAudioTests(unittest.TestCase):
    def test_transcript_marks_speakers_without_forced_per_turn_direction(self):
        segments = [
            {"speaker": "female", "text": "Bu fiyat gerçek mi?"},
            {"speaker": "male", "text": "Fiyat gerçek, ama Türkiye fiyatı değil."},
            {"speaker": "female", "text": "Tamam, asıl fark da orada zaten."},
        ]
        lines = _duo_transcript(segments).split("\n")
        self.assertEqual([
            "Autonoe: Bu fiyat gerçek mi?",
            "Charon: Fiyat gerçek, ama Türkiye fiyatı değil.",
            "Autonoe: Tamam, asıl fark da orada zaten.",
        ], lines)
        transcript = "\n".join(lines)
        self.assertNotIn("[short pause]", transcript)
        self.assertNotIn("[curious]", transcript)
        self.assertNotIn("[confident]", transcript)

    def test_adjacent_same_speaker_segments_merge_without_losing_real_switches(self):
        segments = [
            {"speaker": "male", "text": "Bir saniye."},
            {"speaker": "male", "text": "Rakamın devamı daha ilginç."},
            {"speaker": "female", "text": "İşte şimdi oldu."},
        ]
        self.assertEqual(
            _duo_transcript(segments).split("\n"),
            [
                "Charon: Bir saniye. Rakamın devamı daha ilginç.",
                "Autonoe: İşte şimdi oldu.",
            ],
        )

    def test_duo_tts_payload_merges_same_speaker_continuation(self):
        segments = [
            {"speaker": "male", "text": "Bir saniye.", "tts_tag": "[meraklı]"},
            {"speaker": "male", "text": "Rakamın devamı daha ilginç.", "tts_tag": "[vurgulu]"},
            {"speaker": "male", "text": "İşte asıl ayrıntı bu.", "tts_tag": "[vurgulu]"},
            {"speaker": "female", "text": "Şimdi anladım.", "tts_tag": "[şaşırarak]"},
        ]
        router = Mock()
        router.coklu_ses_uret.return_value = (True, "fake-tts")
        self.assertEqual(duo_ses_uret(router, segments, "unused.wav", lambda *_: None), (True, "fake-tts"))
        transcript, _speakers, *_args = router.coklu_ses_uret.call_args.args
        kwargs = router.coklu_ses_uret.call_args.kwargs
        structured = kwargs["segments"]
        self.assertEqual(transcript.split("\n"), [
            "Charon: Bir saniye. Rakamın devamı daha ilginç. İşte asıl ayrıntı bu.",
            "Autonoe: Şimdi anladım.",
        ])
        self.assertEqual(len(structured), 2)
        self.assertEqual(structured[0]["text"], "Bir saniye. Rakamın devamı daha ilginç. İşte asıl ayrıntı bu.")
        self.assertEqual(structured[0]["speaker"], "Charon")
        self.assertEqual(structured[1]["speaker"], "Autonoe", "farklı konuşmacılar birleştirilmemeli")
        self.assertEqual(structured[1]["text"], "Şimdi anladım.")

        curious = "curious, a slight rise if the line is a question"
        emphatic = "stress the key claim; slightly slower and firmer on the important words, then return to conversational pace"
        male_style = structured[0]["style"]
        self.assertIn(curious, male_style, "ilk tts_tag'in anlamı TTS style'ında kalmalı")
        self.assertIn(emphatic, male_style, "sonraki farklı tts_tag'in anlamı TTS style'ına eklenmeli")
        self.assertEqual(male_style.count(curious), 1)
        self.assertEqual(male_style.count(emphatic), 1, "tekrarlanan etiket ikinci kez eklenmemeli")
        self.assertIn("brief genuine surprise", structured[1]["style"])
        self.assertNotIn("brief genuine surprise", male_style)
        self.assertEqual(kwargs["teslimat"].count(curious), 1)
        self.assertEqual(kwargs["teslimat"].count(emphatic), 1)

    def test_invalid_intervening_speaker_does_not_split_a_valid_thought_block(self):
        segments = [
            {"speaker": "male", "text": "Bir saniye."},
            {"speaker": "robot", "text": "Bu segment kullanılmamalı."},
            {"speaker": "male", "text": "Rakamın devamı daha ilginç."},
            {"speaker": "female", "text": "Şimdi anladım."},
        ]
        router = Mock()
        router.coklu_ses_uret.return_value = (True, "fake-tts")
        self.assertEqual(duo_ses_uret(router, segments, "unused.wav", lambda *_: None), (True, "fake-tts"))
        transcript, *_args = router.coklu_ses_uret.call_args.args
        structured = router.coklu_ses_uret.call_args.kwargs["segments"]
        self.assertEqual(transcript.split("\n"), [
            "Charon: Bir saniye. Rakamın devamı daha ilginç.",
            "Autonoe: Şimdi anladım.",
        ])
        self.assertEqual(len(structured), 2)

    def test_three_sentence_thought_and_five_sentence_reply_reach_tts_intact(self):
        thought = (
            "Evde şarj edememek benim için asıl mesele. "
            "Aracı seçerken yalnız menzile bakmak yetmiyor. "
            "Haftanın planını da buna göre yapmak istemiyorum."
        )
        reply = (
            "O plan meselesinde sana katılıyorum. "
            "Ben de önce nerede şarj edeceğime bakardım. "
            "Menzil rakamı tek başına o derdi çözmüyor. "
            "Ama senin kullanımını konuşmadan da kesin hüküm vermeyelim. "
            "Asıl hesabı kendi rutinin üzerinden yapmak lazım."
        )
        segments = [
            {"speaker": "female", "text": thought, "tts_tag": "[meraklı]"},
            {"speaker": "male", "text": reply, "tts_tag": "[vurgulu]"},
        ]
        router = Mock()
        router.coklu_ses_uret.return_value = (True, "fake-tts")
        self.assertEqual(
            duo_ses_uret(router, segments, "unused.wav", lambda *_: None),
            (True, "fake-tts"),
        )
        router.coklu_ses_uret.assert_called_once()
        args, kwargs = router.coklu_ses_uret.call_args
        self.assertEqual(args[0], f"Autonoe: {thought}\nCharon: {reply}")
        self.assertEqual(args[1], [("Autonoe", "Autonoe"), ("Charon", "Charon")])
        self.assertEqual(args[0].count("Autonoe:"), 1)
        self.assertEqual(args[0].count("Charon:"), 1)
        self.assertIn("Turn 1 (female)", kwargs["teslimat"])
        self.assertIn("Turn 2 (male)", kwargs["teslimat"])
        self.assertNotIn("Turn 3", kwargs["teslimat"])
        self.assertEqual(
            kwargs["segments"],
            [
                {"speaker": "Autonoe", "text": thought, "style": "curious, a slight rise if the line is a question"},
                {"speaker": "Charon", "text": reply, "style": "stress the key claim; slightly slower and firmer on the important words, then return to conversational pace"},
            ],
        )
        self.assertEqual(segments[0]["text"], thought)
        self.assertEqual(segments[1]["text"], reply)

    def test_transcript_skips_invalid_segments(self):
        segments = [
            {"speaker": "female", "text": "Geçerli."},
            {"speaker": "robot", "text": "Atılmalı."},
            {"speaker": "male", "text": ""},
            {"speaker": "male", "text": "Sonraki geçerli."},
        ]
        lines = _duo_transcript(segments).split("\n")
        self.assertEqual(["Autonoe: Geçerli.", "Charon: Sonraki geçerli."], lines)

    def test_transcript_empty_for_no_segments(self):
        self.assertEqual(_duo_transcript([]), "")
        self.assertEqual(_duo_transcript(None), "")

    def test_transcript_strips_performance_tags_but_keeps_words(self):
        segments = [
            {"speaker": "female", "text": "[vurgulu] Bu fiyat gerçek mi?", "tts_tag": "[alaycı]"},
            {"speaker": "male", "text": "Savunarak söylüyorum, vergi dilimi bu.", "style": "defensive but calm"},
        ]
        transcript = _duo_transcript(segments)
        self.assertEqual(
            [
                "Autonoe: Bu fiyat gerçek mi?",
                "Charon: Savunarak söylüyorum, vergi dilimi bu.",
            ],
            transcript.split("\n"),
        )
        self.assertNotIn("vurgulu", transcript.casefold())
        self.assertNotIn("alaycı", transcript.casefold())
        self.assertNotIn("[", transcript)


if __name__ == "__main__":
    unittest.main()
