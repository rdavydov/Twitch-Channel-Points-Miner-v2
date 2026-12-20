# -*- coding: utf-8 -*-

import importlib
import json
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import requests

from TwitchChannelPointsMiner import TwitchChannelPointsMiner
from TwitchChannelPointsMiner.classes.entities.Streamer import (
    Streamer,
    StreamerSettings,
)
from TwitchChannelPointsMiner.classes.Exceptions import (
    StreamerDoesNotExistException,
    StreamerIsOfflineException,
)
from TwitchChannelPointsMiner.classes.Settings import Priority, Settings
from TwitchChannelPointsMiner.classes.Twitch import (
    PLAYBACK_TOKEN_REFRESH_MARGIN,
    SPADE_URL_TTL,
    Twitch,
)
from TwitchChannelPointsMiner.logger import LoggerSettings


def _make_twitch() -> Twitch:
    twitch = Twitch("testuser", "test-agent")
    fake_login = MagicMock()
    fake_login.get_auth_token.return_value = "fake-token"
    fake_login.get_user_id.return_value = "12345"
    twitch.twitch_login = fake_login
    return twitch


def _make_online_streamer(username: str = "streamer1") -> Streamer:
    settings = StreamerSettings()
    settings.default()
    streamer = Streamer(username, settings=settings)
    streamer.is_online = True
    streamer.online_at = 0
    streamer.stream.spade_url = "https://spade.twitch.tv/track"
    streamer.stream._Stream__last_update = 10**12
    return streamer


def _make_token_response(signature: str, expires: float) -> dict:
    return {
        "data": {
            "streamPlaybackAccessToken": {
                "signature": signature,
                "value": json.dumps({"expires": expires}),
            }
        }
    }


class TestPerformanceImprovements(unittest.TestCase):
    def test_check_streamer_online_offline_skips_spade_url(self):
        twitch = _make_twitch()
        streamer = Streamer("offline_user", settings=StreamerSettings())
        streamer.settings.default()
        streamer.is_online = False

        with patch.object(Settings, "logger", LoggerSettings(save=False)):
            with patch.object(
                Twitch, "update_stream", side_effect=StreamerIsOfflineException
            ):
                with patch.object(Twitch, "get_spade_url") as mock_spade:
                    twitch.check_streamer_online(streamer)

        mock_spade.assert_not_called()
        self.assertFalse(streamer.is_online)

    def test_get_spade_url_caches_globally_and_refetches_after_ttl(self):
        twitch = _make_twitch()
        streamer_a = Streamer("alpha", settings=StreamerSettings())
        streamer_b = Streamer("beta", settings=StreamerSettings())

        html_resp = MagicMock(
            status_code=200,
            text='<script src="https://assets.twitch.tv/config/settings.123.js"></script>',
        )
        js_resp_1 = MagicMock(
            status_code=200,
            text='{"spade_url":"https://spade1.twitch.tv/track"}',
        )
        js_resp_2 = MagicMock(
            status_code=200,
            text='{"spade_url":"https://spade2.twitch.tv/track"}',
        )

        now = [1000.0]
        with patch(
            "TwitchChannelPointsMiner.classes.Twitch.time.time",
            side_effect=lambda: now[0],
        ):
            with patch.object(
                twitch.session,
                "get",
                side_effect=[html_resp, js_resp_1, html_resp, js_resp_2],
            ) as mock_get:
                twitch.get_spade_url(streamer_a)
                twitch.get_spade_url(streamer_b)
                self.assertEqual(
                    streamer_a.stream.spade_url, "https://spade1.twitch.tv/track"
                )
                self.assertEqual(
                    streamer_b.stream.spade_url, "https://spade1.twitch.tv/track"
                )
                self.assertEqual(mock_get.call_count, 2)

                # Advance past SPADE_URL_TTL -> refetches
                now[0] += SPADE_URL_TTL + 5
                twitch.get_spade_url(streamer_a)
                self.assertEqual(
                    streamer_a.stream.spade_url, "https://spade2.twitch.tv/track"
                )
                self.assertEqual(mock_get.call_count, 4)

    def test_playback_access_token_caching_expiry_and_403_invalidation(self):
        twitch = _make_twitch()
        streamer = _make_online_streamer("cached_streamer")
        now = [1000.0]

        m3u8_qualities = MagicMock(
            status_code=200,
            text="#EXTM3U\nhttps://edge.ttvnw.net/low.m3u8",
        )
        m3u8_segments = MagicMock(
            status_code=200,
            text="#EXTM3U\nhttps://edge.ttvnw.net/seg.ts\n",
        )
        head_ok = MagicMock(status_code=200)
        spade_ok = MagicMock(status_code=204)
        forbidden = MagicMock(status_code=403, text="forbidden")

        def make_sleep(max_ticks: int):
            ticks = [0]

            def _sleep(*args, **kwargs):
                ticks[0] += 1
                if ticks[0] >= max_ticks:
                    twitch.running = False

            return _sleep

        with patch.object(Settings, "logger", LoggerSettings(save=False)):
            with patch(
                "TwitchChannelPointsMiner.classes.Twitch.time.time",
                side_effect=lambda: now[0],
            ):
                # 2 consecutive ticks within validity -> only 1 GQL call
                tok_1 = _make_token_response("sig1", now[0] + 600)
                with patch.object(
                    Twitch, "post_gql_request", return_value=tok_1
                ) as mock_gql:
                    with patch.object(
                        twitch.session,
                        "get",
                        side_effect=[
                            m3u8_qualities,
                            m3u8_segments,
                            m3u8_qualities,
                            m3u8_segments,
                        ],
                    ):
                        with patch.object(twitch.session, "head", return_value=head_ok):
                            with patch.object(
                                twitch.session, "post", return_value=spade_ok
                            ):
                                with patch.object(
                                    Twitch,
                                    "_Twitch__chuncked_sleep",
                                    side_effect=make_sleep(2),
                                ):
                                    twitch.running = True
                                    twitch.send_minute_watched_events(
                                        [streamer], [Priority.ORDER]
                                    )
                self.assertEqual(mock_gql.call_count, 1)

                # Within PLAYBACK_TOKEN_REFRESH_MARGIN of expiry -> refreshes token
                now[0] = 1000.0 + 600 - PLAYBACK_TOKEN_REFRESH_MARGIN + 1
                tok_2 = _make_token_response("sig2", now[0] + 600)
                with patch.object(
                    Twitch, "post_gql_request", return_value=tok_2
                ) as mock_gql:
                    with patch.object(
                        twitch.session,
                        "get",
                        side_effect=[m3u8_qualities, m3u8_segments],
                    ):
                        with patch.object(twitch.session, "head", return_value=head_ok):
                            with patch.object(
                                twitch.session, "post", return_value=spade_ok
                            ):
                                with patch.object(
                                    Twitch,
                                    "_Twitch__chuncked_sleep",
                                    side_effect=make_sleep(1),
                                ):
                                    twitch.running = True
                                    twitch.send_minute_watched_events(
                                        [streamer], [Priority.ORDER]
                                    )
                self.assertEqual(mock_gql.call_count, 1)

                # Cached token gets HTTP 403 -> invalidates, refetches, retries once
                tok_3 = _make_token_response("sig3", now[0] + 600)
                with patch.object(
                    Twitch, "post_gql_request", return_value=tok_3
                ) as mock_gql:
                    with patch.object(
                        twitch.session,
                        "get",
                        side_effect=[forbidden, m3u8_qualities, m3u8_segments],
                    ) as mock_get:
                        with patch.object(twitch.session, "head", return_value=head_ok):
                            with patch.object(
                                twitch.session, "post", return_value=spade_ok
                            ):
                                with patch.object(
                                    Twitch,
                                    "_Twitch__chuncked_sleep",
                                    side_effect=make_sleep(1),
                                ):
                                    twitch.running = True
                                    twitch.send_minute_watched_events(
                                        [streamer], [Priority.ORDER]
                                    )
                self.assertEqual(mock_gql.call_count, 1)
                self.assertEqual(mock_get.call_count, 3)

    def test_sync_campaigns_sets_ready_event_on_success_and_error(self):
        twitch = _make_twitch()

        # Success case
        ready_ok = threading.Event()
        with patch.object(Twitch, "claim_all_drops_from_inventory"):
            with patch.object(Twitch, "_Twitch__get_drops_dashboard", return_value=[]):
                with patch.object(
                    Twitch, "_Twitch__get_campaigns_details", return_value=[]
                ):
                    with patch.object(
                        Twitch, "_Twitch__sync_campaigns", return_value=[]
                    ):
                        with patch.object(
                            Twitch,
                            "_Twitch__chuncked_sleep",
                            side_effect=lambda *a, **kw: setattr(
                                twitch, "running", False
                            ),
                        ):
                            twitch.running = True
                            twitch.sync_campaigns([], ready_event=ready_ok)
        self.assertTrue(ready_ok.is_set())

        # ConnectionError case
        ready_err = threading.Event()
        with patch.object(
            Twitch,
            "claim_all_drops_from_inventory",
            side_effect=requests.exceptions.ConnectionError("offline"),
        ):
            with patch.object(Twitch, "_Twitch__check_connection_handler"):
                with patch.object(
                    Twitch,
                    "_Twitch__chuncked_sleep",
                    side_effect=lambda *a, **kw: setattr(twitch, "running", False),
                ):
                    twitch.running = True
                    twitch.sync_campaigns([], ready_event=ready_err)
        self.assertTrue(ready_err.is_set())

    def test_parallel_startup_preserves_order_and_uses_ready_event(self):
        miner = TwitchChannelPointsMiner.__new__(TwitchChannelPointsMiner)
        miner.session_id = "test-session"
        miner.username = "testuser"
        miner.running = False
        miner.start_datetime = None
        miner.claim_drops_startup = False
        miner.priority = [Priority.ORDER]
        miner.streamers = []
        miner.events_predictions = {}
        miner.minute_watcher_thread = None
        miner.sync_campaigns_thread = None
        miner.ws_pool = None
        miner.original_streamers = []

        twitch = _make_twitch()
        miner.twitch = twitch

        default_settings = StreamerSettings()
        default_settings.default()
        default_settings.bet.default()

        delays = {"s1": 0.06, "s2": 0.02, "missing": 0.01, "s3": 0.0}

        def fake_get_channel_id(username):
            time.sleep(delays[username])
            if username == "missing":
                raise StreamerDoesNotExistException
            return f"id-{username}"

        fake_ws_pool = MagicMock()
        fake_ws_pool.ws = []

        def stop_on_sleep(*args, **kwargs):
            miner.running = False

        miner_module = importlib.import_module(
            "TwitchChannelPointsMiner.TwitchChannelPointsMiner"
        )
        with patch.object(Settings, "streamer_settings", default_settings):
            with patch.object(Settings, "logger", LoggerSettings(save=False)):
                with patch.object(Twitch, "login"):
                    with patch.object(
                        Twitch, "get_channel_id", side_effect=fake_get_channel_id
                    ):
                        with patch.object(Twitch, "update_client_version") as mock_ver:
                            with patch.object(Twitch, "load_channel_points_context"):
                                with patch.object(Twitch, "check_streamer_online"):
                                    with patch.object(
                                        Twitch,
                                        "sync_campaigns",
                                        side_effect=lambda streamers, chunk_size=3, ready_event=None: (
                                            ready_event.set() if ready_event else None
                                        ),
                                    ):
                                        with patch.object(
                                            Twitch, "send_minute_watched_events"
                                        ):
                                            with patch.object(
                                                miner_module,
                                                "WebSocketsPool",
                                                return_value=fake_ws_pool,
                                            ):
                                                with patch.object(
                                                    miner_module,
                                                    "ThreadChat",
                                                    return_value=MagicMock(),
                                                ):
                                                    with patch.object(
                                                        miner_module.time,
                                                        "sleep",
                                                        side_effect=stop_on_sleep,
                                                    ):
                                                        t0 = time.time()
                                                        miner.run(
                                                            streamers=[
                                                                "s1",
                                                                "s2",
                                                                "missing",
                                                                "s3",
                                                            ]
                                                        )
                                                        elapsed = time.time() - t0

        self.assertEqual([s.username for s in miner.streamers], ["s1", "s2", "s3"])
        mock_ver.assert_called_once()
        self.assertLess(elapsed, 5.0)


if __name__ == "__main__":
    unittest.main()
