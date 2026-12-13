"""Offline regression cases for PR 19; no real TTS or network calls."""
import copy
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only")
from unittest.mock import patch

import pytest

from core import agentic, candidate_selection as selection, pipeline
from test_candidate_selection import Router, script_for


def _candidate(label, number, score, common=8):
    mode = 'DUO' if label == 'DUO' else 'SOLO_FEMALE'
    dimensions = {n: {'score': common, 'reason': 'uygun'} for n in
                  (selection.DUO_DIMENSIONS if label == 'DUO' else selection.SOLO_DIMENSIONS)}
    return {'id': f'{label}-1-{number}', 'format': label, 'mode': mode,
            'script': script_for(mode, number), 'approved': True,
            'critic': {'score': score, 'dimensions': dimensions}}


def _select(candidates):
    return selection._selector(Router(selector_error=True), candidates, {}, {}, lambda *_: None,
                               {'selector_calls': 0, 'selector_retries': 0})['winner_id']


@pytest.mark.parametrize('single,multiple', [('DUO', 'SOLO'), ('SOLO', 'DUO')])
def test_selector_does_not_reward_larger_finalist_group(single, multiple):
    best = _candidate(single, 1, 7)
    others = [_candidate(multiple, 2, 8), _candidate(multiple, 3, 10)]
    for c in others:
        c['script']['segments'][0]['text'] = 'Aynı söz. Aynı söz.'
    assert _select([best, *others]) == best['id']
    # Reversing common-quality scores reverses the result, irrespective of counts.
    best['script']['segments'][0]['text'] = 'Aynı söz. Aynı söz.'
    for c in others:
        c['script']['segments'][0]['text'] = 'Birinci söz. Başka söz.'
    assert _select([best, *others]) in {c['id'] for c in others}


def test_qa_reselection_does_not_reselect_duplicate_rejected_text():
    first = _candidate('DUO', 1, 8)
    duplicate = _candidate('SOLO', 2, 9)
    duplicate['script'] = copy.deepcopy(first['script'])
    previous = {'selected': first, 'candidates': [first, duplicate], 'metrics': {'selector_calls': 0, 'selector_retries': 0}}
    result = selection.select_remaining(Router(), previous, {}, {}, lambda *_: None, 'fact fail')
    assert result['selected'] is None


@pytest.mark.parametrize('status', ['approved', 'fallback_selected'])
def test_qa_sees_selected_text_only_not_rejected_candidate(status):
    captured = []
    class Capture:
        def metin_uret(self, content, *args, **kwargs):
            captured.append(content)
            raise RuntimeError('fake')
    script = {'segments': [{'speaker': 'female', 'text': 'SELECTED_MARKER'}],
              'selection': {'status': status, 'winner_id': 'A',
                            'decision': {'reason': 'choice'},
                            'candidates': [{'id': 'B', 'script': {'segments': [{'text': 'REJECTED_MARKER'}]}}]}}
    pipeline._qa_calistir(Capture(), {}, {}, {}, {}, {}, {}, 30, lambda *_: None, duo_script=script)
    assert 'SELECTED_MARKER' in captured[0]
    assert 'REJECTED_MARKER' not in captured[0]
    assert status in captured[0]
    if status == 'fallback_selected':
        assert 'quality_warning' in captured[0]


@pytest.mark.parametrize('failure', ['tts', 'exception', 'same_text'])
def test_fact_rejected_candidate_not_restored_after_regeneration_failure(failure):
    critic = {'status': 'approved', 'score': 8, 'approved': True, 'evaluations': 1,
              'dimensions': {n: {'score': 8, 'reason': 'uygun'} for n in agentic.CRITIC_BOYUT_ETIKETLERI}}
    def response(text, ok=True):
        return ({'seslendirme_metni': text}, 'm', {'mode': 'DUO'},
                {'status': 'ready', 'contract': {'mode': 'DUO'},
                 'segments': [{'speaker': 'female', 'text': text}], 'critic': critic},
                ok, 'tts' if ok else None, 'DUO', '/fake/audio' if ok else '', {})
    first = response('REJECTED_TEXT')
    second = response('REJECTED_TEXT' if failure == 'same_text' else 'NEW_TEXT', failure == 'same_text')
    side = [first, RuntimeError('fake') if failure == 'exception' else second]
    qa = [{'overall': 'FAIL', 'regeneration_targets': ['FACT_FAIL'],
           'fact_check': 'FAIL: seslendirmede yanlış bilgi var.'},
          {'overall': 'PASS', 'regeneration_targets': []}]
    with patch.object(pipeline, 'agentic_icerik_uretimi', side_effect=side), \
         patch.object(pipeline, '_qa_calistir', side_effect=[(x, 'fake') for x in qa]) as qa_mock, \
         patch.object(pipeline, '_threads_calistir', return_value=({}, 'fake')), \
         patch.object(pipeline.os.path, 'exists', return_value=True):
        result = pipeline._qa_regeneration_loop(object(), {}, {}, {}, {}, {}, {}, {}, {}, 30,
                                               'dengeli', 'Autonoe', lambda *_: None)
    assert result[14] is False
    assert qa_mock.call_count == 1
    assert result[0].get('seslendirme_metni') != 'REJECTED_TEXT'
    assert result[7] != '/fake/audio'


def test_fact_lock_explicit_opposite_cannot_be_selected_even_with_safe_critic():
    calls = []
    def writer(*args, **kwargs):
        calls.append(kwargs['mod'])
        return {'segments': [{'speaker': 'female', 'text': 'Kapı açık.', 'tts_tag': ''}],
                'yorum_tetikleyici_soru': 'Sizce?'}, 'fake'
    with patch.object(agentic, '_script_writer_calistir', side_effect=writer), \
         patch.object(agentic, '_reels_kelime_ayarlarini_hazirla', return_value=(3, 1, 999, 2.5, 5)):
        result = selection.select_candidates(Router(), {}, {'facts': [{'status': 'OBSERVED', 'fact': 'Kapı kapalı.'}]},
                                             {}, {}, {}, 30, 'SOLO_FEMALE', lambda *_: None)
    assert result['status'] == 'no_safe_candidate'
    assert any(c['rejection_reason'] == 'fact_lock_contradiction' for c in result['candidates'])


def test_duo_second_round_includes_measured_rhythm_and_repetition():
    calls = []
    rhythm = {'passed': False, 'reason': 'mechanical', 'turn_count': 6, 'sentence_counts': [1]*6,
              'single_sentence_ratio': 1.0, 'alternation_ratio': 1.0}
    def writer(*args, **kwargs):
        calls.append((kwargs['mod'], kwargs['feedback']))
        return script_for(kwargs['mod'], len(calls)), 'fake'
    with patch.object(agentic, '_script_writer_calistir', side_effect=writer), \
         patch.object(agentic, '_reels_kelime_ayarlarini_hazirla', return_value=(10, 1, 999, 2.5, 5)), \
         patch.object(agentic, '_duo_ritim_kontrolu', return_value=rhythm):
        selection.select_candidates(Router(), {}, {}, {}, {}, {}, 30, 'SOLO_FEMALE', lambda *_: None)
    feedbacks = [feedback for mode, feedback in calls if mode == 'DUO'][3:]
    assert len(feedbacks) == 3
    assert all('6 anlamlı blok' in f and '100%' in f and 'aynı çıktı' in f for f in feedbacks)


@pytest.mark.parametrize('fact,spoken', [
    ('Kapı kapalı.', 'Kapı açık mı?'),
    ('Kapı kapalı olabilir.', 'Kapı açık.'),
    ('Kapı kapalı.', 'Belki kapı açık.'),
    ('Kapı kapalı.', 'Kapı kapalı.'),
])
def test_fact_veto_leaves_uncertainty_and_consistent_assertions_alone(fact, spoken):
    assert not selection._fact_lock_contradiction(
        {'segments': [{'text': spoken}]}, {'facts': [{'status': 'OBSERVED', 'fact': fact}]})


def test_fact_veto_does_not_choose_between_conflicting_locks():
    fact = {'facts': [{'status': 'OBSERVED', 'fact': 'Kapı kapalı.'},
                      {'status': 'VERIFIED', 'fact': 'Kapı açık.'}]}
    assert not selection._fact_lock_contradiction({'segments': [{'text': 'Kapı açık.'}]}, fact)


def test_fact_veto_blocks_actual_selection_before_tts():
    def writer(*args, **kwargs):
        mode = kwargs['mod']
        if mode == 'DUO':
            return {'segments': [{'speaker': 'female', 'text': 'Kapı açık.', 'tts_tag': ''},
                                 {'speaker': 'male', 'text': 'Evet öyle.', 'tts_tag': ''}],
                    'yorum_tetikleyici_soru': 'Sizce?'}, 'fake'
        return {'segments': [{'speaker': 'female', 'text': 'Kapı açık.', 'tts_tag': ''}],
                'yorum_tetikleyici_soru': 'Sizce?'}, 'fake'
    with patch.object(agentic, '_script_writer_calistir', side_effect=writer), \
         patch.object(agentic, '_istege_bagli_ajan', return_value=({}, 'fake')), \
         patch.object(agentic, '_hook_uret', return_value=({'kapak_basliklari': []}, [], True)), \
         patch.object(agentic, '_reels_kelime_ayarlarini_hazirla', return_value=(5, 1, 999, 2.5, 5)), \
         patch.object(agentic, '_duo_ses_veya_legacy_uret') as tts:
        result = agentic.agentic_icerik_uretimi(Router(), {},
            {'facts': [{'status': 'OBSERVED', 'fact': 'Kapı kapalı.'}]}, {}, 30,
            'dengeli', 'Autonoe', lambda *_: None, baglam={'dual_format_selection': True})
    tts.assert_not_called()
    assert not result[4]


def test_fact_qa_rejected_text_never_reaches_tts_even_if_reselected():
    chosen = script_for('SOLO_FEMALE', 1)
    critic = {'status': 'approved', 'approved': True, 'score': 8, 'evaluations': 1}
    picked = {'status': 'approved', 'selected': {'id': 'SOLO-1-1', 'mode': 'SOLO_FEMALE',
              'script': chosen, 'critic': critic}, 'decision': {}, 'candidates': [], 'metrics': {}}
    rejected = ' '.join(agentic._senaryo_metni(chosen).casefold().split())
    with patch.object(selection, 'select_candidates', return_value=picked), \
         patch.object(agentic, '_istege_bagli_ajan', return_value=({}, 'fake')), \
         patch.object(agentic, '_hook_uret', return_value=({'kapak_basliklari': []}, [], True)), \
         patch.object(agentic, '_reels_kelime_ayarlarini_hazirla', return_value=(10, 1, 999, 2.5, 5)), \
         patch.object(agentic, '_duo_ses_veya_legacy_uret') as tts:
        result = agentic.agentic_icerik_uretimi(Router(), {}, {}, {}, 30, 'dengeli', 'Autonoe',
            lambda *_: None, baglam={'dual_format_selection': True, 'qa_fact_rejected_texts': {rejected}})
    tts.assert_not_called()
    assert result[3]['quality_failure']['reason'] == 'qa_fact_rejected_script'
    assert not result[4]


def test_reselection_remembers_all_rejected_ids():
    candidates = [_candidate('SOLO', n, 8) for n in (1, 2, 3)]
    old = {'selected': candidates[0], 'candidates': candidates,
           'metrics': {'selector_calls': 0, 'selector_retries': 0}}
    second = selection.select_remaining(Router(), old, {}, {}, lambda *_: None, 'fail')
    third = selection.select_remaining(Router(), second, {}, {}, lambda *_: None, 'fail')
    assert len({old['selected']['id'], second['selected']['id'], third['selected']['id']}) == 3


def test_selector_tie_break_does_not_give_extra_lottery_tickets():
    duo = _candidate('DUO', 1, 10)
    solo = _candidate('SOLO', 1, 7)
    winner = _select([duo, solo])
    for fmt, other in [('DUO', solo), ('SOLO', duo)]:
        extras = [_candidate(fmt, n, 10) for n in (2, 3)]
        result = _select([duo, solo, *extras])
        # The chosen representative may change, but the chosen format may not.
        assert result.split('-')[0] == winner.split('-')[0]
        assert other['id'] in {duo['id'], solo['id']}


def test_non_fact_technical_tts_failure_keeps_existing_retry_behavior():
    critic = {'status': 'approved', 'score': 8, 'approved': True, 'evaluations': 1,
              'dimensions': {n: {'score': 8, 'reason': 'uygun'} for n in agentic.CRITIC_BOYUT_ETIKETLERI}}
    def response(text, ok):
        return ({'seslendirme_metni': text}, 'm', {'mode': 'DUO'},
                {'status': 'ready', 'contract': {'mode': 'DUO'}, 'critic': critic,
                 'segments': [{'speaker': 'female', 'text': text}]},
                ok, 'tts' if ok else None, 'DUO', '/fake/audio' if ok else '', {})
    qa = [({'overall': 'FAIL', 'regeneration_targets': ['VOICEOVER_FAIL'],
            'tone_check': 'FAIL: anlatım yeterince doğal değil.'}, 'fake'),
          ({'overall': 'PASS', 'regeneration_targets': []}, 'fake')]
    with patch.object(pipeline, 'agentic_icerik_uretimi', side_effect=[response('OLD', True), response('NEW', False)]), \
         patch.object(pipeline, '_qa_calistir', side_effect=qa) as qa_mock, \
         patch.object(pipeline, '_threads_calistir', return_value=({}, 'fake')), \
         patch.object(pipeline.os.path, 'exists', return_value=True):
        result = pipeline._qa_regeneration_loop(object(), {}, {}, {}, {}, {}, {}, {}, {}, 30,
                                               'dengeli', 'Autonoe', lambda *_: None)
    assert result[14] is True
    assert result[0]['seslendirme_metni'] == 'OLD'
    assert qa_mock.call_count == 2


@pytest.mark.parametrize('single,multiple', [('DUO', 'SOLO'), ('SOLO', 'DUO')])
def test_selector_ignores_reversed_cross_format_raw_scores(single, multiple):
    lone = _candidate(single, 1, 10)
    group = [_candidate(multiple, 2, 7), _candidate(multiple, 3, 8)]
    first = _select([lone, *group])
    lone['critic']['score'] = 7
    group[0]['critic']['score'] = 10
    group[1]['critic']['score'] = 9
    assert _select([lone, *group]) == first


def test_fact_veto_does_not_assume_same_time_for_both_explicit_states():
    fact = {'facts': [{'status': 'OBSERVED', 'fact': 'Kapı kapalı.'}]}
    script = {'segments': [{'text': 'Kapı açık. Bir süre sonra. Kapı kapalı.'}]}
    assert not selection._fact_lock_contradiction(script, fact)


def test_fact_veto_matching_question_does_not_neutralize_opposite_assertion():
    fact = {'facts': [{'status': 'OBSERVED', 'fact': 'Kapı kapalı.'}]}
    script = {'segments': [{'text': 'Kapı açık. Kapı kapalı mı?'}]}
    assert selection._fact_lock_contradiction(script, fact)
