import unittest

from jarvis.core.fast_path import KNOWN_FOLDERS, KNOWN_WEBSITES, route_fast_path


class FastPathRouterTests(unittest.TestCase):
    # --- 1. Time ---

    def test_time_routes(self) -> None:
        phrases = [
            "what time is it",
            "what time is it?",
            "what time is it right now",
            "what's the time",
            "what is the current time",
            "current time",
            "tell me the time",
            "tell me the current time",
            "check the current time",
        ]
        for phrase in phrases:
            with self.subTest(phrase=phrase):
                self.assertEqual(route_fast_path(phrase), ("get_current_time", {}))

    # --- 2. Weather ---

    def test_weather_no_city(self) -> None:
        phrases = [
            "what's the weather",
            "what is the weather?",
            "what's the weather like today",
            "weather",
            "current weather",
            "check the weather",
            "show me the weather right now",
        ]
        for phrase in phrases:
            with self.subTest(phrase=phrase):
                self.assertEqual(route_fast_path(phrase), ("get_weather", {}))

    def test_weather_with_city(self) -> None:
        cases = [
            ("what's the weather in Tokyo", "Tokyo"),
            ("what is the weather in New York?", "New York"),
            ("weather in London", "London"),
            ("weather in San Francisco today", "San Francisco"),
            ("check the weather in St. Louis", "St. Louis"),
            ("what's the weather like in Bengaluru right now", "Bengaluru"),
            ("show me the weather for Paris", "Paris"),
        ]
        for phrase, expected_city in cases:
            with self.subTest(phrase=phrase):
                self.assertEqual(
                    route_fast_path(phrase),
                    ("get_weather", {"city": expected_city}),
                )

    # --- 3. PC status ---

    def test_pc_status_routes(self) -> None:
        phrases = [
            "check pc status",
            "check my pc status",
            "pc status",
            "system status",
            "show my computer status",
            "cpu/ram status",
            "cpu and ram status",
            "check cpu usage",
            "ram status",
            "my memory usage",
        ]
        for phrase in phrases:
            with self.subTest(phrase=phrase):
                self.assertEqual(route_fast_path(phrase), ("pc_control", {"action": "status"}))

    # --- 4. Open folder / website / app ---

    def test_open_folder_routes(self) -> None:
        cases = [
            ("open downloads folder", "downloads"),
            ("open the downloads folder", "downloads"),
            ("open my documents folder", "documents"),
            ("open the jarvis folder", "jarvis"),
            ("open folder desktop", "desktop"),
            ("show my pictures folder", "pictures"),
            ("open downloads", "downloads"),
            ("open desktop", "desktop"),
            ("open documents", "documents"),
            ("open pictures", "pictures"),
        ]
        for phrase, expected in cases:
            with self.subTest(phrase=phrase):
                self.assertEqual(route_fast_path(phrase), ("open_folder", {"folder_name": expected}))

    def test_open_website_routes(self) -> None:
        cases = [
            ("open github", "github"),
            ("open youtube", "youtube"),
            ("open gmail", "gmail"),
            ("open google", "google"),
            ("open chatgpt", "chatgpt"),
            ("open wikipedia", "wikipedia"),
            ("open elevenlabs", "elevenlabs"),
            ("open calendar", "calendar"),
            ("open google calendar", "calendar"),
            ("open website github", "github"),
            ("open the website youtube", "youtube"),
            ("go to site reddit", "reddit"),
            ("open github website", "github"),
        ]
        for phrase, expected in cases:
            with self.subTest(phrase=phrase):
                self.assertEqual(route_fast_path(phrase), ("open_website", {"site_name": expected}))

    def test_open_app_routes(self) -> None:
        cases = [
            ("open chrome", "chrome"),
            ("open notepad", "notepad"),
            ("open calculator", "calculator"),
            ("launch spotify", "spotify"),
            ("open vscode", "vscode"),
            ("open vs code", "vscode"),
            ("open visual studio code", "vscode"),
            ("open file explorer", "file_explorer"),
            ("open snipping tool", "snipping_tool"),
            ("open the calculator", "calculator"),
        ]
        for phrase, expected in cases:
            with self.subTest(phrase=phrase):
                self.assertEqual(route_fast_path(phrase), ("open_app", {"app_name": expected}))

    # --- 5. Volume & Mute ---

    def test_volume_routes_and_safety(self) -> None:
        cases = [
            ("set volume to 50", 50),
            ("set volume 30%", 30),
            ("set the volume to 75 percent", 75),
            ("turn volume to 20", 20),
            ("volume 0", 0),
            ("volume 85%", 85),
            ("set volume to 95 percent", 95),
            ("set volume to 100", 100),
        ]
        for phrase, expected_level in cases:
            with self.subTest(phrase=phrase):
                result = route_fast_path(phrase)
                self.assertEqual(
                    result,
                    ("pc_control", {"action": "set_volume", "level": expected_level, "confirm": False}),
                )
                assert result is not None
                self.assertIs(result[1]["confirm"], False)

    def test_volume_rejects_out_of_range_and_confirm_bypass(self) -> None:
        for phrase in [
            "set volume to 101",
            "volume 999",
            "set volume to -10",
            "set volume to 95 confirm",
            "volume 90 confirmed",
        ]:
            with self.subTest(phrase=phrase):
                self.assertIsNone(route_fast_path(phrase))

    def test_mute_unmute_routes(self) -> None:
        for phrase in ["mute", "mute pc", "mute my pc", "mute the audio", "mute sound", "mute my volume"]:
            with self.subTest(phrase=phrase):
                self.assertEqual(route_fast_path(phrase), ("pc_control", {"action": "mute"}))

        for phrase in ["unmute", "unmute pc", "unmute my pc", "unmute the audio", "unmute sound"]:
            with self.subTest(phrase=phrase):
                self.assertEqual(route_fast_path(phrase), ("pc_control", {"action": "unmute"}))

    # --- 6. Media ---

    def test_media_routes(self) -> None:
        for phrase in [
            "pause music",
            "pause the music",
            "play music",
            "play the media",
            "resume my music",
            "toggle playback",
            "play/pause music",
        ]:
            with self.subTest(phrase=phrase):
                self.assertEqual(route_fast_path(phrase), ("pc_control", {"action": "media_play_pause"}))

        for phrase in ["next track", "next song", "skip track", "skip this song", "play next song", "go to the next track"]:
            with self.subTest(phrase=phrase):
                self.assertEqual(route_fast_path(phrase), ("pc_control", {"action": "media_next"}))

        for phrase in ["previous track", "previous song", "prev track", "last song", "go back to the previous track"]:
            with self.subTest(phrase=phrase):
                self.assertEqual(route_fast_path(phrase), ("pc_control", {"action": "media_prev"}))

    # --- 7. Coding mode ---

    def test_coding_mode_routes(self) -> None:
        for phrase in [
            "start coding mode",
            "enter coding mode",
            "launch coding mode",
            "enable coding mode",
            "activate coding mode",
            "open coding mode",
            "coding mode",
        ]:
            with self.subTest(phrase=phrase):
                self.assertEqual(route_fast_path(phrase), ("pc_control", {"action": "coding_mode"}))

    # --- 8. Lock screen (safety gate) ---

    def test_lock_screen_always_unconfirmed(self) -> None:
        for phrase in [
            "lock pc",
            "lock my pc",
            "lock the screen",
            "lock screen",
            "lock my computer",
            "lock workstation",
        ]:
            with self.subTest(phrase=phrase):
                result = route_fast_path(phrase)
                self.assertEqual(result, ("pc_control", {"action": "lock_screen", "confirm": False}))
                assert result is not None
                self.assertIs(result[1]["confirm"], False)

    def test_lock_screen_rejects_confirm_bypass(self) -> None:
        for phrase in ["lock my pc confirm", "lock screen yes", "lock my pc immediately confirm"]:
            with self.subTest(phrase=phrase):
                self.assertIsNone(route_fast_path(phrase))

    # --- 9. Schedule / Calendar ---

    def test_schedule_and_calendar_routes(self) -> None:
        for phrase in [
            "what's my schedule",
            "what is on my schedule",
            "show my schedule",
            "check my schedule",
            "show me my tasks",
        ]:
            with self.subTest(phrase=phrase):
                self.assertEqual(route_fast_path(phrase), ("get_schedule", {}))

        for phrase in [
            "show my calendar",
            "show me my calendar",
            "check my calendar",
            "what's on my calendar",
            "show my upcoming calendar events",
        ]:
            with self.subTest(phrase=phrase):
                self.assertEqual(route_fast_path(phrase), ("get_calendar_events", {"days_ahead": 7}))

    # --- 10. Clipboard & Screen vision ---

    def test_clipboard_and_screen_routes(self) -> None:
        for phrase in [
            "read my clipboard",
            "read clipboard",
            "what's on my clipboard",
            "show me my clipboard",
            "check my clipboard",
        ]:
            with self.subTest(phrase=phrase):
                self.assertEqual(route_fast_path(phrase), ("read_clipboard", {}))

        for phrase in [
            "debug my clipboard",
            "debug clipboard",
            "debug what's on my clipboard",
            "explain my clipboard",
            "fix my clipboard",
        ]:
            with self.subTest(phrase=phrase):
                self.assertEqual(route_fast_path(phrase), ("read_clipboard", {"debug": True}))

        for phrase in [
            "what's on my screen",
            "what is on my screen?",
            "look at my screen",
            "check my screen",
            "describe my screen",
        ]:
            with self.subTest(phrase=phrase):
                self.assertEqual(route_fast_path(phrase), ("ask_screen", {"question": "What is on my screen?"}))

    # --- Prefixes, case insensitivity, polite wrappers ---

    def test_wake_prefix_case_and_punctuation(self) -> None:
        cases = [
            ("Jarvis, what time is it?", ("get_current_time", {})),
            ("Hey Jarvis, what's the weather in Berlin?", ("get_weather", {"city": "Berlin"})),
            ("OK JARVIS: SET VOLUME TO 60%", ("pc_control", {"action": "set_volume", "level": 60, "confirm": False})),
            ("Hi Jarvis - open GitHub, please!", ("open_website", {"site_name": "github"})),
            ("Jarvis please lock my PC.", ("pc_control", {"action": "lock_screen", "confirm": False})),
            ("  hey   jarvis,   check   my   PC   status  ", ("pc_control", {"action": "status"})),
            ("JARVIS, START CODING MODE!", ("pc_control", {"action": "coding_mode"})),
        ]
        for phrase, expected in cases:
            with self.subTest(phrase=phrase):
                self.assertEqual(route_fast_path(phrase), expected)

    # --- Non-matching / complex / conversational fallthrough ---

    def test_complex_and_ambiguous_queries_return_none(self) -> None:
        non_matches = [
            "",
            "   ",
            "Jarvis",
            "Hey Jarvis!",
            "what time is it in Tokyo?",
            "what time is my dentist appointment?",
            "what's the weather in London and Paris?",
            "what's the weather going to be like next weekend in Paris?",
            "why is the weather so hot today?",
            "open chrome and spotify",
            "open a new tab and search for Python",
            "open chrome with my work profile",
            "play Bohemian Rhapsody",
            "play some jazz on spotify",
            "add a meeting to my calendar tomorrow at 3pm",
            "delete my dentist event from calendar",
            "remember that my favorite color is blue",
            "can you explain how neural networks work?",
            "how do I configure coding mode?",
            "exit coding mode",
            "turn the volume up a little bit",
            "set volume to 50 and lock my pc",
        ]
        for phrase in non_matches:
            with self.subTest(phrase=phrase):
                self.assertIsNone(route_fast_path(phrase))

    def test_exported_constants(self) -> None:
        self.assertIn("github", KNOWN_WEBSITES)
        self.assertIn("downloads", KNOWN_FOLDERS)


if __name__ == "__main__":
    unittest.main()
