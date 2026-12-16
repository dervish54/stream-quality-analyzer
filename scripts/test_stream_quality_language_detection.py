import unittest

from stream_quality.language_detection import detect_transcript_language


def transcript(*texts: str) -> dict:
    return {"utterances": [{"id": f"u{index:04d}", "text": text} for index, text in enumerate(texts, 1)]}


class StreamQualityLanguageDetectionTests(unittest.TestCase):
    def test_detects_spanish_from_original_utterances(self):
        result = detect_transcript_language(transcript(*([
            "Bienvenidos a la transmisión, hoy vamos a revisar el mercado y responder sus preguntas.",
            "Recuerden entrar a mi perfil para encontrar toda la información de la comunidad.",
        ] * 8)))
        self.assertEqual(result["language"], "es")
        self.assertGreaterEqual(result["confidence"], 0.70)

    def test_detects_indonesian_from_original_utterances(self):
        result = detect_transcript_language(transcript(*([
            "Selamat datang semuanya, hari ini kita akan belajar trading dan melihat pergerakan pasar.",
            "Silakan tulis pertanyaan kalian di komentar dan ikuti langkah berikutnya.",
        ] * 8)))
        self.assertEqual(result["language"], "id")
        self.assertGreaterEqual(result["confidence"], 0.70)

    def test_detects_russian_without_needing_a_second_variant(self):
        result = detect_transcript_language(transcript(*([
            "Добро пожаловать на эфир, сегодня разбираем рынок и отвечаем на ваши вопросы.",
            "Напишите в комментариях, какие валютные пары вам интересны.",
        ] * 8)))
        self.assertEqual(result["language"], "ru")

    def test_returns_unknown_for_insufficient_text(self):
        result = detect_transcript_language(transcript("Да", "Окей", "VIP"))
        self.assertIsNone(result["language"])
        self.assertEqual(result["source"], "insufficient_text")

    def test_bounds_the_detection_sample(self):
        result = detect_transcript_language(transcript("Esta es una explicación detallada del mercado. " * 2000))
        self.assertLessEqual(result["sample_characters"], 12000)

    def test_prefers_original_raw_text_over_normalized_text(self):
        value = {"utterances": [{
            "id": f"u{index:04d}",
            "text": "Добро пожаловать, сейчас разберём рынок и ответим на вопросы.",
            "raw_text": "Bienvenidos, ahora analizaremos el mercado y responderemos sus preguntas.",
        } for index in range(1, 12)]}
        self.assertEqual(detect_transcript_language(value)["language"], "es")


if __name__ == "__main__":
    unittest.main()
