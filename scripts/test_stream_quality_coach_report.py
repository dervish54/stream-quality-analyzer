import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from stream_quality.coach_report import (
    build_coach_copy_payload,
    build_coach_generation_payload,
    build_coach_fact_pack,
    build_coach_report,
    coach_chunks,
    select_problem_examples,
    render_coach_variants,
    validate_coach_copy,
    hydra_response_text,
    validate_coach_language,
    validate_coach_variants,
)
from stream_quality.example_library import extract_candidate_phrase, select_examples, validate_examples
from stream_quality.pipeline import build_optional_coach_report


def example(identifier, kind, example_type):
    return {
        "id": identifier, "kind": kind, "type": example_type,
        "text_ru": "Откройте профиль и выполните следующий шаг.",
        "text_source": "Abre el perfil y completa el siguiente paso.", "language": "es",
        "approved": True, "route_version": "vip-bot-v1" if kind == "cta" else None,
        "source": {"transcript_id": "tr-1", "utterance_ids": ["u1"], "sheet_url": "https://example.test"},
    }


def report_fixture(**changes):
    value = {
        "transcript_id": "tr-facts",
        "kpi": {
            "setup_total": 10, "setup_uncovered": 6, "delivery_total": 3,
            "delivery_full": 1, "delivery_visual_confirmed": 2,
            "delivery_average_gap_seconds": 421,
            "audience_contact": {"max_gap_seconds": 121},
        },
        "interaction": [
            {"id": "call_to_like", "count": 2, "average_gap_seconds": 300},
            {"id": "call_to_subscription", "count": 0, "average_gap_seconds": None},
        ],
        "vip_benefits": [
            {"id": "ai_bot", "count": 4}, {"id": "education", "count": 1},
            {"id": "vip_sessions", "count": 0},
        ],
        "delivery_route_gaps": {"telegram_destination": 2, "required_action": 1},
    }
    value.update(changes)
    return value


def russian_full_html(*, include_example=True):
    lines = [
        "<b>📊 Анализ стрима</b>", "🔴 <b>🎯 CTA — 3 CTA / 10 setup</b>",
        "🟡 <b>Торговые моменты — 10 / 15</b>", "<b>Перевод зрителей в VIP</b>",
        "🔴 <b>Полнота CTA — 1 / 3</b>",
        "<b>Путь в VIP:</b> TikTok-профиль → ссылка/Linktree → Telegram → сообщение VIP-боту → выполнение следующего шага бота.",
    ]
    if include_example:
        lines.append("<blockquote>Откройте профиль и выполните следующий шаг.</blockquote>")
    lines.extend([
        "🔴 <b>Визуальное подтверждение — 2 / 3</b>", "🔴 <b>Общение со зрителями — 1 / 3</b>",
        "🟡 <b>Демонстрация ценности VIP — 2 / 7</b>", "<b>Что исправить на следующем стриме — 5 / 8</b>",
    ])
    return "\n".join(lines)


def copy_variant(language="ru"):
    templates = {
        "cta_cadence": "CTA: {{cta_total}}; интервал {{average_gap}}, цель {{target_gap}}. Сохраняйте ритм.",
        "trading_moments": "Моменты: {{setup_total}} при цели {{setup_target}}. Сохраняйте темп.",
        "cta_completeness": "Полных CTA {{full_cta}} из {{cta_total}}, цель {{target_percent}}. {{canonical_route}}",
        "visual_confirmation": "Показано {{visual_confirmed}} из {{cta_total}}, цель {{target_percent}}.",
        "audience": "Контакт {{audience_gap}} при {{audience_target}}; лайки {{likes_gap}}, подписка {{subscriptions_gap}}, цель {{prompt_target}}.",
        "vip_value": "Категорий {{vip_category_count}} из {{vip_category_total}}, цель {{vip_category_target}}.",
    }
    result = dict(templates)
    result["actions"] = ["Проговаривайте полный маршрут."]
    return result


_COPY_KEYS_FOR_TEST = ("cta_cadence", "trading_moments", "cta_completeness", "visual_confirmation", "audience", "vip_value")


class CoachReportTests(unittest.TestCase):
    def test_fact_pack_exposes_measured_values_kpis_and_final_verdicts(self):
        facts = build_coach_fact_pack(report_fixture())

        observations = facts["observations"]
        self.assertEqual(observations["cta_cadence"]["measured_display"], "7:01")
        self.assertEqual(observations["cta_cadence"]["target_display"], "не более 5:00")
        self.assertEqual(observations["cta_cadence"]["verdict"], "critical")
        self.assertEqual(observations["likes"]["measured_display"], "5:00")
        self.assertEqual(observations["likes"]["verdict"], "good")

    def test_fact_pack_accepts_single_interaction_without_average_gap(self):
        report = report_fixture()
        report["interaction"] = [
            {"id": "call_to_like", "count": 1, "average_gap_seconds": None},
            {"id": "call_to_subscription", "count": 0, "average_gap_seconds": None},
        ]

        facts = build_coach_fact_pack(report)

        self.assertEqual(facts["observations"]["likes"]["measured_display"], "отсутствуют")
        self.assertEqual(facts["statuses"]["likes"], "critical")

    def test_model_copy_payload_contains_reference_and_empty_example_slots_by_default(self):
        facts = build_coach_fact_pack(report_fixture())
        payload = build_coach_copy_payload(facts, ["ru", "es"])

        self.assertIn("style_reference_ru", payload)
        self.assertEqual(payload["examples_by_language"]["ru"]["cta_completeness"], [])
        self.assertEqual(payload["sections"]["cta_cadence"]["verdict"], "critical")
        self.assertEqual(payload["sections"]["cta_completeness"]["verdict"], "critical")
        self.assertIn("spoken route", payload["sections"]["cta_completeness"]["required_meaning"])
        self.assertIn("phone or computer", payload["sections"]["visual_confirmation"]["required_meaning"])

    def test_model_copy_payload_exposes_protected_values_as_named_placeholders(self):
        facts = build_coach_fact_pack(report_fixture())

        payload = build_coach_copy_payload(facts, ["ru"])

        cadence = payload["sections"]["cta_cadence"]
        self.assertEqual(cadence["values"], {
            "cta_total": "3", "average_gap": "7:01", "target_gap": "5:00",
        })
        self.assertEqual(
            cadence["required_placeholders"],
            ["cta_total", "average_gap", "target_gap"],
        )
        setup = payload["sections"]["trading_moments"]
        self.assertEqual(setup["values"], {"setup_total": "10", "setup_target": "15"})
        self.assertEqual(setup["required_placeholders"], ["setup_total", "setup_target"])
        self.assertNotIn("setup_coverage", json.dumps(payload, ensure_ascii=False))
        self.assertNotIn("covered_setup", json.dumps(payload, ensure_ascii=False))

    def test_copy_validator_accepts_hydra_text_wrapper_after_extraction(self):
        facts = build_coach_fact_pack(report_fixture())
        payload = build_coach_copy_payload(facts, ["ru"])
        wrapped = {"text": json.dumps({"variants": {"ru": copy_variant("ru")}}, ensure_ascii=False)}

        raw = hydra_response_text(wrapped)
        result = validate_coach_copy(raw, payload)

        self.assertEqual(result["ru"]["cta_cadence"], copy_variant("ru")["cta_cadence"])

    def test_copy_validator_salvages_root_languages_and_string_action(self):
        facts = build_coach_fact_pack(report_fixture())
        payload = build_coach_copy_payload(facts, ["ru"])
        response = copy_variant("ru")
        response["actions"] = "Исправьте полный маршрут."

        result = validate_coach_copy(json.dumps({"ru": response}, ensure_ascii=False), payload)

        self.assertEqual(result["ru"]["actions"], ["Исправьте полный маршрут."])

    def test_copy_validator_accepts_templates_and_renderer_substitutes_exact_values(self):
        report = report_fixture()
        report["kpi"]["delivery_average_gap_seconds"] = 198
        facts = build_coach_fact_pack(report)
        payload = build_coach_copy_payload(facts, ["ru"])
        response = copy_variant("ru")
        response.update({
            "cta_cadence": "За эфир прозвучало {{cta_total}} CTA: в среднем раз в {{average_gap}} при цели {{target_gap}}. Ритм хороший.",
            "trading_moments": "Создано {{setup_total}} моментов при цели {{setup_target}}. Сохраняйте такой темп.",
            "cta_completeness": "Полный путь прозвучал в {{full_cta}} из {{cta_total}} CTA при цели {{target_percent}}.",
            "visual_confirmation": "Путь показан в {{visual_confirmed}} из {{cta_total}} CTA при цели {{target_percent}}.",
            "audience": "Контакт: {{audience_gap}} при цели {{audience_target}}; лайки: {{likes_gap}}, подписка: {{subscriptions_gap}}, цель {{prompt_target}}.",
            "vip_value": "Раскрыто {{vip_category_count}} категорий из {{vip_category_total}} при цели {{vip_category_target}}.",
        })

        copy = validate_coach_copy(json.dumps({"variants": {"ru": response}}, ensure_ascii=False), payload)
        selected = {key: [] for key in ("trading_cta", "route_cta", "interaction", "vip")}
        rendered = render_coach_variants(facts, {"ru": selected}, copy, ["ru"])["ru"]["html"]

        self.assertIn("За эфир прозвучало 3 CTA: в среднем раз в 3:18 при цели 5:00.", rendered)
        self.assertIn("Создано 10 моментов при цели 15. Сохраняйте такой темп.", rendered)
        self.assertNotIn("без CTA", rendered)
        self.assertNotIn("{{", rendered)

    def test_copy_validator_reports_placeholder_violation_without_replacing_text(self):
        facts = build_coach_fact_pack(report_fixture())
        payload = build_coach_copy_payload(facts, ["ru"])
        response = copy_variant("ru")
        response["cta_cadence"] = "CTA звучали каждые {{average_gap}}, вы заработали {{profit}}."

        result = validate_coach_copy(json.dumps({"variants": {"ru": response}}, ensure_ascii=False), payload)

        self.assertEqual(result["ru"]["cta_cadence"], response["cta_cadence"])
        self.assertEqual(result["ru"]["trading_moments"], response["trading_moments"])
        self.assertEqual(result["ru"]["_validation"]["failed_rules"], ["placeholders"])
        self.assertIn("missing", result["ru"]["_validation"]["details"]["cta_cadence"])

    def test_copy_validator_does_not_create_fallback_text_for_missing_fields(self):
        facts = build_coach_fact_pack(report_fixture())
        payload = build_coach_copy_payload(facts, ["es"])

        result = validate_coach_copy(json.dumps({"variants": {"es": {}}}), payload)

        self.assertEqual(result["es"]["cta_cadence"], "")
        self.assertIn("required_fields", result["es"]["_validation"]["failed_rules"])

    def test_copy_validator_preserves_invalid_action_and_records_violation(self):
        facts = build_coach_fact_pack(report_fixture())
        payload = build_coach_copy_payload(facts, ["ru"])
        response = copy_variant("ru")
        response["actions"] = ["Напоминайте о лайках каждые {{prompt_target}}.", "Показывайте путь на экране."]

        result = validate_coach_copy(json.dumps({"variants": {"ru": response}}, ensure_ascii=False), payload)

        self.assertEqual(result["ru"]["actions"], response["actions"])
        self.assertIn("actions", result["ru"]["_validation"]["failed_rules"])

    def test_payload_gives_model_examples_and_requires_example_placeholder(self):
        facts = build_coach_fact_pack(report_fixture())
        selected = {
            "ru": {
                "trading_cta": [], "route_cta": [example("route-1", "cta", "after_trade_result")],
                "interaction": [example("talk-1", "interaction", "audience_question")], "vip": [],
            }
        }

        payload = build_coach_copy_payload(facts, ["ru"], selected)

        self.assertEqual(payload["examples_by_language"]["ru"]["cta_completeness"][0]["text"], "Откройте профиль и выполните следующий шаг.")
        self.assertEqual(payload["examples_by_language"]["ru"]["cta_completeness"][0]["placeholder"], "example_cta_completeness_1")
        self.assertEqual(payload["examples_by_language"]["ru"]["visual_confirmation"], [])
        self.assertEqual(
            payload["output_contract_by_language"]["ru"]["cta_completeness"]["must_include_placeholders"],
            ["full_cta", "cta_total", "target_percent", "canonical_route", "example_cta_completeness_1"],
        )

    def test_audience_prompt_explains_direction_of_each_weak_interval(self):
        facts = build_coach_fact_pack(report_fixture())

        payload = build_coach_copy_payload(facts, ["ru"])

        meaning = payload["sections"]["audience"]["required_meaning"].lower()
        self.assertIn("likes meet the target", meaning)
        self.assertIn("subscriptions are absent", meaning)
        self.assertIn("shorten the gap", meaning)

    def test_renderer_substitutes_example_placeholder_after_model_response(self):
        facts = build_coach_fact_pack(report_fixture())
        selected = {
            "ru": {
                "trading_cta": [], "route_cta": [example("route-1", "cta", "after_trade_result")],
                "interaction": [], "vip": [],
            }
        }
        payload = build_coach_copy_payload(facts, ["ru"], selected)
        response = copy_variant("ru")
        response["cta_completeness"] = (
            "Полный путь прозвучал в {{full_cta}} из {{cta_total}} CTA при цели {{target_percent}}. "
            "Проговаривайте маршрут полностью. {{canonical_route}} Например:\n{{example_cta_completeness_1}}"
        )
        copy = validate_coach_copy(json.dumps({"variants": {"ru": response}}, ensure_ascii=False), payload)

        rendered = render_coach_variants(facts, selected, copy, ["ru"])["ru"]["html"]

        self.assertLess(rendered.index("Проговаривайте маршрут полностью."), rendered.index("<b>Путь в VIP:</b>"))
        self.assertLess(rendered.index("<b>Путь в VIP:</b>"), rendered.index("Например: <blockquote>Откройте профиль"))
        self.assertNotIn("{{example_", rendered)

    def test_spanish_renderer_localizes_example_intro_even_if_model_uses_russian(self):
        report = report_fixture()
        fact_pack = build_coach_fact_pack(report)
        selected = {
            "ru": {"trading_cta": [], "route_cta": [], "interaction": [], "vip": []},
            "es": {
                "trading_cta": [],
                "route_cta": [{**example("cta-es", "cta", "full_route"), "text": "Abre mi perfil."}],
                "interaction": [],
                "vip": [],
            }
        }
        copy = copy_variant("es")
        copy["cta_completeness"] += " Например: {{example_cta_completeness_1}}"

        rendered = render_coach_variants(
            fact_pack, selected, {"ru": copy_variant("ru"), "es": copy}, ["ru", "es"]
        )["es"]["html"]

        self.assertNotIn("Например:", rendered)
        self.assertIn("Por ejemplo: <blockquote>Abre el perfil y completa el siguiente paso.</blockquote>", rendered)

    def test_many_missing_fields_are_many_violations_not_one_rule(self):
        facts = build_coach_fact_pack(report_fixture())
        payload = build_coach_copy_payload(facts, ["ru"])

        result = validate_coach_copy(json.dumps({"variants": {"ru": {"actions": ["Исправьте маршрут."]}}}), payload)

        self.assertGreater(len(result["ru"]["_validation"]["violations"]), 1)

    def test_renderer_keeps_good_cta_short_and_renders_metrics_deterministically(self):
        report = report_fixture()
        report["kpi"]["delivery_average_gap_seconds"] = 198
        facts = build_coach_fact_pack(report)
        selected = {key: [] for key in ("trading_cta", "route_cta", "interaction", "vip")}
        copy = validate_coach_copy(json.dumps({"variants": {
            "ru": {
                "cta_cadence": "Ритм уверенный, сохраняйте его.",
                "trading_moments": "Сохраняйте этот объём.",
                "cta_completeness": "Доведите приглашение до конкретного действия.",
                "visual_confirmation": "Показывайте путь на экране.",
                "audience": "Чаще обращайтесь к зрителям.",
                "vip_value": "Раскрывайте больше преимуществ.",
                "actions": ["Доведите маршрут до конца."],
            }
        }}), build_coach_copy_payload(facts, ["ru"]))

        html = render_coach_variants(facts, {"ru": selected}, copy, ["ru"])["ru"]["html"]

        self.assertIn("🎯 CTA — 3</b>", html)
        self.assertNotIn("CTA / 10 setup", html)
        self.assertNotIn("<b>Цель:</b>", html)
        self.assertNotIn("отделено от проговаривания", html.lower())

    def test_renderer_action_counter_matches_rendered_actions(self):
        facts = build_coach_fact_pack(report_fixture())
        selected = {key: [] for key in ("trading_cta", "route_cta", "interaction", "vip")}
        copy = {"ru": {**copy_variant("ru"), "actions": ["Первое действие.", "Второе действие.", "Третье действие."]}}

        html = render_coach_variants(facts, {"ru": selected}, copy, ["ru"])["ru"]["html"]

        self.assertIn("<b>Что исправить на следующем стриме — 3 / 8</b>", html)

    def test_bilingual_payload_uses_russian_and_matching_original_example_text(self):
        facts = build_coach_fact_pack(report_fixture())
        selected = select_problem_examples(facts, [
            example("cta-es", "cta", "after_trade_result"),
            {**example("cta-id", "cta", "before_entry_or_signal"), "language": "id", "text_source": "Buka profil dan ikuti langkah berikutnya."},
        ])

        payload = build_coach_generation_payload(facts, selected, ["ru", "es"])

        self.assertEqual(payload["output_languages"], ["ru", "es"])
        ru_examples = [item for section in payload["variants"]["ru"]["sections"] for item in section.get("examples", [])]
        es_examples = [item for section in payload["variants"]["es"]["sections"] for item in section.get("examples", [])]
        self.assertTrue(any(item["text"] == "Откройте профиль и выполните следующий шаг." for item in ru_examples))
        self.assertTrue(any(item["text"] == "Abre el perfil y completa el siguiente paso." for item in es_examples))
        self.assertFalse(any(item["id"] == "cta-id" for item in es_examples))
        self.assertEqual(
            payload["variants"]["es"]["required_example_ids"],
            [item["id"] for section in payload["variants"]["es"]["sections"] for item in section["examples"]],
        )

    def test_original_variant_omits_examples_when_library_has_no_matching_language(self):
        facts = build_coach_fact_pack(report_fixture())
        selected = select_problem_examples(facts, [
            {**example("cta-id", "cta", "after_trade_result"), "language": "id", "text_source": "Buka profil."},
        ])

        payload = build_coach_generation_payload(facts, selected, ["ru", "es"])

        es_examples = [item for section in payload["variants"]["es"]["sections"] for item in section.get("examples", [])]
        self.assertEqual(es_examples, [])

    def test_source_example_drops_transcript_speaker_label(self):
        facts = build_coach_fact_pack(report_fixture())
        source = {
            **example("cta-es", "cta", "after_trade_result"),
            "text_source": "Speaker 1: Abre el perfil y completa el siguiente paso.",
        }
        selected = {"trading_cta": [], "route_cta": [source], "interaction": [], "vip": []}

        payload = build_coach_generation_payload(facts, selected, ["es"])

        examples = [item for section in payload["variants"]["es"]["sections"] for item in section.get("examples", [])]
        self.assertEqual(examples[0]["text"], "Abre el perfil y completa el siguiente paso.")

    def test_russian_stream_builds_only_russian_variant(self):
        facts = build_coach_fact_pack(report_fixture())
        payload = build_coach_generation_payload(facts, {key: [] for key in ("trading_cta", "route_cta", "interaction", "vip")}, ["ru"])
        self.assertEqual(list(payload["variants"]), ["ru"])
        self.assertIn("style_reference_ru", payload)
        self.assertIn("<b>📊 Анализ стрима</b>", payload["style_reference_ru"])

    def test_model_json_key_order_does_not_change_variant_order(self):
        facts = build_coach_fact_pack(report_fixture())
        payload = build_coach_generation_payload(facts, {key: [] for key in ("trading_cta", "route_cta", "interaction", "vip")}, ["ru", "es"])
        ru_headings = "\n".join([*payload["variants"]["ru"]["locked_headings_html"], payload["variants"]["ru"]["locked_route_html"]])
        es_headings = "\n".join([*payload["variants"]["es"]["locked_headings_html"], payload["variants"]["es"]["locked_route_html"]])
        raw = json.dumps({"variants": {"es": {"html": es_headings}, "ru": {"html": ru_headings}}}, ensure_ascii=False)
        self.assertEqual(list(validate_coach_variants(raw, payload)), ["ru", "es"])

    def test_validator_normalizes_model_break_tags_to_newlines(self):
        facts = build_coach_fact_pack(report_fixture())
        payload = build_coach_generation_payload(
            facts,
            {key: [] for key in ("trading_cta", "route_cta", "interaction", "vip")},
            ["ru"],
        )
        contract = payload["variants"]["ru"]
        rendered = "<br>".join([
            *contract["locked_headings_html"][:3],
            contract["locked_headings_html"][3] + "<br/>" + contract["locked_headings_html"][4],
            contract["locked_route_html"],
            "<br />".join(contract["locked_headings_html"][5:]),
        ])
        raw = json.dumps({"variants": {"ru": {"html": rendered}}}, ensure_ascii=False)

        result = validate_coach_variants(raw, payload)

        self.assertNotIn("<br", result["ru"]["html"].lower())
        self.assertIn("\n", result["ru"]["html"])

    def test_payload_locks_canonical_route_and_validator_requires_it(self):
        facts = build_coach_fact_pack(report_fixture())
        payload = build_coach_generation_payload(facts, {key: [] for key in ("trading_cta", "route_cta", "interaction", "vip")}, ["ru"])
        contract = payload["variants"]["ru"]
        self.assertEqual(
            contract["locked_route_html"],
            "<b>Путь в VIP:</b> TikTok-профиль → ссылка/Linktree → Telegram → сообщение VIP-боту → выполнение следующего шага бота.",
        )
        self.assertIn("cta_completeness", payload["section_rules"])
        rendered = "\n".join(contract["locked_headings_html"])
        with self.assertRaisesRegex(Exception, "route"):
            validate_coach_variants(json.dumps({"variants": {"ru": {"html": rendered}}}, ensure_ascii=False), payload)

    def test_healthy_stream_uses_preservation_heading(self):
        healthy = report_fixture(kpi={
            "setup_total": 15, "setup_uncovered": 0, "delivery_total": 15,
            "delivery_full": 15, "delivery_visual_confirmed": 15,
            "delivery_average_gap_seconds": 300, "audience_contact": {"max_gap_seconds": 120},
        }, interaction=[
            {"id": "call_to_like", "count": 5, "average_gap_seconds": 300},
            {"id": "call_to_subscription", "count": 5, "average_gap_seconds": 300},
        ], vip_benefits=[{"id": f"benefit-{index}", "count": 1} for index in range(4)])
        facts = build_coach_fact_pack(healthy)
        payload = build_coach_generation_payload(facts, {key: [] for key in ("trading_cta", "route_cta", "interaction", "vip")}, ["ru"])
        self.assertIn("Что сохранить на следующем стриме — 2 / 8", payload["variants"]["ru"]["locked_headings_html"][-1])

    def test_spanish_report_is_generated_in_one_call_and_persists_two_variants(self):
        ru, es = copy_variant("ru"), copy_variant("es")
        ru["cta_completeness"] += " Например: {{example_cta_completeness_1}}"
        es["cta_completeness"] += " Por ejemplo: {{example_cta_completeness_1}}"
        response = {"variants": {"ru": ru, "es": es}}
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            (output / "manager_report.json").write_text(json.dumps(report_fixture()), encoding="utf-8")
            (output / "transcript.json").write_text(json.dumps({"utterances": [{"id": "u1", "text": "Bienvenidos al directo."}]}), encoding="utf-8")
            with patch("stream_quality.coach_report.detect_transcript_language", return_value={"language": "es", "confidence": .99, "source": "language_detector", "sample_characters": 300}), patch("stream_quality.coach_report.load_approved_examples", return_value=[example("cta-es", "cta", "after_trade_result")]), patch("stream_quality.coach_report.call_agy_text", return_value=(json.dumps(response), {"provider": "agy"})) as agy, patch("stream_quality.coach_report.call_hydra") as deepseek:
                result = build_coach_report(output)

        self.assertEqual(result["schema_version"], 3)
        self.assertEqual(result["detected_language"]["language"], "es")
        self.assertEqual(list(result["variants"]), ["ru", "es"])
        self.assertIn("Откройте профиль", result["variants"]["ru"]["html"])
        self.assertIn("Abre el perfil", result["variants"]["es"]["html"])
        agy.assert_called_once()
        deepseek.assert_not_called()

    def test_provider_failure_after_retry_raises_without_template_variants(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            (output / "manager_report.json").write_text(json.dumps(report_fixture()), encoding="utf-8")
            (output / "transcript.json").write_text(json.dumps({"utterances": [{"id": "u1", "text": "Bienvenidos al directo."}]}), encoding="utf-8")
            with patch("stream_quality.coach_report.detect_transcript_language", return_value={"language": "es", "confidence": .99, "source": "language_detector", "sample_characters": 300}), patch("stream_quality.coach_report.call_agy_text", side_effect=RuntimeError("agy down")), patch("stream_quality.coach_report.call_hydra", side_effect=RuntimeError("deepseek down")) as deepseek:
                with self.assertRaisesRegex(Exception, "after one retry"):
                    build_coach_report(output)
        deepseek.assert_called_once()

    def test_chunker_keeps_section_heading_with_its_first_paragraph(self):
        html = "<b>Раздел A</b>\n\n" + ("Первый абзац. " * 120) + "\n\n<b>Раздел B</b>\n\n" + ("Второй абзац. " * 220)
        chunks = coach_chunks(html)
        self.assertGreaterEqual(len(chunks), 2)
        self.assertIn("Раздел A", chunks[0])
        self.assertIn("Первый абзац", chunks[0])
        self.assertTrue(any("Раздел B" in chunk and "Второй абзац" in chunk for chunk in chunks))
    def test_fact_pack_uses_independent_statuses_and_only_active_aspects(self):
        facts = build_coach_fact_pack(report_fixture())

        self.assertEqual(facts["statuses"], {
            "cta_cadence": "critical",
            "vip_route": "critical", "visual_proof": "critical",
            "audience_contact": "attention", "likes": "good",
            "subscriptions": "critical", "vip_value": "attention",
        })
        self.assertNotIn("setup_used", facts["facts"])
        self.assertNotIn("setup_uncovered", facts["facts"])
        self.assertNotIn("setup_utilization", facts["observations"])
        self.assertEqual(facts["facts"]["missing_route_stages"], ["telegram_destination", "required_action"])
        self.assertEqual(facts["active_aspects"], [
            "vip_route", "cta_cadence", "visual_proof",
            "audience_contact", "subscriptions", "vip_value",
        ])

    def test_problem_examples_are_selected_only_for_active_matching_aspects(self):
        examples = [
            example("cta-result", "cta", "after_trade_result"),
            example("cta-entry", "cta", "before_entry_or_signal"),
            example("like", "interaction", "like_prompt"),
            example("subscription", "interaction", "subscription_prompt"),
            example("vip-education", "vip", "education"),
            example("vip-community", "vip", "trader_community"),
        ]
        facts = {
            "transcript_id": "tr-selection",
            "statuses": {"vip_route": "critical", "likes": "good", "subscriptions": "critical", "vip_value": "attention"},
            "facts": {"underused_vip_categories": ["education", "trader_community"]},
            "active_aspects": ["vip_route", "subscriptions", "vip_value"],
        }

        selected = select_problem_examples(facts, examples)

        self.assertEqual(len(selected["route_cta"]), 1)
        self.assertIn(selected["route_cta"][0]["id"], {"cta-result", "cta-entry"})
        self.assertEqual(selected["trading_cta"], [])
        self.assertEqual([item["id"] for item in selected["interaction"]], ["subscription"])
        self.assertEqual(len(selected["vip"]), 1)
        self.assertIn(selected["vip"][0]["id"], {"vip-education", "vip-community"})

    def test_cta_completeness_always_selects_an_approved_route_example(self):
        facts = {
            "transcript_id": "tr-healthy-route",
            "statuses": {"vip_route": "good", "visual_proof": "good"},
            "facts": {"underused_vip_categories": []},
            "active_aspects": [],
        }
        selected = select_problem_examples(facts, [example("cta-route", "cta", "after_trade_result")])
        self.assertEqual([item["id"] for item in selected["route_cta"]], ["cta-route"])

    def test_language_validator_rejects_new_numeric_claim_and_unknown_action_code(self):
        facts = {"active_aspects": ["vip_route"]}
        with self.assertRaisesRegex(Exception, "numeric"):
            validate_coach_language(json.dumps({
                "setup_comment": "", "vip_conversion_comment": "Повторяйте 5 шагов.",
                "audience_comment": "", "vip_value_comment": "",
                "next_actions": [{"code": "vip_route", "text": "Делайте это всегда."}],
            }), facts)
        with self.assertRaisesRegex(Exception, "invalid action"):
            validate_coach_language(json.dumps({
                "setup_comment": "", "vip_conversion_comment": "Объясняйте путь без пропусков.",
                "audience_comment": "", "vip_value_comment": "",
                "next_actions": [{"code": "other", "text": "Делайте это всегда."}],
            }), facts)

    def test_language_validator_accepts_retention_actions_for_healthy_stream(self):
        language = validate_coach_language(json.dumps({
            "setup_comment": "", "vip_conversion_comment": "", "audience_comment": "", "vip_value_comment": "",
            "next_actions": [
                {"code": "retain_cta", "text": "Сохраняйте понятный ритм CTA."},
                {"code": "retain_audience", "text": "Сохраняйте живой контакт с аудиторией."},
            ],
        }), {"active_aspects": []})
        self.assertEqual([item["code"] for item in language["next_actions"]], ["retain_cta", "retain_audience"])

    def test_invalid_example_library_does_not_block_coach_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            (output / "manager_report.json").write_text(json.dumps(report_fixture()), encoding="utf-8")
            response = {"variants": {"ru": copy_variant("ru")}}
            with patch("stream_quality.coach_report.load_approved_examples", side_effect=RuntimeError("bad library")), patch("stream_quality.coach_report.call_agy_text", return_value=(json.dumps(response), {"provider": "agy"})) as agy, patch("stream_quality.coach_report.call_hydra") as deepseek:
                result = build_coach_report(output)
        self.assertEqual(result["generation_mode"], "agy")
        self.assertTrue(result["chunks"])
        agy.assert_called_once()
        deepseek.assert_not_called()

    def test_existing_report_keeps_selected_examples_when_library_changes(self):
        preserved = {"trading_cta": [example("kept-cta", "cta", "after_trade_result")], "route_cta": [], "interaction": [], "vip": []}
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            (output / "manager_report.json").write_text(json.dumps(report_fixture()), encoding="utf-8")
            (output / "coach_report.json").write_text(json.dumps({
                "schema_version": 3, "transcript_id": "tr-facts", "selected_examples_by_language": {"ru": preserved},
                "selected_example_ids": {"ru": ["kept-cta"]}, "library_sha256": "old",
            }), encoding="utf-8")
            response = copy_variant("ru")
            response["trading_moments"] += " Например: {{example_trading_moments_1}}"
            with patch("stream_quality.coach_report.load_approved_examples", side_effect=RuntimeError("new library unavailable")), patch("stream_quality.coach_report.call_agy_text", return_value=(json.dumps({"variants": {"ru": response}}), {"provider": "agy"})):
                result = build_coach_report(output)
        self.assertEqual(result["selected_example_ids"], {"ru": ["kept-cta"]})

    def test_agy_generates_copy_without_deepseek_fallback(self):
        response = {"variants": {"ru": copy_variant("ru")}}
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            (output / "manager_report.json").write_text(json.dumps(report_fixture()), encoding="utf-8")
            with patch("stream_quality.coach_report.load_approved_examples", return_value=[]), patch("stream_quality.coach_report.call_agy_text", return_value=(json.dumps(response), {"provider": "agy"})), patch("stream_quality.coach_report.call_hydra") as deepseek:
                result = build_coach_report(output)
        self.assertEqual(result["generation_mode"], "agy")
        self.assertTrue(result["chunks"])
        self.assertEqual(result["copy_validation"]["ru"]["failed_rules"], [])
        deepseek.assert_not_called()

    def test_deepseek_is_used_only_after_agy_failure(self):
        response = {"variants": {"ru": copy_variant("ru")}}
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            (output / "manager_report.json").write_text(json.dumps(report_fixture()), encoding="utf-8")
            with patch("stream_quality.coach_report.load_approved_examples", return_value=[]), patch("stream_quality.coach_report.call_agy_text", side_effect=RuntimeError("agy unavailable")) as agy, patch("stream_quality.coach_report.call_hydra", return_value=(response, {"provider": "hydraai"})) as deepseek:
                result = build_coach_report(output)
        self.assertEqual(agy.call_count, 2)
        deepseek.assert_called_once()
        self.assertEqual(result["generation_mode"], "deepseek_fallback")
        self.assertIn("agy unavailable", result["agy"]["error"])

    def test_generation_retries_once_after_validation_failure(self):
        invalid = copy_variant("ru")
        invalid["cta_cadence"] = "Ритм хороший."
        valid = copy_variant("ru")
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            (output / "manager_report.json").write_text(json.dumps(report_fixture()), encoding="utf-8")
            with patch("stream_quality.coach_report.load_approved_examples", return_value=[]), patch(
                "stream_quality.coach_report.call_agy_text",
                side_effect=[(json.dumps({"variants": {"ru": invalid}}), {"attempt": 1}), (json.dumps({"variants": {"ru": valid}}), {"attempt": 1})],
            ) as agy, patch("stream_quality.coach_report.call_hydra") as deepseek:
                result = build_coach_report(output)

        self.assertEqual(agy.call_count, 2)
        deepseek.assert_not_called()
        self.assertEqual(result["agy"]["attempts"], 2)
        self.assertEqual(result["copy_validation"]["ru"]["failed_rules"], [])

    def test_second_response_with_one_failed_rule_is_sent_without_fallback_copy(self):
        invalid = copy_variant("ru")
        invalid["cta_cadence"] = "Ритм хороший, сохраняйте его."
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            (output / "manager_report.json").write_text(json.dumps(report_fixture()), encoding="utf-8")
            with patch("stream_quality.coach_report.load_approved_examples", return_value=[]), patch(
                "stream_quality.coach_report.call_agy_text",
                side_effect=[(json.dumps({"variants": {"ru": invalid}}), {"attempt": 1}), (json.dumps({"variants": {"ru": invalid}}), {"attempt": 1})],
            ):
                result = build_coach_report(output)

        self.assertEqual(result["copy_validation"]["ru"]["failed_rules"], ["placeholders"])
        self.assertIn("Ритм хороший, сохраняйте его.", result["html"])
        self.assertNotIn("За эфир прозвучало", result["html"])

    def test_generation_failure_never_creates_template_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            (output / "manager_report.json").write_text(json.dumps(report_fixture()), encoding="utf-8")
            with patch("stream_quality.coach_report.call_agy_text", side_effect=RuntimeError("agy down")), patch("stream_quality.coach_report.call_hydra", side_effect=RuntimeError("deepseek down")):
                with self.assertRaisesRegex(Exception, "after one retry"):
                    build_coach_report(output)
            artifact = json.loads((output / "coach_report.json").read_text(encoding="utf-8"))
        self.assertEqual(artifact["state"], "language_generation")
        self.assertEqual(artifact["variants"], {})

    def test_optional_coach_failure_is_persisted_without_raising(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            with patch("stream_quality.pipeline.build_coach_report", side_effect=RuntimeError("providers down")):
                result = build_optional_coach_report(output)
            artifact = json.loads((output / "coach_report.json").read_text(encoding="utf-8"))

        self.assertEqual(result["state"], "failed")
        self.assertIn("providers down", result["generation_error"])
        self.assertEqual(artifact, result)

    def test_cta_phrase_keeps_route_but_drops_unrelated_utterance_text(self):
        phrase = extract_candidate_phrase([
            "Там вы найдете шаги по ссылке в профиле. На данный момент у нас один плюсовой вход.",
            "Заходите в профиль, нажимаете на ссылку и пишите, чтобы получить доступ в сообщество.",
            "В Telegram нажимаете Start и выполняете шаги бота.",
        ], kind="cta", example_type="after_trade_result")
        self.assertIn("профиль", phrase)
        self.assertIn("Telegram", phrase)
        self.assertNotIn("один плюсовой вход", phrase)

    def test_library_requires_source_and_vip_bot_route(self):
        item = example("cta-1", "cta", "after_trade_result")
        self.assertEqual(validate_examples({"schema_version": 1, "examples": [item]})[0]["id"], "cta-1")
        item["route_version"] = "old"
        with self.assertRaisesRegex(Exception, "route_version"):
            validate_examples({"schema_version": 1, "examples": [item]})

    def test_selection_has_two_distinct_types(self):
        import random
        items = [example("cta-1", "cta", "after_trade_result"), example("cta-2", "cta", "before_entry_or_signal")]
        selected = select_examples(items, kind="cta", rng=random.Random(1))
        self.assertEqual(len(selected), 2)
        self.assertEqual(len({item["type"] for item in selected}), 2)


if __name__ == "__main__":
    unittest.main()
